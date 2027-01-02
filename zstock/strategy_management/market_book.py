"""账户层工具：波动三档、权重整理、调仓带判断、指数收盘读取。

灯色在 sentiment.py，三份子策略的合成在 sleeve_combine.py，编排在 pipeline.py。
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

from zstock.common.book_codes import BOND, INDEX_CODE
from zstock.common.config.strategy_config import get_book_regime_config
from zstock.common.utils.common_utils import normalize_code, normalize_date

logger = logging.getLogger(__name__)


def resolve_book_cfg(params: Optional[dict] = None) -> Dict[str, object]:
    return get_book_regime_config(params)

TOP_N = 3
RANK_BUFFER = 2
MIN_UTILIZATION = 0.90
REBALANCE_BAND = 0.03



def trailing_chunk(values: Sequence[float], i: int, length: int) -> Optional[List[float]]:
    if i - length + 1 < 0:
        return None
    chunk = list(values[i - length + 1 : i + 1])
    if any(v is None or v <= 0 for v in chunk):
        return None
    return [float(v) for v in chunk]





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
    分位，这是账户层波动率刹车（resolve_volatility_brake）的输入。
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
VOL_REGIME_UNCOMPUTED = "uncomputed"
VOL_REGIME_HIGH = "high"

VOLATILITY_REGIME_LABELS: Dict[str, str] = {
    VOL_REGIME_LOW: "低波",
    VOL_REGIME_NORMAL: "常态",
    VOL_REGIME_HIGH: "高波",
    VOL_REGIME_UNCOMPUTED: "未计算",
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



def apply_confirm_days(state: str, desired: str, count: int, confirm: int) -> tuple[str, int]:
    """离开当前状态连续 confirm 天才换。目标中途换成另一种，天数继续累加，第 confirm 天落到当天目标。"""
    if desired == state or confirm <= 1:
        return desired, 0
    count += 1
    if count >= confirm:
        return desired, 0
    return state, count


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

    当日分位映射为瞬时档位后，按 brake.confirm_days 重放整条收盘序列；连续 N 个
    交易日指向新档位才真正切换。算不出波动时按高波档处理，不能当成没有风险。
    """
    if not brake or not brake.get("enabled", False):
        return 1.0, VOL_REGIME_NORMAL
    for snap in reversed(replay_volatility_brake(closes, brake)):
        if snap is not None:
            return snap.scale, snap.confirmed_regime
    logger.error("波动率历史缺失或不足（%d 根收盘），按高波档缩仓", len(closes or []))
    return risk_scale_for_volatility_regime(VOL_REGIME_HIGH, brake), VOL_REGIME_HIGH



def normalize_volatility_regime(
    payload: Dict[str, Any], brake: Optional[Dict[str, Any]] = None
) -> str:
    """快照/API：优先读 volatility_regime；兼容旧字段分位或缩仓系数推断。"""
    raw = str(payload.get("volatility_regime") or "").strip().lower()
    if raw == VOL_REGIME_UNCOMPUTED:
        return VOL_REGIME_UNCOMPUTED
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
    return VOL_REGIME_UNCOMPUTED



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



# ── 指数收盘（数据库 → 判定用序列）────────────────────────────────────────

# 波动率刹车要 20 日波动 × 252 日分位，再加档位确认期的状态收敛。400 个日历日不够：
# 2020–2026 里有 64 天与全历史算出的档位不同；600 天起完全一致，这里留余量。
# 回测预热（backtester.run_real_data）用同一个常量。
BOOK_LOOKBACK_CALENDAR_DAYS = 1000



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






async def load_index_closes(
    trade_date: str,
    *,
    lookback_calendar_days: int = BOOK_LOOKBACK_CALENDAR_DAYS,
    include_trade_date: bool = False,
) -> List[float]:
    """沪深300 收盘序列，灯色和波动档共用。

    夜跑在收盘后算次日目标，传 include_trade_date=True；盘中默认不含当日。
    """
    from zstock.data_management.query_service import get_data_query_service

    td = normalize_date(trade_date)
    code = normalize_code(INDEX_CODE)
    batch = await get_data_query_service().get_ohlcv_batch(
        [code], _date_before(td, lookback_calendar_days), td
    )
    frame = _filter_through(
        (batch or {}).get(code), td, include_trade_date=include_trade_date
    )
    if frame.empty or "close" not in frame.columns:
        logger.error("沪深300 行情为空: trade_date=%s", td)
        return []
    closes = pd.to_numeric(frame["close"], errors="coerce")
    return [float(px) for px in closes if px > 0]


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
    return {
        "status": "success",
        "trade_date": trade_date,
        "execution_time": datetime.now().astimezone().isoformat(),
        "market_grade": results.get("market_grade"),
        "book_state": state,
        "book_rebalance_skipped": rebalance_skipped,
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
        "volatility_regime": (
            str(results.get("volatility_regime")).strip().lower()
            if str(results.get("volatility_regime") or "").strip().lower()
            in ("low", "normal", "high")
            else VOL_REGIME_UNCOMPUTED
        ),
    }

