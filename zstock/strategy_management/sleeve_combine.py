"""按灯把截面、行业 ETF、低波三份结果和当前持仓合成一个目标仓。

外层只有一个数：风险仓系数 = 灯系数 × 波动系数。
- **灯**：绿灯 1；黄灯 `book_regime.yellow_risk_scale`，且股票不新开；红灯 0。
- **波动**（`book_regime.volatility_brake`）：低波 / 常态 / 高波三档。

股票和行业 ETF 先按满仓放好，再一起乘这个系数，剩下的全部给低波。
每只行业 ETF 最多 `book_regime.max_weight`，波动越大越少；同行业股票 + ETF 合计也不超过它。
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

    只用于回测按 sleeve 拆收益和成本，不参与权重分配或交易决策。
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
    # 标普500，见 book_codes.py 的改动说明），补上这条映射——手里有银行
    # 板块的个股时，银行 ETF 相应减仓，避免同一个行业被两个 sleeve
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
    二级命名后这里对不上，同行业合计上限会**静默失效**（不报错，只是不再限制）。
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



_warned_unmapped: set = set()


def fit_industry_beside_stocks(
    industry: Mapping[str, float],
    stocks: Mapping[str, float],
    sector_by_code: Mapping[str, str],
    cap: float,
    *,
    etf_sw2: Optional[Mapping[str, set]] = None,
) -> Dict[str, float]:
    """行业 ETF 的满仓权重（还没乘 灯 × 波动）。

    每只 = cap × 入选里最低的波动 / 自己的波动，再减去同行业股票已占的权重，
    所以同一行业的股票 + ETF 合计不超过 cap。没用满的部分留给低波。
    `industry` 是 ETF 子策略给的波动倒数权重，只用它们之间的比例。
    """
    mapping = etf_sw2 or _ETF_SW2
    chosen = {c: w for c, w in _clean(industry).items() if c in _INDUSTRY}
    if not chosen:
        return {}
    unmapped = [c for c in chosen if c not in mapping and c not in _warned_unmapped]
    if unmapped:
        _warned_unmapped.update(unmapped)
        logger.error(
            "行业 ETF 缺少申万二级映射，无法限制同行业合计仓位：%s（可在 "
            "book_regime.industry_etf_sectors 补充）",
            sorted(unmapped),
        )
    lowest_vol = max(chosen.values())
    out: Dict[str, float] = {}
    for etf, inverse_vol in chosen.items():
        same_sector = sum(
            weight
            for code, weight in stocks.items()
            if _sw2_name(sector_by_code.get(code, "")) in mapping.get(etf, ())
        )
        out[etf] = min(cap * inverse_vol / lowest_vol, max(0.0, cap - same_sector))
    return _clean(out)


RISK_GATE_CLOSED = "closed"
RISK_GATE_STOCK_NO_NEW = "stock_no_new"
RISK_GATE_OPEN = "open"


def resolve_risk_gate(trend_grade: str) -> str:
    """趋势灯 → 开仓闸门（与对外 trend_grade / market_grade 一致，不再读风格）。

    - closed（红灯）：清股票与行业 ETF，仅低波。
    - stock_no_new（黄灯）：股票禁止新开，ETF 与低波可买。
    - open（绿灯）：三腿均可买。
    """
    trend = str(trend_grade or "yellow").lower()
    if trend == "red":
        return RISK_GATE_CLOSED
    if trend == "yellow":
        return RISK_GATE_STOCK_NO_NEW
    if trend == "green":
        return RISK_GATE_OPEN
    return RISK_GATE_STOCK_NO_NEW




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





def combine_by_light(
    grade: str,
    stocks: Mapping[str, float],
    industry: Mapping[str, float],
    low_vol: Mapping[str, float],
    *,
    risk_scale: float = 1.0,
) -> Dict[str, float]:
    """返回合计为 1 的 {代码: 权重}。

    先放股票，行业 ETF 放进剩余空间，两者一起乘 risk_scale，其余给低波。
    红灯只有低波。
    """
    low_w = _clean(low_vol)
    if str(grade or "yellow").lower() == "red":
        return _clean(_fill(low_w, 1.0))
    out = _fit({c: w for c, w in _clean(stocks).items() if is_stock(c)}, 1.0)
    etf = {c: w for c, w in _clean(industry).items() if c in _INDUSTRY}
    _add(out, _fit(etf, 1.0 - sum(out.values())))
    scale = max(0.0, min(1.0, float(risk_scale)))
    out = {c: w * scale for c, w in out.items()}
    _add(out, _fill(low_w, 1.0 - sum(out.values())))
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
