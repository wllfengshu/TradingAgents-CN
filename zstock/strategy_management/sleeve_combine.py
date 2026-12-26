"""按灯把截面、行业 ETF、低波三份结果和当前持仓合成一个目标仓。

宏观两层：
- **灯**（`trend_grade` = 对外 `market_grade`）：红灯清仓风险腿；黄灯禁止股票新开（可持有着的、可买 ETF/低波）；绿灯三腿均可。
- **波动率**（`book_regime.volatility_brake`）：唯一连续缩仓，对股票+行业 ETF 整体缩放，减出的权重补低波。

股票/ETF 个数与单票上限由选股与轮动配置决定（如最多 4 股×10%、最多 4 ETF×20%），不再另设宏观 cap 硬顶。
"""

from __future__ import annotations

import logging
from typing import Dict, Iterable, Mapping, Optional

from zstock.common import asset_kind
from zstock.common.book_codes import INDUSTRY_ETFS
from zstock.common.utils.common_utils import normalize_code

logger = logging.getLogger(__name__)

_INDUSTRY = {normalize_code(c) for c in INDUSTRY_ETFS}
def is_stock(code: str) -> bool:
    """是否为截面个股。

    类型判定统一走 `asset_kind.classify`（zstock/common/asset_kind.py 是唯一
    入口）。2026-12-10 的教训：以前这里靠"不在 INDUSTRY_ETFS ∪ 债金 ∪ 指数
    里"反推，银行退出轮动池时名单没同步，行业 ETF 被当成个股混进换手缓冲/
    移动止盈/强制退出，回测年化双双下滑。
    """
    return asset_kind.is_stock(code)


def is_risky(code: str) -> bool:
    """股票和行业 ETF 属风险仓；低波债基、黄金、指数不算。"""
    return asset_kind.is_risky(code)


def cross_sleeve_blocked(
    industry: Mapping[str, float],
    stop_codes: Iterable[str] = (),
) -> set:
    """低波 sleeve 今天不能买的代码：行业 ETF 已选中的 + 今日触发止损的。

    跨 sleeve 去重是合成层的职责——低波层只按自己的趋势判断选标的，不需要
    知道 ETF 轮动层今天选了什么。行业 ETF 本来就不在低波候选池里，所以这里
    并上全部止损代码是安全的（等价于原先"只并黄金"那一条，只是不再需要
    合成层知道"低波里只有黄金会被止损"这个内层细节）。
    """
    blocked = {normalize_code(str(code)) for code in (industry or {})}
    blocked |= {normalize_code(str(code)) for code in (stop_codes or ())}
    blocked.discard("")
    return blocked


def sleeve_of(code: str) -> str:
    """三 sleeve 归因用的分类：stock / industry_etf / low_vol_or_bond_or_gold。

    只用于回测归因诊断（backtester.py 的 _apply_hard_stops 按 sleeve 拆
    day_return），不参与任何权重分配或交易决策。
    """
    return asset_kind.sleeve_of(code)


_ETF_SW2 = {
    "512480": {"半导体", "元件", "光学光电子", "消费电子", "电子化学品", "其他电子"},
    "512400": {"工业金属", "贵金属", "小金属", "能源金属", "金属新材料"},
    "512010": {"化学制药", "中药", "生物制品", "医药商业", "医疗器械", "医疗服务"},
    "159928": {"食品加工", "白酒", "非白酒", "饮料乳品", "调味发酵品", "休闲食品", "农产品加工"},
    "512880": {"证券"},
    "512660": {"航天装备", "航空装备", "地面兵装", "军工电子"},
    "515220": {"煤炭开采"},
    "561170": {"水力发电", "火力发电", "核力发电", "新能源发电", "电能综合服务"},
    "561360": {"油气开采", "炼化及贸易"},
    # 2026-12-13 新增：银行（512800）重新加入行业ETF轮动池（取代移出的
    # 标普500，见 book_codes.py 的改动说明），补上这条屏蔽——手里股票截面
    # 选中了银行板块的个股时，不再买银行ETF，避免同一个行业被两个 sleeve
    # 重复暴露。四个子行业名称来自生产 M2 板块列表的真实命名（国有大型银行/
    # 股份制银行/城商行/农商行分开统计，不是单一"银行"一档）。
    "512800": {"国有大型银行", "股份制银行", "城商行", "农商行"},
}


def _sw2_name(sector: str) -> str:
    text = str(sector or "")
    return text[3:] if text.startswith("SW2") else text


def etf_sector_map(params: Optional[Mapping] = None) -> Dict[str, set]:
    """行业 ETF → 申万二级名称集合。

    2026-12-15：映射以前只以模块常量 `_ETF_SW2` 的形式存在，数据源调整申万
    二级命名后这里对不上，屏蔽同行业暴露会**静默失效**（不报错，只是不再屏蔽）。
    现在支持用 `book_regime.industry_etf_sectors` 覆盖/补充，并且对"池内有
    ETF 但映射缺失"的情况打 error，让失效可见。
    """
    mapping = {code: set(names) for code, names in _ETF_SW2.items()}
    if isinstance(params, Mapping):
        book = params.get("book_regime")
        if isinstance(book, Mapping):
            extra = book.get("industry_etf_sectors")
            if isinstance(extra, Mapping):
                for code, names in extra.items():
                    try:
                        mapping[normalize_code(str(code))] = {str(n) for n in names}
                    except TypeError:
                        continue
    return mapping


def theme_key(sector: str, mapping: Optional[Mapping[str, set]] = None) -> str:
    """申万二级对应到哪只行业 ETF。对不上的返回空。"""
    name = _sw2_name(sector)
    for etf, names in (mapping or _ETF_SW2).items():
        if name in names:
            return etf
    return ""


_warned_unmapped: set = set()


def fit_industry_beside_stocks(
    industry: Mapping[str, float],
    stocks: Mapping[str, float],
    sector_by_code: Mapping[str, str],
    held_industry: Mapping[str, float],
    room: float,
    *,
    refill: bool = True,
    etf_sw2: Optional[Mapping[str, set]] = None,
    per_code_cap: Optional[float] = None,
) -> Dict[str, float]:
    """不买和手里股票同一类的行业 ETF。

    入选名单没变时沿用已有权重。refill 为真时，剩下的行业 ETF 占满 room。
    refill 为假时，被去掉的那一部分不转给其他行业 ETF，留给低波。

    `per_code_cap` 是单只上限（对应 `book_regime.max_weight`）。2026-12-15：
    这个上限以前落在 pipeline 里对结果"再封一次顶"，和本函数的预算分配是
    两个 owner；现在下沉到这里，预算与单只上限同源。实现直接复用
    `market_book.cap_weights`（超出上限的部分按比例分给未达上限的 ETF，
    没有可分的就留给低波），与原先的后置封顶完全等价，不改变历史结果。
    """
    try:
        budget = float(room)
    except (TypeError, ValueError):
        budget = 0.0
    if budget <= 1e-12:
        return {}
    mapping = etf_sw2 or _ETF_SW2
    themes = {_sw2_name(sector_by_code.get(code, "")) for code in stocks}
    themes.discard("")
    blocked = {
        etf
        for etf, names in mapping.items()
        if themes & names
    }
    raw = {
        code: weight
        for code, weight in _clean(industry).items()
        if code in _INDUSTRY
    }
    unmapped = [c for c in raw if c not in mapping and c not in _warned_unmapped]
    if unmapped:
        _warned_unmapped.update(unmapped)
        logger.error(
            "行业 ETF 缺少申万二级映射，无法屏蔽同行业暴露：%s（可在 "
            "book_regime.industry_etf_sectors 补充）",
            sorted(unmapped),
        )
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
    out = {code: weight * scale for code, weight in chosen.items()}
    if per_code_cap is not None:
        try:
            cap_value = float(per_code_cap)
        except (TypeError, ValueError):
            cap_value = 0.0
        if 0 < cap_value < 1:
            from zstock.strategy_management.market_book import cap_weights

            out = cap_weights(out, cap_value)
    return out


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


RISK_GATE_CLOSED = "closed"
RISK_GATE_STOCK_NO_NEW = "stock_no_new"
RISK_GATE_OPEN = "open"
# 兼容旧名/测试引用
RISK_GATE_REDUCE_ONLY = RISK_GATE_STOCK_NO_NEW


def resolve_risk_gate(trend_grade: str, *args, **kwargs) -> str:
    """趋势灯 → 开仓闸门（与对外 trend_grade / market_grade 一致，不再读风格）。

    - closed（红灯）：清股票与行业 ETF，仅低波。
    - stock_no_new（黄灯）：股票禁止新开，ETF 与低波可买。
    - open（绿灯）：三腿均可买。

    多出的位置/关键字参数仅为旧调用 ``resolve_risk_gate(light, style)`` 兼容。
    """
    _ = args, kwargs
    trend = str(trend_grade or "yellow").lower()
    if trend == "red":
        return RISK_GATE_CLOSED
    if trend == "yellow":
        return RISK_GATE_STOCK_NO_NEW
    if trend == "green":
        return RISK_GATE_OPEN
    return RISK_GATE_STOCK_NO_NEW


def risk_gate_display_grade(gate: str) -> str:
    """闸门 → 红黄绿（与 trend_grade 同义，仅供诊断字段）。"""
    key = str(gate or "").lower()
    if key == RISK_GATE_CLOSED:
        return "red"
    if key in (RISK_GATE_STOCK_NO_NEW, RISK_GATE_REDUCE_ONLY):
        return "yellow"
    return "green"


def combine_grade_for_gate(gate: str) -> str:
    """sleeve 结构用：仅 closed 走红灯全低波，其余与绿灯相同拼腿。"""
    if str(gate or "").lower() == RISK_GATE_CLOSED:
        return "red"
    return "green"


_DEFAULT_LIGHT_SCALE = {"green": 1.0, "yellow": 0.5, "red": 0.0}
_DEFAULT_STYLE_SCALE = {"momentum": 1.0, "neutral": 0.7, "reversal": 0.4}


def _equity_scale_room(
    grade: str,
    regime: str | None,
    table: Mapping[str, Mapping[str, float]] | None,
) -> float:
    """灯×风格风险预算；仅当 table 含 light/style 时生效。cap 可选，未配置则不封顶。"""
    lights = dict(_DEFAULT_LIGHT_SCALE)
    styles = dict(_DEFAULT_STYLE_SCALE)
    cap = None
    if table:
        lights.update(
            {str(k).lower(): float(v) for k, v in (table.get("light") or {}).items()}
        )
        styles.update(
            {str(k).lower(): float(v) for k, v in (table.get("style") or {}).items()}
        )
        if "cap" in table and table.get("cap") is not None:
            cap = float(table["cap"])
    light = str(grade or "yellow").lower()
    style = str(regime or "neutral").lower()
    if light not in lights:
        light = "yellow"
    if style not in styles:
        style = "neutral"
    room = float(lights[light]) * float(styles[style])
    room = max(0.0, min(1.0, room))
    if cap is not None:
        room = min(room, max(0.0, cap))
    return room


def macro_risk_cap(
    gate: str,
    table: Mapping[str, Mapping[str, float]] | None = None,
) -> float:
    """灯闸在「闸门开启」时的股票/ETF 预算上界：红灯 0，黄/绿 1（不在此层缩放）。

    风险腿装多少由 pipeline 的波动率三档（默认 1 / 0.8 / 0.5）在合成后统一乘上去。
    `table`（旧 equity_scale）在 macro_risk_cap 路径下仍忽略；见 equity_budget。
    """
    _ = table
    if str(gate or "").lower() == RISK_GATE_CLOSED:
        return 0.0
    return 1.0


def equity_budget(
    grade: str,
    regime: str | None = None,
    table: Mapping[str, Mapping[str, float]] | None = None,
) -> float:
    """风险腿预算：有 equity_scale（light/style）→ 灯×风格（可选 cap）；否则闸门 0/1。"""
    if table and (table.get("light") or table.get("style")):
        return _equity_scale_room(grade, regime, table)
    return macro_risk_cap(resolve_risk_gate(grade), table)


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
    """"深度"不到 start 时仓位不变，达到 limit 时风险仓位为 0。start 缺省是
    limit 的一半。名字叫 drawdown 是历史遗留（最初只给账户净值回撤用），
    现在唯一的调用方是 pipeline.py::_note_volatility_scale，传入的是沪深300
    波动率分位（取负号复用这同一套线性插值），不是账户自己的盈亏——账户净值
    回撤刹车（book_regime.drawdown_brake）2026-12-12 已按用户要求删除，不再
    有任何调用方把真实的账户回撤传进来。"""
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

    名字叫 apply_drawdown_brake 是历史遗留（最初给账户净值回撤刹车用），现在
    唯一的调用方是波动率刹车（pipeline.py::_note_volatility_scale,看沪深300
    波动率相对自己历史的分位，是领先信号，不需要价格真的跌下来就能触发）。
    账户净值回撤刹车（book_regime.drawdown_brake）2026-12-12 已按用户要求
    删除——不根据账户自己的盈亏历史做判断，只靠每个标的自己管好自己。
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
    *,
    red_hold_industry: bool = False,
    etf_scale: float = 1.0,
    stock_scale: float = 1.0,
) -> Dict[str, float]:
    """返回合计为 1 的 {代码: 权重}。

    不接当前持仓：股票腿的延续性由调用方在这之前单独做（pipeline.py 的
    _apply_turnover_buffer），行业 ETF 腿靠 fit_industry_beside_stocks 自己的
    held_industry 参数。这里以前有一个同名 current 形参，算了却从没在函数体
    里用过——那份延续性从来不是靠它生效的，删掉避免误导后来人以为改它能
    影响换手。

    red_hold_industry=True（2026-12-25 实验，默认关闭）：红灯不再把 industry
    全清成低波，而是保留传入的行业 ETF 权重（由调用方保证只含"已持有且仍被
    ETF 选码选中"的代码），剩余给低波。默认 False 行为不变：红灯 100% 低波。

    etf_scale / stock_scale（2026-12-26 1.38.5 起由黄灯降档使用，默认 1.0 不压缩）：
    行业 ETF / 股票腿实际落到组合的目标权重系数——先按原位放好（股票
    `_fit(stock_w, 1.0)`，ETF `_fit(etf, residual)`），再各自整体乘系数，少拿的
    部分按既有优先序流向下一位（ETF 先用剩余 residual，其余给低波）。黄灯
    （stock_no_new）时 pipeline 读 book_regime.yellow_etf_scale /
    yellow_stock_scale 传入（当前均 0.5，存量与新开同一目标一并缩，不是只限
    新开）；绿灯不传（1.0），红灯分支本来就不放这些腿，不受影响。
    """
    grade = str(grade or "yellow").lower()
    stock_w = {c: w for c, w in _clean(stocks).items() if is_stock(c)}
    industry_w = _clean(industry)
    low_w = _clean(low_vol)
    if grade == "red":
        if red_hold_industry and industry_w:
            out = {c: w for c, w in industry_w.items() if c in _INDUSTRY}
            residual = 1.0 - sum(out.values())
            _add(out, _fill(low_w, residual))
            return _clean(out)
        return _clean(_fill(low_w, 1.0))
    try:
        keep = float(etf_scale)
    except (TypeError, ValueError):
        keep = 1.0
    keep = max(0.0, min(1.0, keep))
    try:
        keep_stock = float(stock_scale)
    except (TypeError, ValueError):
        keep_stock = 1.0
    keep_stock = max(0.0, min(1.0, keep_stock))
    out = _fit(stock_w, 1.0)
    if keep_stock < 1.0 - 1e-12:
        out = {c: w * keep_stock for c, w in out.items()}
    residual = 1.0 - sum(out.values())
    etf = {c: w for c, w in industry_w.items() if c in _INDUSTRY}
    taken = _fit(etf, residual)
    if keep < 1.0 - 1e-12:
        taken = {c: w * keep for c, w in taken.items()}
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
