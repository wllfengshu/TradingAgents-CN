"""按灯把截面、行业 ETF、低波三份结果和当前持仓合成一个目标仓。

绿灯和黄灯先放股票，再放行业 ETF，最后用低波补满。股票合计由灯和风格放缩。
红灯卖掉股票和行业 ETF，全部换成低波。
"""

from __future__ import annotations

from typing import Dict, Mapping

from zstock.common.book_codes import BANK, INDEX_CODE, INDUSTRY_ETFS, T0_CODES
from zstock.common.utils.common_utils import normalize_code

_INDUSTRY = {normalize_code(c) for c in INDUSTRY_ETFS}
# BANK 显式列在这里：它 2026-12-10 退出了行业 ETF 轮动池（只留在低波 30% 档位），
# 不能再靠"是否在 INDUSTRY_ETFS 里"顺带把它排除出"股票"分类——否则持有银行
# ETF 时会被 is_stock() 误判成个股，混进换手缓冲/移动止盈/强制退出这些本该
# 只处理截面个股的逻辑里（2026-12-10 复盘 2025/2026 回测年化双双下滑才发现）。
_NOT_STOCK = _INDUSTRY | set(T0_CODES) | {normalize_code(BANK), INDEX_CODE}


def is_stock(code: str) -> bool:
    return normalize_code(code) not in _NOT_STOCK


def is_risky(code: str) -> bool:
    """股票和行业 ETF。低波债基、黄金不在这里。"""
    code = normalize_code(code)
    return is_stock(code) or code in _INDUSTRY


def sleeve_of(code: str) -> str:
    """三 sleeve 归因用的分类：stock / industry_etf / low_vol_or_bond_or_gold。

    只用于回测归因诊断（backtester.py 的 _apply_hard_stops 按 sleeve 拆
    day_return），不参与任何权重分配或交易决策。
    """
    code = normalize_code(code)
    if code in _INDUSTRY:
        return "industry_etf"
    if is_stock(code):
        return "stock"
    return "low_vol_or_bond_or_gold"


_ETF_SW2 = {
    "512480": {"半导体", "元件", "光学光电子", "消费电子", "电子化学品", "其他电子"},
    "512400": {"工业金属", "贵金属", "小金属", "能源金属", "金属新材料"},
    "512010": {"化学制药", "中药", "生物制品", "医药商业", "医疗器械", "医疗服务"},
    "159928": {"食品加工", "白酒", "非白酒", "饮料乳品", "调味发酵品", "休闲食品", "农产品加工"},
    "512880": {"证券"},
    "512660": {"航天装备", "航空装备", "地面兵装", "军工电子"},
    # 2026-12-10 池子扩容新增（银行已退出轮动池，不再需要这条屏蔽）：
    "515220": {"煤炭开采"},
    "561170": {"水力发电", "火力发电", "核力发电", "新能源发电", "电能综合服务"},
    "561360": {"油气开采", "炼化及贸易"},
    # 513500（标普500，QDII）没有条目：它跟踪美股大盘指数，不对应任何单一
    # 申万二级行业，这里"持有同行业股票就不买"的屏蔽逻辑对它不适用。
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


_LIGHT_SCALE = {"green": 1.0, "yellow": 0.5, "red": 0.0}
_STYLE_SCALE = {"momentum": 1.0, "neutral": 0.7, "reversal": 0.4}


def equity_budget(
    grade: str,
    regime: str,
    table: Mapping[str, Mapping[str, float]] | None = None,
) -> float:
    """灯和风格一起决定股票最多占多少。红灯为 0。不超过截面自己算出的权重。

    table 可选 "cap" 键：灯×风格算出的预算再叠加一个总硬顶（不改 light/style 两张表本身，
    只在它们算出的结果上再封顶，比如 cap=0.4 时 green+momentum 从 100% 压到 40%，
    原本就低于硬顶的组合不受影响）。
    """
    lights = dict(_LIGHT_SCALE)
    styles = dict(_STYLE_SCALE)
    cap = None
    if table:
        lights.update({str(k).lower(): float(v) for k, v in (table.get("light") or {}).items()})
        styles.update({str(k).lower(): float(v) for k, v in (table.get("style") or {}).items()})
        if table.get("cap") is not None:
            cap = float(table["cap"])
    light = str(grade or "yellow").lower()
    style = str(regime or "neutral").lower()
    if light not in lights:
        light = "yellow"
    if style not in styles:
        style = "neutral"
    room = float(lights[light]) * float(styles[style])
    if room < 0:
        room = 0.0
    elif room > 1:
        room = 1.0
    if cap is not None:
        room = min(room, max(0.0, cap))
    return room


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
    """按 scale 缩小风险仓，空出来的权重用低波补满。stocks_only 时行业 ETF 保持原权重。

    和回撤刹车（risk_scale_for_drawdown）共用这同一个合成函数——两者都是"算出
    一个 0~1 的保留比例，剩下的权重转给低波"，差别只在 scale 从哪算出来：
    回撤刹车看净值回撤（滞后信号），波动率刹车（见 pipeline.py::
    _note_volatility_scale）看沪深300波动率相对自己历史的分位（领先信号，
    不需要价格真的跌下来就能触发）。
    """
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


def lock_same_day_buys(
    target: Mapping[str, float],
    floors: Mapping[str, float],
) -> Dict[str, float]:
    """当天买入的股票权重不能低于 floors。合计超过 1 时，只缩小不受这个下限保护的部分。"""
    out = _clean(target)
    locked = _clean(floors)
    if not locked:
        return out
    for code, floor in locked.items():
        out[code] = max(out.get(code, 0.0), floor)
    total = sum(out.values())
    if total <= 1.0 + 1e-8:
        return _clean(out)
    flexible = {code: max(0.0, weight - locked.get(code, 0.0)) for code, weight in out.items()}
    flex_sum = sum(flexible.values())
    excess = total - 1.0
    if flex_sum <= 1e-8:
        scale = 1.0 / total
        return _clean({code: weight * scale for code, weight in out.items()})
    ratio = max(0.0, (flex_sum - excess) / flex_sum)
    result: Dict[str, float] = {}
    for code, weight in out.items():
        floor = locked.get(code, 0.0)
        extra = max(0.0, weight - floor)
        result[code] = floor + extra * ratio
    return _clean(result)


def combine_by_light(
    grade: str,
    stocks: Mapping[str, float],
    industry: Mapping[str, float],
    low_vol: Mapping[str, float],
) -> Dict[str, float]:
    """返回合计为 1 的 {代码: 权重}。

    不接当前持仓：股票腿的延续性由调用方在这之前单独做（pipeline.py 的
    _apply_turnover_buffer），行业 ETF 腿靠 fit_industry_beside_stocks 自己的
    held_industry 参数。这里以前有一个同名 current 形参，算了却从没在函数体
    里用过——那份延续性从来不是靠它生效的，删掉避免误导后来人以为改它能
    影响换手。
    """
    grade = str(grade or "yellow").lower()
    stock_w = {c: w for c, w in _clean(stocks).items() if is_stock(c)}
    industry_w = _clean(industry)
    low_w = _clean(low_vol)
    if grade == "red":
        return _clean(_fill(low_w, 1.0))
    out = _fit(stock_w, 1.0)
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
