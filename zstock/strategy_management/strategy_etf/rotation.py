"""行业 ETF 轮动策略。自己向 query_service 要日线，输出要买的代码和权重。

池子（`book_codes.INDUSTRY_ETFS`）里近 N 日收益为正、且不低于指数同窗口收益的，按收益高低排序。
两天回调不会把仍在上涨的品种打成 0 分。入选后按波动倒数加权。选不出或没用满的权重，
本策略不管——只返回实际选中的 ETF 权重（合计可以 < 1），空出来的仓位交给调用方
（sleeve_combine.combine_by_light）填低波，不在这里兜底国债。

买入严、卖出松：新买要动量 > 0 且跑赢指数；已经持有的只要动量还 > 0 就留着，
只是跑输指数不卖。动量 ≤ 0 连续满 `industry_exit_confirm_days` 天、掉出排名缓冲、
止损或红灯才卖。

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

logger = logging.getLogger(__name__)




def _mom_fail_streak(series: Sequence[float], i: int, mom_window: int, max_check: int) -> int:
    """从 i（今天）往回数，连续多少天动量 ≤ 0（算不出也算失败），数到 max_check 为止。"""
    streak = 0
    while streak < max_check and i - streak >= 0:
        ret = EtfFactors.etf_mom(series, i - streak, mom_window)
        if ret is not None and ret > 0:
            break
        streak += 1
    return streak


def industry_targets(
    closes: Dict[str, Sequence[float]],
    held: Optional[Iterable[str]] = None,
    params: Optional[dict] = None,
    *,
    exclude: Optional[Iterable[str]] = None,
) -> Dict[str, float]:
    """行业 ETF 池子的选码结果 + 内部相对权重（合计 1，波动倒数加权）。

    2026-12-23 分层收敛：本函数只负责"选哪些标的、彼此相对权重是多少"；
    单只上限由外层合成层施加，开仓与整体缩仓由外层"灯 + 波动率刹车"决定。
    选不出就返回空字典，不额外补仓。

    exclude：今天硬性排除的代码（比如刚触发止损），当天完全不参与排序，也不
    会被 held 的排名容忍带carry住——和"已持有但排名下滑"是两种不同的退出，
    不走 industry_exit_confirm_days 那条确认期。
    """
    from zstock.strategy_management.market_book import (
        end_i,
        is_ready,
        pick_codes,
        resolve_book_cfg,
        trailing_chunk,
    )

    cfg = resolve_book_cfg(params)
    exclude_set = {normalize_code(str(c)) for c in (exclude or [])}
    industry_etfs = tuple(c for c in cfg["industry_etfs"] if c not in exclude_set)
    mom_window = int(cfg["mom_window"])
    vol_window = int(cfg["vol_window"])
    top_n = int(cfg["top_n"])
    rank_buffer = int(cfg["rank_buffer"])
    rel_gate = float(cfg.get("industry_rel_index_gate", 0.0) or 0.0)
    exit_confirm_days = int(cfg.get("industry_exit_confirm_days", 0) or 0)
    index_code = str(cfg.get("index_code") or "399300")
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
        logger.error(
            "行业ETF轮动：指数 %s 数据缺失或历史不足（mom_window=%s），"
            "无法验证相对强度门槛，当天不选任何行业ETF",
            index_code,
            mom_window,
        )
        return {}
    ranked: List[tuple[float, str]] = []
    exit_grace_set: set[str] = set()
    for code in industry_etfs:
        series = closes.get(code) or []
        i = end_i(closes, code)
        if i < 0:
            continue
        if not is_ready(closes, code, i, params=params):
            continue
        etf_ret = EtfFactors.etf_mom(series, i, mom_window)
        mom_positive = etf_ret is not None and etf_ret > 0
        rel = EtfFactors.etf_rel_strength(series, index_series, i, index_i, mom_window)
        beats_index = rel is not None and rel >= rel_gate
        if not mom_positive or not (code in held_set or beats_index):
            # 确认期内的持仓不进 ranked，在 pick_codes 之后强制并入 chosen。
            if (
                code in held_set
                and exit_confirm_days > 0
                and _mom_fail_streak(series, i, mom_window, exit_confirm_days) < exit_confirm_days
            ):
                exit_grace_set.add(code)
            continue
        ranked.append((float(etf_ret), code))
    ranked.sort(reverse=True)
    chosen = pick_codes(
        ranked, held_list, top_n=top_n, rank_buffer=rank_buffer
    )
    for code in industry_etfs:
        if code in exit_grace_set and code not in chosen:
            chosen.append(code)
    if not chosen:
        return {}

    kept: List[str] = []
    vols: List[float] = []
    for code in chosen:
        i = end_i(closes, code)
        prices = trailing_chunk(closes[code], i, vol_window + 1)
        if prices is None:
            continue
        vol = EtfFactors.etf_vol(closes[code], i, vol_window)
        if vol is None or vol <= 1e-6:
            continue
        kept.append(code)
        vols.append(vol)
    if not kept:
        return {}
    # 2026-12-23 分层收敛：子策略只做标的选择与内部相对权重（波动倒数）。
    # 单只上限和同行业合计上限由外层 fit_industry_beside_stocks 唯一施加；
    # 开仓与整体缩仓由外层"灯 + 波动率刹车"唯一决定。
    inv = [1.0 / vol for vol in vols]
    total = sum(inv)
    targets = {
        code: weight / total for code, weight in zip(kept, inv) if weight / total > 1e-8
    }
    return targets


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
    ) -> Dict[str, float]:
        td = _trade_day(trade_date)
        qs = self._query_service or get_data_query_service()
        closes = await _load_closes(qs, list(BOOK_OHLCV_CODES), td)
        return industry_targets(
            closes, held=held, params=params, exclude=exclude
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
