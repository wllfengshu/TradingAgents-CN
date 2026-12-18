"""低波防御策略。自己向 query_service 要日线，输出要买的代码和权重。

合计 100%：30 年国债、10 年国债各 35%，其余 30% 只买一只：黄金趋势达标就买
黄金；黄金不达标——2026-12-13 起不再看银行（银行已经移进行业 ETF 轮动池，
走和另外9只标的一样的"动量>0且跑赢指数"主动判断，不再是低波这边被动的
双均线防御选项，见 book_codes.py 的改动说明）；2026-12-10 起也不再买政金债
（波动太小，对低波整体收益没有实质贡献）——黄金不达标，直接平分给 30 年/
10 年国债（各 +15%，变成 50%/50%）。
黄金机动 30% 趋势（2026-12-18，方案 A）：
  大方向 20 日均线 > 60 日均线（死叉出场）；均线仍多头时，收盘连续 N 日（默认
  2，见 book_regime.gold_price_confirm_days）跌破 20 日均线也出场；重新进场需
  连续 N 日收盘站上 20 日均线。单日跌破短均线不触发（N≥2）。

原始值来自 factor_management.factors_low（LowFactors.gold_sleeve_ok）；本文件
只做"选哪个标的、配多少权重"这个决策。

2026-12-10 去掉了黄金止损+买回冷却——没有任何回测依据支撑那条规则；账户层仍
保留 gold_hard_stop_pct 硬止损（pipeline），与本处趋势过滤并列。

2026-12-12：三档权重改为可配置（`book_regime.low_vol_bond30_weight` /
`low_vol_bond10_weight` / `low_vol_sleeve_weight`），之前硬编码在下面这三个
模块常量里，改 JSON 不会有任何效果。常量本身保留，作为 `params=None`（没传
配置，比如老调用方/单测）时的默认值，且数值和原硬编码值完全一致，不改变
默认行为。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, List, Optional, Sequence

from zstock.common.book_codes import BOND, BOND30, GOLD
from zstock.common.utils.common_utils import normalize_code, normalize_date
from zstock.data_management.query_service import get_data_query_service
from zstock.factor_management.factors_low import LowFactors

WEIGHT_30Y = 0.35
WEIGHT_10Y = 0.35
WEIGHT_SLEEVE = 0.30


def _resolve_weights(params: Optional[dict]) -> tuple[float, float, float]:
    from zstock.strategy_management.market_book import resolve_book_cfg

    cfg = resolve_book_cfg(params)
    # 2026-12-12 修复：同一个 falsy-zero 问题在这里被独立重犯了一次——
    # resolve_book_cfg 已经把缺失的键填成默认值，这里的 `or WEIGHT_30Y`
    # 只会在结果恰好是显式配置的 0.0 时把它改回默认值,不是在处理"键缺失"
    # （那种情况 resolve_book_cfg 早就填好了默认值）,纯粹是多余且有害的
    # 第二次兜底。去掉 `or`,和 strategy_config.py::get_book_regime_config
    # 修复后的写法保持一致。
    return (
        float(cfg.get("low_vol_bond30_weight", WEIGHT_30Y)),
        float(cfg.get("low_vol_bond10_weight", WEIGHT_10Y)),
        float(cfg.get("low_vol_sleeve_weight", WEIGHT_SLEEVE)),
    )


def _defense_trend_ok(
    closes: Dict[str, Sequence[float]],
    code: str,
    params: Optional[dict] = None,
) -> bool:
    """低波机动仓黄金是否达标：双均线多头 + 连续 N 日价在短均线上方（方案 A）。"""
    from zstock.strategy_management.market_book import is_ready, resolve_book_cfg

    series = list(closes.get(code) or [])
    i = len(series) - 1
    if i < 0 or not is_ready(closes, code, i, params=params):
        return False
    cfg = resolve_book_cfg(params)
    short_n = int(cfg.get("gold_ma_short", 20) or 20)
    trend_n = int(cfg.get("gold_ma_trend", 60) or 60)
    confirm = int(cfg.get("gold_price_confirm_days", 2) or 0)
    return (
        LowFactors.gold_sleeve_ok(
            series, i, short_n, trend_n, price_confirm_days=confirm
        )
        is True
    )


def _has_price_history(closes: Dict[str, Sequence[float]], code: str) -> bool:
    """标的是否有任何真实行情（不要求达到 min_history，只要求"存在"）。

    2026-12-12 修复：之前 BOND30（三十年国债 ETF，511090）不管有没有数据都
    会被无条件分配权重——这只 ETF 真实数据从 2023-06-13 才开始，2020~2023
    年中之前完全不存在。回测对没有当日行情的持仓按 name_rets=0.0 处理（见
    backtester.py::_mark_to_market_and_fill_entries），结果是低波 sleeve 里
    一部分资金（样本实测单日最高过 50%）长期"押"在一个不存在的标的上，
    每天收益被强制记成 0%，悄悄拉低了 2020~2023 年中这段历史的真实低波
    sleeve 表现，且不报错、不产生任何异常日志——比直接报错更危险。这里给
    BOND30（以及理论上同样可能缺数据的 BOND）加上和黄金/银行同等级别的
    "有没有数据"检查，没有就把权重让给确认有数据的那一个。
    """
    return bool(closes.get(code))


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

    weight_30y, weight_10y, weight_sleeve = _resolve_weights(params)
    bond30_ok = _has_price_history(closes, BOND30)
    bond10_ok = _has_price_history(closes, BOND)

    def add_bond_pair(total_weight: float) -> None:
        """30 年/10 年国债各占一半；任一缺数据时，全部给另一个；两个都缺数据
        时这部分权重彻底放弃（不能凭空造一个标的接住它）。"""
        half = total_weight / 2.0
        if bond30_ok and bond10_ok:
            add(BOND30, half)
            add(BOND, half)
        elif bond10_ok:
            add(BOND, total_weight)
        elif bond30_ok:
            add(BOND30, total_weight)
        # 两者都没有数据：这部分权重不分配，不是本函数能兜底的场景。

    add_bond_pair(weight_30y + weight_10y)
    # 这档 30% 只看黄金：不选 ETF 轮动当天已经持有的黄金，避免同一只标的被
    # 两个 sleeve 各自独立选中、实际敞口被悄悄叠加。exclude 没传时（比如老
    # 调用方/单测）行为和之前完全一样。
    # 2026-12-13（用户确认）：银行（512800）不再作为这档的备选——它已经移进
    # 行业 ETF 轮动池（见 book_codes.py 的改动说明），低波这边黄金不达标时
    # 不再退而求其次看银行的双均线状态，直接平分给两只国债。
    gold_ok = (
        allow_gold
        and GOLD not in excluded
        and _defense_trend_ok(closes, GOLD, params=params)
    )
    if gold_ok:
        add(GOLD, weight_sleeve)
    else:
        # 不达标：不再买政金债，平分给 30 年/10 年国债（各 +一半，变成 50/50）。
        add_bond_pair(weight_sleeve)
    return out


def park_weights() -> Dict[str, float]:
    """没有数据源时的默认停泊仓：全仓十年国债。

    "空仓停在哪里"是低波层自己的决定——合成层只负责把这份结果填进剩余
    权重。2026-12-15 之前这个 `{"511260": 1.0}` 直接写在 pipeline 里，
    等于让合成层替低波层决定标的。
    """
    return {BOND: 1.0}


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
        # 2026-12-13：不再查 BANK——这个 sleeve 已经不会选中它（见
        # low_volatility_targets 的改动说明），少查一只标的。
        closes = await _load_closes(qs, [BOND30, BOND, GOLD], td)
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
