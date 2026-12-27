"""账户层：红 / 黄 / 绿 → 目标仓位。

2026-12-12 核实修正：这段说明是更早一版设计（本文件当时还在自己维护均线锁/
回撤锁/黄金买卖冷却状态，`MarketBook.step` 现在已经简化成"灯色直接对应账户
状态，不再另算"，见下面 `step` 的文档）的残留，和现在的实际行为不一致，
已更新。状态名与红绿灯对应：
  red    → defense  股票和行业 ETF 全部清零，全部换成低波：30 年国债 35%、
                     10 年国债 35%，其余 30% 先看黄金双均线是否达标，不达标
                     看银行，都不达标平分给两只国债（见
                     strategy_low/allocation.py，不是这里曾写的"政金债40%+
                     银行/黄金各30%"——那三个键已经核实过零代码读取并删除）。
  yellow → neutral  禁止股票新开仓；已持仓可维护；行业 ETF / 低波按灯规则填充。
  green  → attack   股票与行业 ETF 在风险硬顶内可新开；低波填满剩余。

判定用截至上一交易日的收盘。目标权重加总为 1；行业仓波动超标或没有行业可买时，余量给低波。
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

from zstock.common.book_codes import (
    BOND,
    BOND30,
    BOND_FALLBACK,
    BOOK_OHLCV_CODES,
    GOLD,
    INDEX_CODE,
    INDUSTRY_ETFS,
    PARK_BONDS,
    POLICY,
)
from zstock.common.config.strategy_config import get_book_regime_config
from zstock.common.utils.common_utils import normalize_code, normalize_date

logger = logging.getLogger(__name__)


def resolve_book_cfg(params: Optional[dict] = None) -> Dict[str, object]:
    return get_book_regime_config(params)

DEFENSE_BOND_WEIGHT = 0.70
MOM_WINDOW = 20
VOL_WINDOW = 20
TOP_N = 3
RANK_BUFFER = 2
MAX_WEIGHT = 0.40
VOL_TARGET = 0.25
REGIME_MA = 120
REGIME_CONFIRM = 5
MIN_HISTORY = 60
MIN_UTILIZATION = 0.90
REBALANCE_BAND = 0.03


@dataclass
class BookDecision:
    state: str
    weights: Optional[Dict[str, float]]
    grade: str
    detail: Dict[str, object] = field(default_factory=dict)


def trailing_chunk(values: Sequence[float], i: int, length: int) -> Optional[List[float]]:
    if i - length + 1 < 0:
        return None
    chunk = list(values[i - length + 1 : i + 1])
    if any(v is None or v <= 0 for v in chunk):
        return None
    return [float(v) for v in chunk]


def _trailing_return(values: Sequence[float], i: int, window: int) -> Optional[float]:
    if i - window < 0:
        return None
    last, prev = values[i], values[i - window]
    if last is None or prev is None or prev <= 0:
        return None
    return float(last) / float(prev) - 1.0


def _slope_r2(prices: Sequence[float]) -> tuple[float, float]:
    n = len(prices)
    logs = [math.log(p) for p in prices]
    x_mean = (n - 1) / 2.0
    y_mean = sum(logs) / float(n)
    var_x = sum((k - x_mean) ** 2 for k in range(n))
    if var_x <= 0:
        return 0.0, 0.0
    cov = sum((k - x_mean) * (logs[k] - y_mean) for k in range(n))
    slope = cov / var_x
    intercept = y_mean - slope * x_mean
    ss_tot = sum((y - y_mean) ** 2 for y in logs)
    if ss_tot <= 1e-18:
        return slope, 0.0
    ss_res = sum((logs[k] - (intercept + slope * k)) ** 2 for k in range(n))
    return slope, max(0.0, 1.0 - ss_res / ss_tot)


def _momentum_score(prices: Sequence[float]) -> float:
    slope, r2 = _slope_r2(prices)
    if slope <= 0 or r2 <= 0:
        return 0.0
    annualized = math.exp(slope * 252.0) - 1.0
    if annualized <= 0:
        return 0.0
    return annualized * r2


def annual_vol(returns: Sequence[float]) -> float:
    n = len(returns)
    if n < 2:
        return 0.0
    mean = sum(returns) / float(n)
    var = sum((r - mean) ** 2 for r in returns) / (n - 1)
    return math.sqrt(var) * math.sqrt(252.0)


def vol_percentile(
    closes: Sequence[float],
    vol_window: int = 20,
    lookback: int = 252,
) -> Optional[float]:
    """收盘序列最后一天的滚动年化波动，相对过去 lookback 天自己的波动历史的分位（0~1）。

    每天用 vol_window 日收益算一次年化波动，再看最新这个值在过去 lookback 个
    这样算出来的波动值里排第几分位——不是看价格的分位，是看"波动率本身"的
    分位，这是账户层波动率刹车（pipeline.py::_note_volatility_scale）的输入。
    历史不够（算不出至少 2 个波动值做比较）时返回 None，由调用方决定如何
    对待（不能悄悄当作"分位很低、不用管"）。
    """
    n = len(closes)
    need = vol_window + lookback
    if n < vol_window + 2:
        return None
    start = max(0, n - need)
    vols: List[float] = []
    for end in range(start + vol_window, n + 1):
        window = closes[end - vol_window : end]
        rets = [
            window[k] / window[k - 1] - 1.0
            for k in range(1, len(window))
            if window[k - 1] > 0
        ]
        if len(rets) >= 2:
            vols.append(annual_vol(rets))
    if len(vols) < 2:
        return None
    latest = vols[-1]
    rank = sum(1 for v in vols if v <= latest)
    return rank / float(len(vols))


# 市场波动三档（本质读数）：由波动率在自身历史中的分位映射，与仓位缩放在配置里分开。
VOL_REGIME_LOW = "low"
VOL_REGIME_NORMAL = "normal"
VOL_REGIME_HIGH = "high"

VOLATILITY_REGIME_LABELS: Dict[str, str] = {
    VOL_REGIME_LOW: "低波",
    VOL_REGIME_NORMAL: "常态",
    VOL_REGIME_HIGH: "高波",
}


def volatility_regime_thresholds(brake: Dict[str, Any]) -> Tuple[float, float]:
    """三档切点：p < low_max → 低波；low_max ≤ p < high_min → 常态；p ≥ high_min → 高波。"""
    low_max = float(brake.get("regime_low_max", 0.5))
    high_raw = brake.get("regime_high_min", brake.get("start_percentile", 0.7))
    high_min = float(high_raw if high_raw is not None else 0.7)
    low_max = max(0.0, min(1.0, low_max))
    high_min = max(0.0, min(1.0, high_min))
    if low_max >= high_min:
        low_max = max(0.0, high_min - 0.01)
    return low_max, high_min


def classify_volatility_regime(
    percentile: float,
    *,
    low_max: float,
    high_min: float,
) -> str:
    p = float(percentile)
    if p < low_max:
        return VOL_REGIME_LOW
    if p < high_min:
        return VOL_REGIME_NORMAL
    return VOL_REGIME_HIGH


def _clamp_regime_scale(raw: Any, default: float) -> float:
    try:
        return max(0.0, min(1.0, float(raw)))
    except (TypeError, ValueError):
        return max(0.0, min(1.0, float(default)))


def risk_scale_for_volatility_regime(
    regime: str, brake: Optional[Dict[str, Any]] = None
) -> float:
    """三档风险仓系数（股票+行业 ETF 整体缩放，低波/常态/高波各一档）。

    默认：低波档 1.0、常态 0.8、高波 0.5；由 book_regime.volatility_brake 的
    low_regime_scale / normal_regime_scale / high_regime_scale 覆盖。
    """
    brake = brake or {}
    key = str(regime or "").lower()
    if key == VOL_REGIME_HIGH:
        return _clamp_regime_scale(brake.get("high_regime_scale"), 0.5)
    if key == VOL_REGIME_NORMAL:
        return _clamp_regime_scale(brake.get("normal_regime_scale"), 0.8)
    return _clamp_regime_scale(brake.get("low_regime_scale"), 1.0)



@dataclass(frozen=True)
class VolatilityDaySnapshot:
    """单日波动重放结果（按收盘索引对齐 closes）."""

    percentile: float
    raw_regime: str
    confirmed_regime: str
    scale: float


def replay_volatility_brake(
    closes: Optional[Sequence[float]],
    brake: Dict[str, Any],
) -> List[Optional[VolatilityDaySnapshot]]:
    """一次重放：每个可算分位的交易日得到确认后档位（检测脚本用，避免按日重复重放）。

    2026-12-21 性能修复：原实现每天调用 vol_percentile(series[:end+1])，
    而 vol_percentile 内部又重算最近 lookback 个 vol_window 日波动，整体
    O(n * lookback * vol_window)。6055 个交易日重放一次要 10s+，影子账页
    按 6 份快照逐日重算就要 60s+，把 Web 事件循环堵死。

    这里把「每日滚动年化波动」预计算一次，再用滑动窗口维护最近 lookback
    个有效波动值；结果与逐日调用 vol_percentile 完全一致（含零/负价跳过、
    有效值不足返回 None 的边界），只是把重复计算消掉。
    """
    from zstock.strategy_management.sentiment import apply_confirm_days

    series = list(closes or [])
    n = len(series)
    out: List[Optional[VolatilityDaySnapshot]] = [None] * n
    if not brake or not brake.get("enabled", False) or n < 2:
        return out
    vol_window = int(brake.get("vol_window", 20) or 20)
    lookback = int(brake.get("lookback_days", 252) or 252)
    confirm = max(1, int(brake.get("confirm_days", 5) or 5))
    low_max, high_min = volatility_regime_thresholds(brake)
    state = VOL_REGIME_NORMAL
    count = 0
    min_end = max(vol_window + 1, 2)

    # daily_vol[d] 对应原 vol_percentile 里 end2=d+1 的那一个滚动窗口。
    daily_vol: Dict[int, float] = {}
    for d in range(vol_window - 1, n):
        window = series[d - vol_window + 1 : d + 1]
        rets = [
            window[k] / window[k - 1] - 1.0
            for k in range(1, len(window))
            if window[k - 1] > 0
        ]
        if len(rets) >= 2:
            daily_vol[d] = annual_vol(rets)

    recent: deque[Tuple[int, float]] = deque()
    for end in range(vol_window - 1, n):
        vol = daily_vol.get(end)
        if vol is not None:
            recent.append((end, vol))
        lo = max(vol_window - 1, end - lookback)
        while recent and recent[0][0] < lo:
            recent.popleft()
        # 原实现从 min_end 才开始算分位；前面的日子只用来预热滑动窗口。
        if end < min_end or len(recent) < 2:
            continue
        latest = recent[-1][1]
        rank = sum(1 for _, v in recent if v <= latest)
        percentile = rank / float(len(recent))
        raw = classify_volatility_regime(percentile, low_max=low_max, high_min=high_min)
        if confirm <= 1:
            state, count = raw, 0
        else:
            state, count = apply_confirm_days(state, raw, count, confirm)
        out[end] = VolatilityDaySnapshot(
            percentile=float(percentile),
            raw_regime=raw,
            confirmed_regime=state,
            scale=float(risk_scale_for_volatility_regime(state, brake)),
        )
    return out


def resolve_volatility_brake(
    closes: Optional[Sequence[float]],
    brake: Dict[str, Any],
) -> Tuple[float, str]:
    """波动刹车：返回 (风险仓缩放系数, 经确认期后的 volatility_regime)。

    当日分位映射为瞬时档位后，按 brake.confirm_days（默认 5，与 market_factors 一致）
    重放整条收盘序列；连续 N 个交易日指向新档位才真正切换（同灯色 apply_confirm_days）。
    """
    if not brake or not brake.get("enabled", False):
        return 1.0, VOL_REGIME_NORMAL
    if not closes or len(closes) < 2:
        return 1.0, VOL_REGIME_NORMAL
    path = replay_volatility_brake(closes, brake)
    for end in range(len(path) - 1, -1, -1):
        snap = path[end]
        if snap is not None:
            return snap.scale, snap.confirmed_regime
    return 1.0, VOL_REGIME_NORMAL



def normalize_volatility_regime(
    payload: Dict[str, Any], brake: Optional[Dict[str, Any]] = None
) -> str:
    """快照/API：优先读 volatility_regime；兼容旧字段分位或缩仓系数推断。"""
    raw = str(payload.get("volatility_regime") or "").strip().lower()
    if raw in VOLATILITY_REGIME_LABELS:
        return raw
    brake = brake if brake is not None else {}
    pct = payload.get("volatility_percentile")
    if pct is not None:
        try:
            low_max, high_min = volatility_regime_thresholds(brake)
            return classify_volatility_regime(float(pct), low_max=low_max, high_min=high_min)
        except (TypeError, ValueError):
            pass
    for key in ("volatility_scale", "position_scale"):
        try:
            s = float(payload.get(key))
            if s < 1.0 - 1e-6:
                return VOL_REGIME_HIGH
        except (TypeError, ValueError):
            continue
    return VOL_REGIME_NORMAL


def portfolio_vol(series: Sequence[Sequence[float]], weights: Sequence[float]) -> float:
    n = len(weights)
    if n == 0:
        return 0.0
    t = len(series[0])
    if t < 2:
        return 0.0
    means = [sum(row) / float(t) for row in series]
    var = 0.0
    for a in range(n):
        for b in range(n):
            cov = sum(
                (series[a][k] - means[a]) * (series[b][k] - means[b]) for k in range(t)
            ) / (t - 1)
            var += weights[a] * weights[b] * cov
    return math.sqrt(max(var, 0.0)) * math.sqrt(252.0)


def cap_weights(weights: Dict[str, float], cap: float) -> Dict[str, float]:
    capped = dict(weights)
    for _ in range(len(capped) + 1):
        over = [code for code, weight in capped.items() if weight > cap + 1e-12]
        if not over:
            return capped
        free = [code for code, weight in capped.items() if weight < cap - 1e-12]
        excess = sum(capped[code] - cap for code in over)
        for code in over:
            capped[code] = cap
        if not free or excess <= 0:
            return capped
        base = sum(capped[code] for code in free)
        if base <= 0:
            return capped
        for code in free:
            capped[code] += excess * capped[code] / base
    return capped


def pick_codes(
    ranked: List[tuple[float, str]],
    held: Iterable[str],
    *,
    top_n: int = TOP_N,
    rank_buffer: int = RANK_BUFFER,
) -> List[str]:
    order = [code for _score, code in ranked]
    rank = {code: idx for idx, code in enumerate(order)}
    limit = top_n + rank_buffer
    chosen: List[str] = []
    carry = [code for code in held if code in rank and rank[code] < limit]
    carry.sort(key=lambda code: rank[code])
    for code in carry:
        if code not in chosen:
            chosen.append(code)
    if len(chosen) > top_n:
        chosen = chosen[:top_n]
    for code in order:
        if len(chosen) >= top_n:
            break
        if code not in chosen:
            chosen.append(code)
    return chosen


def is_ready(
    closes: Dict[str, Sequence[float]],
    code: str,
    i: int,
    params: Optional[dict] = None,
) -> bool:
    cfg = resolve_book_cfg(params)
    series = closes.get(code) or []
    if i < 0 or i >= len(series):
        return False
    return trailing_chunk(series, i, int(cfg["min_history"])) is not None


def trailing_ret(series: Sequence[float], i: int, window: int) -> Optional[float]:
    if i < window or i >= len(series):
        return None
    base = float(series[i - window])
    last = float(series[i])
    if base <= 0 or last <= 0:
        return None
    return last / base - 1.0


def end_i(closes: Dict[str, Sequence[float]], code: str) -> int:
    """各标的用自己序列末索引，避免长短历史混用 max(len)-1 把短序列整段踢掉。"""
    series = closes.get(code) or []
    return len(series) - 1



def holdings_frame(weights: Dict[str, float]) -> pd.DataFrame:
    rows = [
        {"code": str(code), "weight": float(weight), "score": 0.0}
        for code, weight in weights.items()
        if weight > 1e-8
    ]
    if not rows:
        rows = [{"code": BOND, "weight": 1.0, "score": 0.0}]
    return pd.DataFrame(rows)


def park_treasury(
    holdings: Optional[pd.DataFrame],
    bond: Optional[str] = None,
    params: Optional[dict] = None,
) -> pd.DataFrame:
    """把权重缺口补进国债，使目标权重之和为 1。"""
    if bond is None:
        bond = str(resolve_book_cfg(params)["bond_code"])
    if holdings is None or holdings.empty or "weight" not in getattr(holdings, "columns", []):
        return holdings_frame({bond: 1.0})
    frame = holdings.copy()
    frame["code"] = frame["code"].astype(str)
    frame["weight"] = frame["weight"].astype(float)
    if "score" not in frame.columns:
        frame["score"] = 0.0
    total = float(frame["weight"].sum())
    if total > 1.0 + 1e-8:
        frame["weight"] = frame["weight"] / total
        return frame.reset_index(drop=True)
    gap = 1.0 - total
    if gap <= 1e-8:
        return frame.reset_index(drop=True)
    mask = frame["code"] == str(bond)
    if mask.any():
        frame.loc[mask, "weight"] = frame.loc[mask, "weight"] + gap
    else:
        extra = pd.DataFrame([{"code": str(bond), "weight": gap, "score": 0.0}])
        frame = pd.concat([frame, extra], ignore_index=True)
    return frame


def weight_map(holdings: Optional[pd.DataFrame]) -> Dict[str, float]:
    if holdings is None or holdings.empty or "code" not in holdings.columns:
        return {}
    out: Dict[str, float] = {}
    for _, row in holdings.iterrows():
        out[str(row["code"])] = out.get(str(row["code"]), 0.0) + float(row["weight"])
    return out


def book_should_rebalance(
    day_index: int,
    every: int,
    light_changed: bool,
) -> bool:
    """灯变了当天就调。否则 every>0 时每 every 个交易日调一次。

    2026-12-10 删掉了 gold_exit 参数：黄金止损+冷却机制已整体移除（见
    pipeline.py 顶部注释），不再有事件需要强制当天重算。
    """
    if light_changed:
        return True
    step = int(every or 0)
    if step > 0:
        return int(day_index) % step == 0
    return True


def needs_book_trade(
    current: Dict[str, float],
    target: Dict[str, float],
    *,
    band: Optional[float] = None,
    min_utilization: Optional[float] = None,
    params: Optional[dict] = None,
) -> bool:
    """股票和 ETF 偏离超过 band，或当前权重之和低于利用率下限时需要调仓。"""
    cfg = resolve_book_cfg(params)
    if band is None:
        band = float(cfg["rebalance_band"])
    if min_utilization is None:
        min_utilization = float(cfg["min_utilization"])
    park_bonds = frozenset({str(cfg["bond_code"]), str(cfg["bond_fallback"])})
    codes = (set(current) | set(target)) - park_bonds
    for code in codes:
        now = current.get(code, 0.0)
        want = target.get(code, 0.0)
        if (now <= 1e-12) != (want <= 1e-12):
            return True
        if abs(now - want) > band:
            return True
    return sum(current.values()) < min_utilization - 1e-9


class MarketBook:
    """记下最近一个交易日，避免同一天重复算灯。

    目标仓不看这里的状态。绿、黄、红由灯决定，仓位在 pipeline 里合成。
    """

    BOND = BOND
    BOND_FALLBACK = BOND_FALLBACK
    BOND30 = BOND30
    GOLD = GOLD
    POLICY = POLICY
    INDEX_CODE = INDEX_CODE
    INDUSTRY_ETFS = INDUSTRY_ETFS
    BOOK_OHLCV_CODES = BOOK_OHLCV_CODES

    def __init__(self, params: Optional[dict] = None):
        self._params = params
        self.reset()

    def reset(self) -> None:
        """清空跨日状态。"""
        self._last_date: Optional[str] = None
        self._last: Optional[BookDecision] = None

    def snapshot(self) -> Dict[str, object]:
        """可序列化状态，供实盘跨进程恢复。"""
        return {"last_date": self._last_date}

    def restore(self, snap: Optional[Dict[str, object]]) -> None:
        """从 snapshot 恢复；snap 为空则 reset。"""
        if not snap:
            self.reset()
            return
        last = snap.get("last_date")
        self._last_date = str(last) if last else None
        self._last = None

    def prepare_for_date(self, trade_date: str) -> None:
        """按交易日对齐状态：同日幂等；日期回退则 reset。"""
        td = normalize_date(trade_date)
        if self._last_date is None:
            return
        last = normalize_date(self._last_date)
        if td == last:
            return
        if td < last:
            logger.error(
                "MarketBook 日期回退 %s → %s，重置跨日状态", last, td
            )
            self.reset()

    def step(
        self,
        trade_date: str,
        grade: str,
        index_closes: Optional[Sequence[float]] = None,
        nav: Optional[float] = None,
        closes: Optional[Dict[str, Sequence[float]]] = None,
        held: Optional[Iterable[str]] = None,
        params: Optional[dict] = None,
    ) -> BookDecision:
        """灯直接对应账户状态。这里不再另算均线锁、回撤锁或一份权重。

        2026-12-12 删除 confirm_green_days 参数：这是更早一版设计（本方法
        自己维护 green_streak，要求绿灯连续出现够这么多天才真正进场，和
        现在这版完全不同）的残留——被 pipeline.py/backtester.py 一路传到
        这里，第一行就 `del` 掉，从未真正影响过任何判断。灯色的确认天数
        现在统一由 market_factors.confirm_days（sentiment.py 的 5 日确认）
        负责，这个方法不再做任何额外确认。
        """
        del index_closes, nav, closes, held, params
        grade = str(grade or "yellow").lower()
        if grade not in ("green", "yellow", "red"):
            grade = "yellow"
        state = {"green": "attack", "yellow": "neutral", "red": "defense"}[grade]
        if (
            trade_date == self._last_date
            and self._last is not None
            and grade == self._last.grade
        ):
            return self._last
        decision = BookDecision(
            state=state,
            weights=None,
            grade=grade,
            detail={},
        )
        self._last_date = trade_date
        self._last = decision
        return decision


# ── Book 行情输入（数据库 → 判定用序列）────────────────────────────────────────

# 波动率刹车要 20 日波动 × 252 日分位，再加档位确认期的状态收敛。400 个日历日不够：
# 2020–2026 里有 64 天与全历史算出的档位不同；600 天起完全一致，这里留余量。
# 回测预热（backtester.run_real_data）用同一个常量。
BOOK_LOOKBACK_CALENDAR_DAYS = 1000


@dataclass(frozen=True)
class BookMarketInputs:
    """截至 trade_date 前一交易日的 Book 输入。"""

    trade_date: str
    index_bars: List[dict]
    index_closes: List[float]
    asset_closes: Dict[str, List[float]]


def _date_before(trade_date: str, days: int = 1) -> str:
    td = datetime.strptime(normalize_date(trade_date), "%Y-%m-%d").date()
    return (td - timedelta(days=days)).strftime("%Y-%m-%d")


def _filter_through(
    df: pd.DataFrame, trade_date: str, *, include_trade_date: bool = False
) -> pd.DataFrame:
    """按日期截断行情：默认不含 trade_date 当日（盘中只看昨日及以前），
    include_trade_date=True 时含当日（夜跑按当日收盘算次日目标用）。"""
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if "trade_date" not in out.columns:
        return out
    out["trade_date"] = out["trade_date"].astype(str).map(normalize_date)
    cutoff = normalize_date(trade_date)
    if include_trade_date:
        return out[out["trade_date"] <= cutoff].sort_values("trade_date")
    return out[out["trade_date"] < cutoff].sort_values("trade_date")


def _filter_through_exclusive(df: pd.DataFrame, trade_date: str) -> pd.DataFrame:
    return _filter_through(df, trade_date, include_trade_date=False)


def build_index_bars(index_df: pd.DataFrame) -> List[dict]:
    rows: List[dict] = []
    if index_df is None or index_df.empty:
        return rows
    for _, row in index_df.iterrows():
        try:
            close = float(row.get("close", float("nan")))
        except (TypeError, ValueError):
            continue
        if not close > 0:
            continue

        def _num(key: str, default: float) -> float:
            try:
                value = float(row.get(key, default))
            except (TypeError, ValueError):
                return default
            if value != value:
                return default
            return value

        rows.append(
            {
                "close": close,
                "high": _num("high", close),
                "low": _num("low", close),
                "volume": _num("volume", 0.0),
            }
        )
    return rows


def build_asset_closes(
    ohlcv_map: Dict[str, pd.DataFrame],
    trade_date: str,
    *,
    include_trade_date: bool = False,
) -> Dict[str, List[float]]:
    """各 BOOK 代码的收盘价序列（默认不含 trade_date 当日）。"""
    out: Dict[str, List[float]] = {}
    for code in BOOK_OHLCV_CODES:
        code_s = normalize_code(code)
        df = ohlcv_map.get(code_s)
        if df is None:
            df = ohlcv_map.get(code)
        if df is None or df.empty:
            continue
        hist = _filter_through(df, trade_date, include_trade_date=include_trade_date)
        if hist.empty or "close" not in hist.columns:
            continue
        closes: List[float] = []
        for v in hist["close"].tolist():
            try:
                px = float(v)
            except (TypeError, ValueError):
                continue
            if px > 0:
                closes.append(px)
        if closes:
            out[code_s] = closes
    return out


def compose_book_inputs(
    trade_date: str,
    ohlcv_map: Dict[str, pd.DataFrame],
    *,
    include_trade_date: bool = False,
) -> BookMarketInputs:
    td = normalize_date(trade_date)
    index_key = normalize_code(INDEX_CODE)
    index_df = ohlcv_map.get(index_key)
    if index_df is None:
        index_df = ohlcv_map.get(INDEX_CODE)
    if index_df is None:
        index_df = pd.DataFrame()
    index_df = _filter_through(index_df, td, include_trade_date=include_trade_date)
    index_bars = build_index_bars(index_df)
    index_closes = [float(r["close"]) for r in index_bars]
    asset_closes = build_asset_closes(
        ohlcv_map, td, include_trade_date=include_trade_date
    )
    return BookMarketInputs(
        trade_date=td,
        index_bars=index_bars,
        index_closes=index_closes,
        asset_closes=asset_closes,
    )


async def load_book_market_inputs(
    trade_date: str,
    *,
    lookback_calendar_days: int = BOOK_LOOKBACK_CALENDAR_DAYS,
    include_trade_date: bool = False,
) -> BookMarketInputs:
    """从 DataQueryService 加载 Book 所需 OHLCV。

    include_trade_date=True 时包含 trade_date 当日收盘（夜跑按当日收盘算
    下一交易日目标用；盘中实盘/盘前仍默认排除当日）。
    """
    from zstock.data_management.query_service import get_data_query_service

    td = normalize_date(trade_date)
    start = _date_before(td, lookback_calendar_days)
    qs = get_data_query_service()
    batch = await qs.get_ohlcv_batch(
        [normalize_code(c) for c in BOOK_OHLCV_CODES],
        start,
        td,
        batch_size=20,
        query_concurrency=4,
    )
    normalized: Dict[str, pd.DataFrame] = {}
    for code, df in (batch or {}).items():
        normalized[normalize_code(code)] = df
    if not normalized:
        logger.error("Book 行情为空: trade_date=%s", td)
    return compose_book_inputs(
        td, normalized, include_trade_date=include_trade_date
    )


def positions_to_weights_frame(
    positions: Optional[list],
    total_capital: float,
) -> pd.DataFrame:
    """QMT 持仓 → 策略层 current_positions（code, weight, entry_price）。

    entry_price 取 QMT 持仓自带的 cost_price（券商算好的真实成本价，已经处理
    过分批成交的加权平均）——2026-12-10 补上：之前这里只算了 weight，没把
    cost_price 往外传，导致 pipeline.py 里依赖 entry_price 的硬止损等机制在
    实盘里拿到的 current_positions 永远没有这一列，从未真正触发过。
    """
    if not positions or total_capital <= 0:
        return pd.DataFrame(columns=["code", "weight", "score", "entry_price"])
    rows: List[dict] = []
    for p in positions:
        if isinstance(p, dict):
            code = normalize_code(p.get("code") or "")
            raw_mv = p.get("market_value")
            raw_cost = p.get("cost_price")
        else:
            code = normalize_code(getattr(p, "code", "") or "")
            raw_mv = getattr(p, "market_value", None)
            raw_cost = getattr(p, "cost_price", None)
        mv: Optional[float]
        try:
            mv = float(raw_mv) if raw_mv is not None else None
        except (TypeError, ValueError):
            mv = None
        if (mv is None or mv <= 0) and isinstance(p, dict):
            vol = int(p.get("volume", 0) or 0)
            px = float(p.get("current_price", 0) or 0)
            mv = vol * px
        if mv is None or mv <= 0:
            continue
        try:
            entry_price = float(raw_cost) if raw_cost is not None else None
        except (TypeError, ValueError):
            entry_price = None
        if entry_price is not None and entry_price <= 0:
            entry_price = None
        rows.append(
            {
                "code": code,
                "weight": mv / float(total_capital),
                "score": 0.0,
                "entry_price": entry_price,
            }
        )
    if not rows:
        return pd.DataFrame(columns=["code", "weight", "score", "entry_price"])
    return pd.DataFrame(rows)


def book_result(
    trade_date: str,
    results: Dict[str, Any],
    state: str,
    holdings: pd.DataFrame,
    total_capital: float,
    *,
    rebalance_skipped: bool = False,
    trading_costs: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """把账户状态和目标持仓包成管道返回值。"""
    results["final_holdings"] = holdings
    results["book_state"] = state
    costs = trading_costs or {
        "turnover": 0.0,
        "cost_pct": 0.0,
        "cost_amount": 0.0,
        "fee_rate": 0.0,
    }
    results["trading_costs"] = costs
    results["position_scale"] = float(results.get("position_scale", 1.0) or 1.0)
    results["force_exit_codes"] = []
    return {
        "status": "success",
        "trade_date": trade_date,
        "execution_time": datetime.now().astimezone().isoformat(),
        "market_grade": results.get("market_grade"),
        "book_state": state,
        "attack_idle": bool(results.get("attack_idle", False)),
        "book_rebalance_skipped": rebalance_skipped,
        "effective_top_k": 0,
        "reduce_only": False,
        "statistics": {
            "signals_count": 0,
            "universe_count": len(results["signals"])
            if results.get("signals") is not None
            else 0,
            "optimized_holdings": len(holdings) if holdings is not None else 0,
            "final_holdings": len(holdings) if holdings is not None else 0,
            "risk_status": "passed",
            "turnover": float(costs.get("turnover", 0.0) or 0.0),
            "cost_pct": float(costs.get("cost_pct", 0.0) or 0.0),
            "total_capital": total_capital,
            "position_scale": float(results.get("position_scale", 1.0) or 1.0),
        },
        "results": results,
        "position_scale": float(results.get("position_scale", 1.0) or 1.0),
        "volatility_regime": str(results.get("volatility_regime") or VOL_REGIME_NORMAL),
    }

