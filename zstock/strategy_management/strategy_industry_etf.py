"""行业 ETF 策略。自己向 query_service 要日线，输出要买的代码和权重。

七只行业 ETF 里，近 20 日收益为正、且不低于指数的，按收益高低排序。
两天回调不会把仍在上涨的品种打成 0 分。入选后按波动倒数加权。空出来的权重买国债。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Optional, Sequence

from zstock.common.book_codes import BOOK_OHLCV_CODES
from zstock.common.utils.common_utils import normalize_code, normalize_date
from zstock.data_management.query_service import get_data_query_service

logger = logging.getLogger(__name__)


def bond_code(
    closes: Dict[str, Sequence[float]], i: int, params: Optional[dict] = None
) -> str:
    """行业仓剩余资金买哪只国债。十年国债日线够长用十年，否则用五年。"""
    from zstock.strategy_management.market_book import is_ready, resolve_book_cfg

    cfg = resolve_book_cfg(params)
    bond = str(cfg["bond_code"])
    fallback = str(cfg["bond_fallback"])
    if is_ready(closes, bond, i, params=params):
        return bond
    return fallback


def industry_targets(
    closes: Dict[str, Sequence[float]],
    held: Optional[Iterable[str]] = None,
    params: Optional[dict] = None,
) -> Dict[str, float]:
    """七只行业 ETF 的动量权重，剩余买入国债。"""
    from zstock.strategy_management.market_book import (
        annual_vol,
        cap_weights,
        end_i,
        is_ready,
        pick_codes,
        portfolio_vol,
        resolve_book_cfg,
        sma,
        trailing_chunk,
        trailing_ret,
    )

    cfg = resolve_book_cfg(params)
    industry_etfs = cfg["industry_etfs"]
    mom_window = int(cfg["mom_window"])
    vol_window = int(cfg["vol_window"])
    top_n = int(cfg["top_n"])
    rank_buffer = int(cfg["rank_buffer"])
    max_weight = float(cfg["max_weight"])
    vol_target = float(cfg["vol_target"])
    rel_gate = float(cfg.get("industry_rel_index_gate", 0.0) or 0.0)
    min_pos = int(cfg.get("industry_min_positive_mom", 0) or 0)
    narrow_cap = float(cfg.get("industry_narrow_max_weight", 0.30) or 0.30)
    exit_ma20 = bool(cfg.get("industry_exit_below_ma20", False))
    index_code = str(cfg.get("index_code") or "399300")
    if not any(closes.get(code) for code in industry_etfs):
        return {str(cfg["bond_code"]): 1.0}
    held_set = [code for code in (held or []) if code in industry_etfs]
    index_series = closes.get(index_code) or []
    index_i = end_i(closes, index_code)
    index_ret = (
        trailing_ret(index_series, index_i, mom_window) if index_i >= 0 else None
    )
    if index_ret is None:
        # 指数数据缺失/历史不够：没法验证"不输大盘"这条核心准入条件，不能悄悄放行。
        # 整个门槛当天不通过，全部转国债，而不是让 index_ret is not None 的判断静默跳过。
        logger.warning(
            "行业ETF轮动：指数 %s 数据缺失或历史不足（mom_window=%s），"
            "无法验证相对强度门槛，当天不选任何行业ETF，全部转国债",
            index_code,
            mom_window,
        )
        bond = bond_code(closes, end_i(closes, str(cfg["bond_code"])), params=params)
        return {bond: 1.0}
    ranked: List[tuple[float, str]] = []
    positive_n = 0
    for code in industry_etfs:
        series = closes.get(code) or []
        i = end_i(closes, code)
        if i < 0:
            continue
        if not is_ready(closes, code, i, params=params):
            continue
        etf_ret = trailing_ret(series, i, mom_window)
        score = float(etf_ret) if etf_ret is not None and etf_ret > 0 else 0.0
        if score > 0:
            positive_n += 1
        if score <= 0:
            continue
        if etf_ret < index_ret + rel_gate:
            continue
        if exit_ma20:
            ma = sma(series, i, 20)
            px = series[i] if 0 <= i < len(series) else None
            if ma is not None and px is not None and px < ma:
                continue
        ranked.append((score, code))
    ranked.sort(reverse=True)
    chosen = pick_codes(
        ranked, held_set, top_n=top_n, rank_buffer=rank_buffer
    )
    if exit_ma20:
        filtered = []
        for code in chosen:
            series = closes.get(code) or []
            i = end_i(closes, code)
            ma = sma(series, i, 20)
            px = series[i] if 0 <= i < len(series) else None
            if ma is not None and px is not None and px < ma:
                continue
            filtered.append(code)
        chosen = filtered
    bond = bond_code(closes, end_i(closes, str(cfg["bond_code"])), params=params)
    if not chosen:
        return {bond: 1.0}

    kept: List[str] = []
    vols: List[float] = []
    series_ret: List[List[float]] = []
    for code in chosen:
        i = end_i(closes, code)
        prices = trailing_chunk(closes[code], i, vol_window + 1)
        if prices is None:
            continue
        rets = [prices[k] / prices[k - 1] - 1.0 for k in range(1, len(prices))]
        vol = annual_vol(rets)
        if vol <= 1e-6:
            continue
        kept.append(code)
        vols.append(vol)
        series_ret.append(rets)
    if not kept:
        return {bond: 1.0}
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
        used = narrow_cap
    targets[bond] = targets.get(bond, 0.0) + max(0.0, 1.0 - used)
    return {code: weight for code, weight in targets.items() if weight > 1e-8}


class IndustryEtfStrategy:
    """不接收行情入参。select 自己查日线，返回 {代码: 权重}。"""

    def __init__(self, query_service=None):
        self._query_service = query_service

    async def select(
        self,
        trade_date: Optional[str] = None,
        held: Optional[Iterable[str]] = None,
    ) -> Dict[str, float]:
        td = _trade_day(trade_date)
        qs = self._query_service or get_data_query_service()
        closes = await _load_closes(qs, list(BOOK_OHLCV_CODES), td)
        return industry_targets(closes, held=held)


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
