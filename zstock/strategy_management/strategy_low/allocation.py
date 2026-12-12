"""低波防御策略。自己向 query_service 要日线，输出要买的代码和权重。

合计 100%：30 年国债、10 年国债各 35%，其余 30% 只买一只：黄金趋势达标就买
黄金；黄金不达标再看银行；银行也不达标——2026-12-10 起不再买政金债（波动
太小，对低波整体收益没有实质贡献），平分给 30 年/10 年国债（各 +15%，变成
50%/50%）。
趋势：经典金叉/死叉双均线状态——20 日均线 > 60 日均线。不要求收盘同时站上
20 日均线，只看两条均线谁在上面；20 日线从下方穿到上方那天开始算达标（金
叉），直到 20 日线又跌回 60 日线下方（死叉）才不达标，不受收盘单日回落影响。

双均线状态这个原始值来自 factor_management.factors_low（LowFactors）；本文件
只做"选哪个标的、配多少权重"这个决策。

2026-12-10 去掉了黄金止损+买回冷却——没有任何回测依据支撑这条规则，黄金现在
完全只看上面的双均线状态。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, List, Optional, Sequence

from zstock.common.book_codes import BANK, BOND, BOND30, GOLD
from zstock.common.utils.common_utils import normalize_code, normalize_date
from zstock.data_management.query_service import get_data_query_service
from zstock.factor_management.factors_low import LowFactors

WEIGHT_30Y = 0.35
WEIGHT_10Y = 0.35
WEIGHT_SLEEVE = 0.30


def _defense_trend_ok(
    closes: Dict[str, Sequence[float]],
    code: str,
    params: Optional[dict] = None,
) -> bool:
    """经典金叉/死叉双均线状态：20 日均线 > 60 日均线。历史不够则不达标。"""
    from zstock.strategy_management.market_book import is_ready, resolve_book_cfg

    series = list(closes.get(code) or [])
    i = len(series) - 1
    if i < 0 or not is_ready(closes, code, i, params=params):
        return False
    cfg = resolve_book_cfg(params)
    short_n = int(cfg.get("gold_ma_short", 20) or 20)
    trend_n = int(cfg.get("gold_ma_trend", 60) or 60)
    return LowFactors.dual_ma_trend(series, i, short_n, trend_n) is True


def low_volatility_targets(
    closes: Dict[str, Sequence[float]],
    params: Optional[dict] = None,
    *,
    allow_gold: bool = True,
    exclude: Optional[set] = None,
) -> Dict[str, float]:
    out: Dict[str, float] = {}
    excluded = {normalize_code(str(c)) for c in (exclude or set())}

    def add(code: str, weight: float) -> None:
        if weight > 1e-8:
            out[code] = out.get(code, 0.0) + weight

    add(BOND30, WEIGHT_30Y)
    add(BOND, WEIGHT_10Y)
    # 黄金/银行这档 30%：不选 ETF 轮动当天已经持有的那只，避免同一只标的被
    # 两个 sleeve 各自独立选中、实际敞口被悄悄叠加。exclude 没传时（比如老
    # 调用方/单测）行为和之前完全一样。
    gold_ok = (
        allow_gold
        and GOLD not in excluded
        and _defense_trend_ok(closes, GOLD, params=params)
    )
    bank_ok = BANK not in excluded and _defense_trend_ok(closes, BANK, params=params)
    if gold_ok:
        add(GOLD, WEIGHT_SLEEVE)
    elif bank_ok:
        add(BANK, WEIGHT_SLEEVE)
    else:
        # 都不达标：不再买政金债，平分给 30 年/10 年国债（各 +一半，变成 50/50）。
        add(BOND30, WEIGHT_SLEEVE / 2.0)
        add(BOND, WEIGHT_SLEEVE / 2.0)
    return out


class LowVolatilityStrategy:
    """不接收行情入参。select 自己查日线，返回 {代码: 权重}。

    2026-12-12 修复：`select` 之前不接收 `params`，`low_volatility_targets`
    收到 `params=None` 后 `_defense_trend_ok`/`resolve_book_cfg` 会直接读
    磁盘上的 `strategy_params.json`，完全绕过 `StrategyPipeline
    (config_override=...)` 传入的覆盖值——`gold_ma_short`/`gold_ma_trend`
    这类参数只靠 config_override 设置时，在真实回测里不会生效（和
    strategy_etf/rotation.py 里 IndustryEtfStrategy 的同一个 bug）。
    """

    def __init__(self, query_service=None):
        self._query_service = query_service

    async def select(
        self,
        trade_date: Optional[str] = None,
        *,
        params: Optional[dict] = None,
        allow_gold: bool = True,
        exclude: Optional[set] = None,
    ) -> Dict[str, float]:
        td = _trade_day(trade_date)
        qs = self._query_service or get_data_query_service()
        closes = await _load_closes(qs, [BOND30, BOND, BANK, GOLD], td)
        return low_volatility_targets(
            closes, params=params, allow_gold=allow_gold, exclude=exclude
        )


def _trade_day(trade_date: Optional[str]) -> str:
    if trade_date:
        return normalize_date(trade_date)
    return datetime.now().strftime("%Y-%m-%d")


async def _load_closes(qs, codes: Sequence[str], trade_date: str) -> Dict[str, List[float]]:
    end = normalize_date(trade_date)
    start = (datetime.strptime(end, "%Y-%m-%d") - timedelta(days=500)).strftime("%Y-%m-%d")
    frames = await qs.get_ohlcv_batch(list(codes), start, end, period="daily")
    out: Dict[str, List[float]] = {}
    for code, frame in (frames or {}).items():
        if frame is None or getattr(frame, "empty", True) or "close" not in frame.columns:
            continue
        view = frame
        if "trade_date" in frame.columns:
            days = frame["trade_date"].map(lambda x: normalize_date(str(x)[:10]))
            view = frame.loc[days <= end].sort_values("trade_date")
        closes = []
        for value in view["close"].tolist():
            try:
                px = float(value)
            except (TypeError, ValueError):
                continue
            if px > 0:
                closes.append(px)
        if closes:
            out[normalize_code(str(code))] = closes
    return out
