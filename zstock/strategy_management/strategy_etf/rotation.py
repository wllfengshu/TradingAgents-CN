"""行业 ETF 轮动策略。自己向 query_service 要日线，输出要买的代码和权重。

池子（`book_codes.INDUSTRY_ETFS`）里近 N 日收益为正、且不低于指数同窗口收益的，按收益高低排序。
两天回调不会把仍在上涨的品种打成 0 分。入选后按波动倒数加权。选不出或没用满的权重，
本策略不管——只返回实际选中的 ETF 权重（合计可以 < 1），空出来的仓位交给调用方
（sleeve_combine.combine_by_light）填低波，不在这里兜底国债。

买入没有宽限：新候选当天不达标（动量转负/跑输指数）就不能入选。已经持有的
有 `industry_exit_confirm_days`（默认 2）天确认期：要连续不达标满这个天数才
真退出；确认期内强制保留，不被 `pick_codes` 排名挤出。持有侧 `industry_exit_below_ma20`：均线仍多头时，收盘连续 N 日跌破
MA20 也退出（新仓不要求站上 MA20 才买）。`industry_cluster_cap_enabled`：
粗分主题簇内同时持有不超过 `industry_cluster_max_per_group` 只。

2026-12-10 删除了这里曾经算的"国债兜底"：调用方 combine_by_light 只认
INDUSTRY_ETFS 这个集合里的代码，国债不在其中，之前这里算出的国债权重从来没
被用过（已经在 README 里写明"合成时同样不拿这只国债，空余全部给低波"），是
确认过的死代码，删掉后行为不变。

动量/相对强度/波动/均线位置这几个原始值来自 factor_management.factors_etf
（EtfFactors）；本文件只做排名、换仓缓冲、反波动加权、单票上限这些选择和组合决策。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional, Sequence

from zstock.common.book_codes import BOOK_OHLCV_CODES
from zstock.common.utils.common_utils import normalize_code, normalize_date
from zstock.data_management.query_service import get_data_query_service
from zstock.factor_management.factors_etf import EtfFactors
from zstock.strategy_management.strategy_etf.clusters import (
    apply_cluster_cap,
    resolve_cluster_of,
)
from zstock.strategy_management.strategy_etf.rankers import combo_rank_scores

logger = logging.getLogger(__name__)


def _consecutive_close_below_ma(
    series: Sequence[float],
    i: int,
    ma_window: int,
    confirm_days: int,
) -> bool:
    """截至 i（含）是否已连续 confirm_days 日收盘低于 ma_window 日均线。"""
    if confirm_days <= 0 or i < 0:
        return False
    streak = 0
    for j in range(i, -1, -1):
        above = EtfFactors.etf_above_ma(series, j, ma_window)
        if above is False:
            streak += 1
            if streak >= confirm_days:
                return True
        elif above is True:
            break
        else:
            break
    return False


def _held_ma20_exit_triggered(
    closes: Dict[str, Sequence[float]],
    code: str,
    *,
    held_set: set,
    ma_window: int,
    confirm_days: int,
    enabled: bool,
) -> bool:
    if not enabled or confirm_days <= 0 or code not in held_set:
        return False
    series = closes.get(code) or []
    from zstock.strategy_management.market_book import end_i

    i = end_i(closes, code)
    if i < 0:
        return False
    return _consecutive_close_below_ma(series, i, ma_window, confirm_days)


def _mom_rel_gate_passed(
    closes: Dict[str, Sequence[float]],
    code: str,
    i: int,
    index_series: Sequence[float],
    index_i: int,
    mom_window: int,
    rel_gate: float,
) -> bool:
    """动量 > 0 且不输指数（rel_gate）。任一端算不出就当没通过（不能悄悄放行）。"""
    series = closes.get(code) or []
    etf_ret = EtfFactors.etf_mom(series, i, mom_window)
    if etf_ret is None or etf_ret <= 0:
        return False
    rel = EtfFactors.etf_rel_strength(series, index_series, i, index_i, mom_window)
    return rel is not None and rel >= rel_gate


def _gate_fail_streak(
    closes: Dict[str, Sequence[float]],
    code: str,
    i: int,
    index_series: Sequence[float],
    index_i: int,
    mom_window: int,
    rel_gate: float,
    max_check: int,
) -> int:
    """从 i（今天）往回数，这只 ETF 连续没通过动量/相对强度门槛多少天。

    数到 max_check 天就停（够用了，不用算到比确认期还长）；某天算不出（历史不够）
    按失败计，和 _mom_rel_gate_passed 的"不能悄悄放行"保持一致。
    """
    streak = 0
    ci, cii = i, index_i
    while streak < max_check and ci >= 0 and cii >= 0:
        if _mom_rel_gate_passed(closes, code, ci, index_series, cii, mom_window, rel_gate):
            break
        streak += 1
        ci -= 1
        cii -= 1
    return streak


def industry_targets(
    closes: Dict[str, Sequence[float]],
    held: Optional[Iterable[str]] = None,
    params: Optional[dict] = None,
    *,
    exclude: Optional[Iterable[str]] = None,
    protected: Optional[Iterable[str]] = None,
) -> Dict[str, float]:
    """行业 ETF 池子的动量权重。选不出或权重没用满都不额外补仓，原样返回。

    exclude：今天硬性排除的代码（比如刚触发止损），当天完全不参与排序，也不
    会被 held 的排名容忍带carry住——和"已持有但排名下滑"是两种不同的退出，
    不走 industry_exit_confirm_days 那条确认期。

    protected：2026-12-12 新增，最短持有天数（industry_min_hold_days）还没
    到的代码，由调用方（pipeline.py）按 current_positions 的 entry_date 算好
    传进来。这些代码不管门槛有没有通过、排名有没有被挤出前 top_n+rank_
    buffer 名额，都强制保留在 chosen 里——和 exclude 是相反的两极：exclude
    是"不管你多好，今天都不能选"（止损），protected 是"不管你多差，今天都
    不能卖"（最短持有）。两者不会同时命中同一个代码：止损触发的代码会从
    exclude_set 里被踢出 industry_etfs 候选池本身，不会再出现在这里的
    protected 判断里。
    """
    from zstock.strategy_management.market_book import (
        cap_weights,
        end_i,
        is_ready,
        pick_codes,
        portfolio_vol,
        resolve_book_cfg,
        trailing_chunk,
    )

    cfg = resolve_book_cfg(params)
    exclude_set = {normalize_code(str(c)) for c in (exclude or [])}
    industry_etfs = tuple(c for c in cfg["industry_etfs"] if c not in exclude_set)
    # protected 只在 industry_etfs（已经排除止损代码）范围内生效——止损永远
    # 优先于最短持有，一只代码不会同时被两边判定。
    protected_set = {normalize_code(str(c)) for c in (protected or [])} & set(industry_etfs)
    mom_window = int(cfg["mom_window"])
    vol_window = int(cfg["vol_window"])
    top_n = int(cfg["top_n"])
    rank_buffer = int(cfg["rank_buffer"])
    max_weight = float(cfg["max_weight"])
    vol_target = float(cfg["vol_target"])
    rel_gate = float(cfg.get("industry_rel_index_gate", 0.0) or 0.0)
    exit_confirm_days = int(cfg.get("industry_exit_confirm_days", 0) or 0)
    min_pos = int(cfg.get("industry_min_positive_mom", 0) or 0)
    # 2026-12-12 修复：`cfg` 来自 resolve_book_cfg，缺失的键早就被填成默认值
    # 0.30 了——这里的 `or 0.30` 只会在显式配成 0.0（比如想完全关掉"行业
    # 动量不足就收窄仓位"这条规则）时把它悄悄改回 0.30，和配置意图相反。
    # 去掉 `or`。同一行其余几个 `or` 的默认值本身就是 0，不受这个问题影响，
    # 不用动。
    narrow_cap = float(cfg.get("industry_narrow_max_weight", 0.30))
    exit_ma20 = bool(cfg.get("industry_exit_below_ma20", False))
    ma20_window = int(cfg.get("gold_ma_short", 20) or 20)
    ma20_confirm = int(cfg.get("industry_exit_below_ma20_confirm_days", 2) or 0)
    cluster_of = resolve_cluster_of(params)
    cluster_cap = int(cfg.get("industry_cluster_max_per_group", 2) or 2)
    index_code = str(cfg.get("index_code") or "399300")
    # 2026-12-12 新增（默认关闭，不改变现有生产行为）：排序分改用"等权排名
    # 组合分"（纯动量 + 风险调整动量 + 趋势稳定度，三者当天横截面百分位排名
    # 取均值）而不是纯动量值本身——样本外 IC 检验（见
    # research_etf_rotation_ic.py）显示这个组合分在 2023/2024 两个坏年份
    # 的 IC 从"显著为负"降到"接近噪音"，2025/2026 不受损甚至更好。只影响
    # "гate 通过之后谁排名靠前"，不改变 gate 本身（动量>0 且跑赢指数这条
    # 准入条件完全不变）。显式传 "combo" 才会启用，默认 "momentum" 行为
    # 和改动前完全一致。
    rank_score_mode = str(cfg.get("industry_rank_score", "momentum") or "momentum")
    # 排序分口径：默认纯动量（下面直接用 etf_ret），"combo" 才额外算组合分。
    # 具体算法在 rankers.py，这里只按名字取结果，主流程保持"门槛→排序→选谁"。
    combo_rank = (
        combo_rank_scores(
            closes,
            industry_etfs,
            mom_window=mom_window,
            vol_window=vol_window,
            params=params,
        )
        if rank_score_mode == "combo"
        else {}
    )
    if not any(closes.get(code) for code in industry_etfs):
        return {}
    held_list = [code for code in (held or []) if code in industry_etfs]
    held_set = set(held_list)
    index_series = closes.get(index_code) or []
    index_i = end_i(closes, index_code)
    index_ret = (
        EtfFactors.etf_mom(index_series, index_i, mom_window) if index_i >= 0 else None
    )
    if index_ret is None:
        # 指数数据缺失/历史不够：没法验证"不输大盘"这条核心准入条件，不能悄悄放行。
        # 整个门槛当天不通过，当天不选任何行业ETF（调用方把空出来的仓位交给低波）。
        logger.warning(
            "行业ETF轮动：指数 %s 数据缺失或历史不足（mom_window=%s），"
            "无法验证相对强度门槛，当天不选任何行业ETF",
            index_code,
            mom_window,
        )
        return {}
    ranked: List[tuple[float, str]] = []
    exit_grace_set: set[str] = set()
    positive_n = 0
    for code in industry_etfs:
        series = closes.get(code) or []
        i = end_i(closes, code)
        if i < 0:
            continue
        if not is_ready(closes, code, i, params=params):
            continue
        if _held_ma20_exit_triggered(
            closes,
            code,
            held_set=held_set,
            ma_window=ma20_window,
            confirm_days=ma20_confirm,
            enabled=exit_ma20,
        ):
            continue
        etf_ret = EtfFactors.etf_mom(series, i, mom_window)
        mom_positive = etf_ret is not None and etf_ret > 0
        if mom_positive:
            positive_n += 1
        rel = EtfFactors.etf_rel_strength(series, index_series, i, index_i, mom_window)
        # gate 本身永远用纯动量判断，不受 rank_score_mode 影响——这条准入
        # 条件（动量>0 且跑赢指数）是现有风控，combo 排名分只决定"通过之后
        # 谁排前面"，不改变"谁能通过"。
        mom_rel_ok = mom_positive and rel is not None and rel >= rel_gate
        if not mom_rel_ok:
            # 动量转负或跑输指数：新候选当天直接淘汰；已经持有的给
            # exit_confirm_days 天确认期，要连续失败满这个天数才真退出，避免
            # 一天的噪音（比如大盘单日异动）就把换手成本打出去。确认期内不进
            # ranked（避免 0 分垫底的排名位次把 top_n+rank_buffer 挤出），由
            # exit_grace_set 在 pick_codes 之后强制并入 chosen。
            if code in held_set and exit_confirm_days > 0:
                fail_streak = _gate_fail_streak(
                    closes, code, i, index_series, index_i,
                    mom_window, rel_gate, exit_confirm_days,
                )
                if fail_streak < exit_confirm_days:
                    exit_grace_set.add(code)
            continue
        score = combo_rank.get(code, 0.0) if rank_score_mode == "combo" else float(etf_ret)
        ranked.append((score, code))
    ranked.sort(reverse=True)
    chosen = pick_codes(
        ranked, held_list, top_n=top_n, rank_buffer=rank_buffer
    )
    forced: set[str] = set()
    if protected_set or exit_grace_set:
        # 最短持有 / 退出确认宽限：强制留住；但持有侧 MA20 连续下破已触发则不再
        # 保护（同止损优先级：风控出场 > 宽限）。
        ma20_exited = {
            code
            for code in held_set
            if _held_ma20_exit_triggered(
                closes,
                code,
                held_set=held_set,
                ma_window=ma20_window,
                confirm_days=ma20_confirm,
                enabled=exit_ma20,
            )
        }
        if protected_set:
            protected_set -= ma20_exited
        if exit_grace_set:
            exit_grace_set -= ma20_exited
        forced = set(protected_set) | set(exit_grace_set)
        if forced:
            for code in industry_etfs:
                if code in forced and code not in chosen:
                    chosen.append(code)
    if cluster_of:
        # 簇上限只在最终名单上施加一次，并把 forced 传进去作为最高优先级，
        # 避免第二次选簇把宽限/最短持有股按排名挤掉。
        chosen = apply_cluster_cap(
            chosen,
            ranked,
            top_n=top_n,
            cluster_of=cluster_of,
            max_per_cluster=cluster_cap,
            forced=forced,
        )
    if not chosen:
        return {}

    kept: List[str] = []
    vols: List[float] = []
    series_ret: List[List[float]] = []
    for code in chosen:
        i = end_i(closes, code)
        prices = trailing_chunk(closes[code], i, vol_window + 1)
        if prices is None:
            continue
        rets = [prices[k] / prices[k - 1] - 1.0 for k in range(1, len(prices))]
        vol = EtfFactors.etf_vol(closes[code], i, vol_window)
        if vol is None or vol <= 1e-6:
            continue
        kept.append(code)
        vols.append(vol)
        series_ret.append(rets)
    if not kept:
        return {}
    inv = [1.0 / vol for vol in vols]
    total = sum(inv)
    raw = cap_weights(
        {code: weight / total for code, weight in zip(kept, inv)}, max_weight
    )
    port = portfolio_vol(series_ret, [raw[code] for code in kept])
    scale = vol_target / port if port > vol_target else 1.0
    targets: Dict[str, float] = {}
    used = 0.0
    for code in kept:
        targets[code] = raw[code] * scale
        used += targets[code]
    if min_pos > 0 and positive_n < min_pos and used > narrow_cap:
        shrink = narrow_cap / used
        for code in list(targets):
            targets[code] *= shrink
    return {code: weight for code, weight in targets.items() if weight > 1e-8}


def resolve_min_hold_days(params=None) -> int:
    """行业 ETF 最短持有天数（日历日）。

    归属本模块：这是 ETF 轮动自己的持有周期，不是灯/风格层的仓位参数，
    所以读数也放在这里，pipeline 不再直接翻 `book_regime` 的键。

    配置位置暂时仍是 `book_regime.industry_min_hold_days`（保持现有 JSON 与
    回测口径不变）；同时支持未来的分节写法 `book_regime.industry_etf.
    min_hold_days`，两者都给时以分节为准。
    """
    from zstock.strategy_management.market_book import resolve_book_cfg

    cfg = resolve_book_cfg(params)
    section = cfg.get("industry_etf") or {}
    raw = section.get("min_hold_days", cfg.get("industry_min_hold_days", 0))
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


class IndustryEtfStrategy:
    """不接收行情入参。select 自己查日线，返回 {代码: 权重}。

    2026-12-12 修复：`select` 之前不接收 `params`，`industry_targets` 收到
    `params=None` 后 `resolve_book_cfg` 会直接读磁盘上的 `strategy_params.
    json`，完全绕过 `StrategyPipeline(config_override=...)` 传入的覆盖值
    ——任何只靠 config_override（不是真的改 JSON 文件）设置的 book_regime
    参数（top_n/rank_buffer/industry_rel_index_gate/industry_rank_score 等）
    在真实回测里都不会生效。调用方（pipeline.py）现在会把 `cfg`（已经
    套用过 config_override 的完整配置）传进来。"""

    def __init__(self, query_service=None):
        self._query_service = query_service

    async def select(
        self,
        trade_date: Optional[str] = None,
        held: Optional[Iterable[str]] = None,
        *,
        params: Optional[dict] = None,
        exclude: Optional[Iterable[str]] = None,
        protected: Optional[Iterable[str]] = None,
    ) -> Dict[str, float]:
        td = _trade_day(trade_date)
        qs = self._query_service or get_data_query_service()
        closes = await _load_closes(qs, list(BOOK_OHLCV_CODES), td)
        return industry_targets(
            closes, held=held, params=params, exclude=exclude, protected=protected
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
