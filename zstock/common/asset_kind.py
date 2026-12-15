"""资产类型判定：把"这是股票 / 行业 ETF / 防守标的 / 指数"集中到一处。

背景
----
在此之前，类型判定分散在 `sleeve_combine.is_stock/is_risky/sleeve_of` 里，
靠"代码不在 `INDUSTRY_ETFS ∪ T0_CODES ∪ {INDEX_CODE}` 中"反推得到。这带来
两个问题：

1. 名单是模块常量，和 JSON 的 `book_regime.industry_etfs` 两处维护，改一边
   另一边不会跟着变。历史上已经出过事故：2026-12-10 银行不在名单里时，
   `is_stock()` 把它当成个股，混进了换手缓冲 / 移动止盈 / 强制退出这些本该
   只处理截面的逻辑，回测年化双双下滑。
2. 同一件事四处各写一遍（`is_stock` / `is_risky` / `sleeve_of` / 各脚本里的
   自建集合），任何一次池子调整都要同步多处。

本模块给出一个唯一入口 `classify(code, universe=None)`，其余判定都是它的
薄封装。`universe` 传了就按给定的行业 ETF 集合判定（供未来"以当日配置为准"
使用），不传才退回模块常量。

兼容性
------
2026-12-15：指数判定从"只有 INDEX_CODE"扩到 `book_codes.MARKET_INDEXES`
（沪深300 / 深证成指 / 创业板指 / 科创50 / 北证50）。在此之前，后四者会被
旧的名单推导判成个股，一旦进入持仓表就会被换手缓冲/移动止盈当作可交易标的。

`sleeve_of()` 仍把指数归到 `low_vol_or_bond_or_gold` 这一桶——这是既有的
归因口径（指数不占风险仓），不是"指数属于低波"，保持它能让回测归因口径
不变；是否给指数单开一桶，等归因报表需要时再改。
"""

from __future__ import annotations

from typing import Iterable, Optional, Set

from zstock.common.book_codes import INDUSTRY_ETFS, MARKET_INDEXES, T0_CODES
from zstock.common.utils.common_utils import normalize_code

KIND_STOCK = "stock"
KIND_INDUSTRY_ETF = "industry_etf"
KIND_DEFENSIVE = "low_vol_or_bond_or_gold"
KIND_INDEX = "index"

# 模块级默认集合，仅在没有显式 universe 时使用。
_DEFAULT_INDUSTRY: Set[str] = {normalize_code(c) for c in INDUSTRY_ETFS}
_DEFAULT_DEFENSIVE: Set[str] = {normalize_code(c) for c in T0_CODES}
_DEFAULT_INDEXES: Set[str] = {normalize_code(c) for c in MARKET_INDEXES}


def _industry_set(universe: Optional[Iterable[str]]) -> Set[str]:
    if universe is None:
        return _DEFAULT_INDUSTRY
    return {normalize_code(str(c)) for c in universe}


def classify(code: str, universe: Optional[Iterable[str]] = None) -> str:
    """返回 KIND_* 之一。判定顺序：行业 ETF → 防守（债/金）→ 指数 → 股票。"""
    code = normalize_code(str(code))
    if code in _industry_set(universe):
        return KIND_INDUSTRY_ETF
    if code in _DEFAULT_DEFENSIVE:
        return KIND_DEFENSIVE
    if code in _DEFAULT_INDEXES:
        return KIND_INDEX
    return KIND_STOCK


def is_stock(code: str, universe: Optional[Iterable[str]] = None) -> bool:
    return classify(code, universe) == KIND_STOCK


def is_risky(code: str, universe: Optional[Iterable[str]] = None) -> bool:
    """股票和行业 ETF 属风险仓；低波债基、黄金、指数不算。"""
    return classify(code, universe) in (KIND_STOCK, KIND_INDUSTRY_ETF)


def sleeve_of(code: str, universe: Optional[Iterable[str]] = None) -> str:
    """三 sleeve 归因分类，与旧实现保持一致（含 index→低波 的历史归类）。"""
    kind = classify(code, universe)
    if kind == KIND_INDEX:
        return KIND_DEFENSIVE
    return kind
