"""按灯把截面、行业 ETF、低波三份结果和当前持仓合成一个目标仓。

绿灯先买股票，再买行业 ETF，最后用低波补满。
黄灯不再买新股票。截面还要的旧股票留下，腾出来的权重买行业 ETF，没占满的用低波补上。
红灯卖掉全部股票。行业 ETF 只留策略还要、而且已经持有的，不买新的，空余换成低波。
"""

from __future__ import annotations

from typing import Dict, Mapping

from zstock.common.book_codes import INDEX_CODE, INDUSTRY_ETFS, T0_CODES
from zstock.common.utils.common_utils import normalize_code

_INDUSTRY = {normalize_code(c) for c in INDUSTRY_ETFS}
_NOT_STOCK = _INDUSTRY | set(T0_CODES) | {INDEX_CODE}


def is_stock(code: str) -> bool:
    return normalize_code(code) not in _NOT_STOCK


def is_risky(code: str) -> bool:
    """股票和行业 ETF。低波债基、黄金不在这里。"""
    code = normalize_code(code)
    return is_stock(code) or code in _INDUSTRY


_ETF_SW2 = {
    "512480": {"半导体", "元件", "光学光电子", "消费电子", "电子化学品", "其他电子"},
    "512400": {"工业金属", "贵金属", "小金属", "能源金属", "金属新材料"},
    "512010": {"化学制药", "中药", "生物制品", "医药商业", "医疗器械", "医疗服务"},
    "159928": {"食品加工", "白酒", "非白酒", "饮料乳品", "调味发酵品", "休闲食品", "农产品加工"},
    "512880": {"证券"},
    "512660": {"航天装备", "航空装备", "地面兵装", "军工电子"},
    "512800": {"国有大型银行", "股份制银行", "城商行", "农商行"},
}


def _sw2_name(sector: str) -> str:
    text = str(sector or "")
    return text[3:] if text.startswith("SW2") else text


def theme_key(sector: str) -> str:
    """申万二级对应到七只行业 ETF 的哪一类。对不上的返回空。"""
    name = _sw2_name(sector)
    for etf, names in _ETF_SW2.items():
        if name in names:
            return etf
    return ""


def fit_industry_beside_stocks(
    industry: Mapping[str, float],
    stocks: Mapping[str, float],
    sector_by_code: Mapping[str, str],
    held_industry: Mapping[str, float],
    room: float,
    *,
    refill: bool = True,
) -> Dict[str, float]:
    """不买和手里股票同一类的行业 ETF。

    入选名单没变时沿用已有权重。refill 为真时，剩下的行业 ETF 占满 room。
    refill 为假时，被去掉的那一部分不转给其他行业 ETF，留给低波。
    """
    try:
        budget = float(room)
    except (TypeError, ValueError):
        budget = 0.0
    if budget <= 1e-12:
        return {}
    themes = {_sw2_name(sector_by_code.get(code, "")) for code in stocks}
    themes.discard("")
    blocked = {
        etf
        for etf, names in _ETF_SW2.items()
        if themes & names
    }
    raw = {
        code: weight
        for code, weight in _clean(industry).items()
        if code in _INDUSTRY
    }
    raw_total = sum(raw.values())
    fresh = {code: weight for code, weight in raw.items() if code not in blocked}
    held = {
        code: weight
        for code, weight in _clean(held_industry).items()
        if code in fresh
    }
    chosen = held if held and set(held) == set(fresh) else fresh
    chosen_total = sum(chosen.values())
    if chosen_total <= 1e-12 or raw_total <= 1e-12:
        return {}
    kept_raw = sum(raw[code] for code in fresh)
    allowed = budget if refill else budget * kept_raw / raw_total
    if allowed <= 1e-12:
        return {}
    scale = allowed / chosen_total
    return {code: weight * scale for code, weight in chosen.items()}


def inverse_vol_weights(
    stocks: Mapping[str, float],
    vol_by_code: Mapping[str, float],
    cap: float,
) -> Dict[str, float]:
    """在原有股票权重合计不变的前提下，按波动倒数分配，单只不超过 cap。"""
    cleaned = _clean(stocks)
    if not cleaned:
        return {}
    target = sum(cleaned.values())
    single = float(cap)
    known = [float(vol) for vol in vol_by_code.values() if vol and float(vol) > 0]
    fallback = sorted(known)[len(known) // 2] if known else 1.0
    inv = {
        code: 1.0 / (float(vol_by_code.get(code) or 0.0) or fallback)
        for code in cleaned
    }
    free = set(cleaned)
    assigned: Dict[str, float] = {}
    remaining = target
    while free and remaining > 1e-12:
        total_inv = sum(inv[code] for code in free)
        if total_inv <= 0:
            break
        capped = [
            code
            for code in free
            if remaining * inv[code] / total_inv > single + 1e-12
        ]
        if not capped or single <= 0:
            for code in free:
                assigned[code] = remaining * inv[code] / total_inv
            break
        for code in capped:
            assigned[code] = single
            remaining -= single
            free.remove(code)
    return {code: weight for code, weight in assigned.items() if weight > 1e-12}


def cap_stock_budget(stocks: Mapping[str, float], budget: float) -> Dict[str, float]:
    """股票权重合计不超过 budget。不超过时不放大。"""
    cleaned = {code: weight for code, weight in _clean(stocks).items() if is_stock(code)}
    total = sum(cleaned.values())
    try:
        room = float(budget)
    except (TypeError, ValueError):
        return cleaned
    if room <= 0:
        return {}
    if total <= room + 1e-12:
        return cleaned
    scale = room / total
    return {code: weight * scale for code, weight in cleaned.items()}


def risk_scale_for_drawdown(
    drawdown: float,
    limit: float,
    start: float | None = None,
) -> float:
    """回撤不到 start 时仓位不变，达到 limit 时风险仓位为 0。start 缺省是 limit 的一半。"""
    try:
        depth = max(0.0, -float(drawdown))
        cap = float(limit)
        floor = cap / 2.0 if start is None else float(start)
    except (TypeError, ValueError):
        return 1.0
    if cap <= 0:
        return 1.0
    if depth <= floor + 1e-12:
        return 1.0
    if depth + 1e-12 >= cap or cap - floor <= 1e-12:
        return 0.0
    return (cap - depth) / (cap - floor)


def apply_drawdown_brake(
    weights: Mapping[str, float],
    low_vol: Mapping[str, float],
    scale: float,
    *,
    stocks_only: bool = False,
) -> Dict[str, float]:
    """按 scale 缩小风险仓，空出来的权重用低波补满。stocks_only 时行业 ETF 保持原权重。"""
    try:
        kept = float(scale)
    except (TypeError, ValueError):
        kept = 1.0
    kept = max(0.0, min(1.0, kept))
    current = _clean(weights)
    if kept >= 1.0 - 1e-12:
        return current
    out: Dict[str, float] = {}
    for code, weight in current.items():
        cut = is_stock(code) if stocks_only else is_risky(code)
        if cut:
            weight *= kept
        if weight > 1e-8:
            out[code] = weight
    residual = 1.0 - sum(out.values())
    _add(out, _fill(_clean(low_vol), residual))
    return _clean(out)


def combine_by_light(
    grade: str,
    current: Mapping[str, float],
    stocks: Mapping[str, float],
    industry: Mapping[str, float],
    low_vol: Mapping[str, float],
) -> Dict[str, float]:
    """返回合计为 1 的 {代码: 权重}。"""
    grade = str(grade or "yellow").lower()
    current_w = _clean(current)
    stock_w = {c: w for c, w in _clean(stocks).items() if is_stock(c)}
    industry_w = _clean(industry)
    low_w = _clean(low_vol)
    if grade == "green":
        out = _fit(stock_w, 1.0)
        residual = 1.0 - sum(out.values())
        etf = {c: w for c, w in industry_w.items() if c in _INDUSTRY}
        taken = _fit(etf, residual)
        _add(out, taken)
        residual = 1.0 - sum(out.values())
        _add(out, _fill(low_w, residual))
        return _clean(out)
    if grade == "red":
        kept = {}
        for code, cur in current_w.items():
            if code in _INDUSTRY and industry_w.get(code, 0.0) > 0:
                kept[code] = min(cur, industry_w[code])
        out = _fit(kept, 1.0)
        residual = 1.0 - sum(out.values())
        _add(out, _fill(low_w, residual))
        return _clean(out)
    kept = {}
    for code, cur in current_w.items():
        if is_stock(code) and stock_w.get(code, 0.0) > 0:
            kept[code] = min(cur, stock_w[code])
    out = _fit(kept, 1.0)
    residual = 1.0 - sum(out.values())
    etf = {c: w for c, w in industry_w.items() if c in _INDUSTRY}
    taken = _fit(etf, residual)
    _add(out, taken)
    residual = 1.0 - sum(out.values())
    _add(out, _fill(low_w, residual))
    return _clean(out)


def _clean(weights: Mapping[str, float]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for code, raw in (weights or {}).items():
        code = normalize_code(str(code))
        try:
            weight = float(raw)
        except (TypeError, ValueError):
            continue
        if code and weight > 1e-8:
            out[code] = out.get(code, 0.0) + weight
    return out


def _fit(weights: Dict[str, float], budget: float) -> Dict[str, float]:
    """按原权重放入，不超过 budget，也不超过这些权重自己的合计。"""
    total = sum(weights.values())
    if budget <= 1e-12 or total <= 1e-12:
        return {}
    take = min(budget, total)
    scale = take / total
    return {code: weight * scale for code, weight in weights.items()}


def _fill(weights: Dict[str, float], budget: float) -> Dict[str, float]:
    """把一份合计约 1 的策略结果缩放到 budget。"""
    total = sum(weights.values())
    if budget <= 1e-12 or total <= 1e-12:
        return {}
    scale = budget / total
    return {code: weight * scale for code, weight in weights.items()}


def _add(dest: Dict[str, float], extra: Dict[str, float]) -> None:
    for code, weight in extra.items():
        dest[code] = dest.get(code, 0.0) + weight
