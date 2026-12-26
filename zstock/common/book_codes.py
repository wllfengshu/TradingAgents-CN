"""账户层 / 行情同步共用的指数与债基 ETF 代码（与策略 market_book 契约一致）。"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from zstock.common.utils.common_utils import normalize_code

INDUSTRY_ETFS: tuple[str, ...] = (
    "159928",  # 消费
    "512010",  # 医药
    "512880",  # 证券
    "512660",  # 军工
    "512400",  # 有色
    "512480",  # 半导体
    "515220",  # 煤炭
    "561170",  # 绿色电力
    "561360",  # 石油
    "512800",  # 银行
)
# 2026-12-10 池子扩容：银行（512800）当时退出轮动池——它是低波策略 30% 档位
# 的候选标的（strategy_low/allocation.py 的 BANK），同一只标的留在两个 sleeve
# 里没有意义。新增标的最初用 2024-01~2026-12 的真实收益算过相关系数，但这段
# 窗口和拿来评估改动效果的 2025/2026 回测区间几乎完全重叠——用同一段历史
# 既选成分又验证效果，天然会偏乐观（过拟合）。改用不重叠的样本外窗口
# 2023-11~2024-12 重新校准：煤炭(0.59)/绿色电力(0.58)/石油(0.76) 在这个干净
# 窗口下其实都已经超过 0.5 的门槛（没有像最初以为的那样"干净"，但先保留，
# 机器人(0.83，比三者都更超标，且重仓股和军工/半导体同属"硬科技"因子，
# 宽松规则也救不回来）2026-12-10 换成标普500（QDII，样本外相关系数
# 0.01~0.07，是当时查过的候选里最干净的一个，用于增加池子的分散性）。
#
# 2026-12-13（用户确认）：标普500移出轮动池，银行（512800）重新加入——银行
# 现在走的是和另外9只标的一样的"动量>0且跑赢指数"主动判断，不再是低波那边
# 被动的双均线防御选项（strategy_low/allocation.py 对应删掉了银行的兜底，
# 见那边的改动说明）。这个交换是用户主动权衡过的：标普500当时专门选它是
# 因为和池内其它标的相关性最低（0.01~0.07），银行是A股内部标的，和池子里
# 其它成分受同样的流动性/利率等宏观因素驱动，相关性大概率明显高于标普500，
# 这次交换让分散性变差，是用户已知并接受的取舍，不是技术上的改进。
BOND = "511260"  # 十年国债 ETF
BOND_FALLBACK = "511010"  # 五年国债 ETF
BOND30 = "511090"  # 三十年国债 ETF
GOLD = "518880"  # 黄金 ETF
POLICY = "511520"  # 政金债 ETF
# 2026-12-13：银行（512800）重新加入行业 ETF 轮动池（见上面 INDUSTRY_ETFS
# 的改动说明），不再是"退出轮动池、只留在低波"的特殊标的，但仍单独保留这个
# 常量——strategy_low/allocation.py 的双均线判断已经不再读它，低波 sleeve
# 里也不会再出现它，这里留着是因为历史研究脚本还按名字引用它。
BANK = "512800"
INDEX_CODE = "399300"
# 指数全集（不能当个股交易）。2026-12-15：此前只有 INDEX_CODE 被当作指数，
# 深证成指/创业板指/科创50/北证50 在旧的名单推导里会被判成"个股"，一旦它们
# 进入持仓表就会被换手缓冲、移动止盈当成可交易标的处理。这里补全，
# 作为 asset_kind.classify 的唯一指数来源。
MARKET_INDEXES: tuple[str, ...] = (
    INDEX_CODE,   # 沪深300
    "399001",     # 深证成指
    "399006",     # 创业板指
    "000688",     # 科创50
    "899050",     # 北证50
)
PARK_BONDS = frozenset({BOND, BOND_FALLBACK})
# 场内债基/黄金：免佣是账务事实（固定常量，成本模型内部直接引用）。2026-12-26
# （1.38.7）起 strategy_params.json 不再暴露 fee_free_codes 配置键，策略层不可
# 修改、也不作为策略参数；同时用于 T+0 回转判定（T0_CODES）。
FEE_FREE_CODES: frozenset[str] = frozenset(
    {BOND, BOND_FALLBACK, BOND30, GOLD, POLICY}
)
# 国债、政金债、黄金 ETF 当日可回转。股票和股票 ETF（含银行）是 T+1。
T0_CODES: frozenset[str] = FEE_FREE_CODES
BOOK_OHLCV_CODES: tuple[str, ...] = (
    INDEX_CODE,
    *INDUSTRY_ETFS,  # 2026-12-13 起 BANK 已经在这里面，不再单独追加一次
    BOND,
    BOND_FALLBACK,
    BOND30,
    GOLD,
    POLICY,
)

_logger = logging.getLogger(__name__)
_divergence_warned = False


def industry_etfs(params: Optional[Dict[str, Any]] = None) -> tuple[str, ...]:
    """行业 ETF 轮动池：配置优先，缺失时回退模块常量。

    2026-12-15：此前池子在 `INDUSTRY_ETFS` 和 JSON
    `book_regime.industry_etfs` 里各存一份，改一边另一边不跟着变，而且不会
    报错——改 JSON 之后行情拉取、止损判定、同行业屏蔽仍按旧名单走。现在行为
    路径统一以配置为准，常量只作"配置缺失"时的默认值。两边不一致时打一次
    warning，提示常量已过期。
    """
    global _divergence_warned
    if isinstance(params, dict):
        book = params.get("book_regime")
        if isinstance(book, dict):
            codes = book.get("industry_etfs")
            if codes:
                resolved = tuple(str(c) for c in codes)
                if not _divergence_warned:
                    cfg = {normalize_code(c) for c in resolved}
                    const = {normalize_code(c) for c in INDUSTRY_ETFS}
                    if cfg != const:
                        _logger.error(
                            "行业 ETF 池配置与模块常量不一致（配置优先）："
                            "仅配置有 %s，仅常量有 %s；如属长期变更请同步 "
                            "book_codes.INDUSTRY_ETFS",
                            sorted(cfg - const) or "-",
                            sorted(const - cfg) or "-",
                        )
                        _divergence_warned = True
                return resolved
    return INDUSTRY_ETFS


def book_ohlcv_codes(params: Optional[Dict[str, Any]] = None) -> tuple[str, ...]:
    """Book 行情清单：行业 ETF 跟随配置，指数/债/金固定。"""
    pool = industry_etfs(params)
    return (INDEX_CODE, *pool, BOND, BOND_FALLBACK, BOND30, GOLD, POLICY)


def is_t0(code: str) -> bool:
    """国债 / 政金债 / 黄金可以当天买卖。"""
    return normalize_code(str(code)) in T0_CODES


__all__ = [
    "INDUSTRY_ETFS",
    "industry_etfs",
    "book_ohlcv_codes",
    "BOND",
    "BOND_FALLBACK",
    "BOND30",
    "GOLD",
    "POLICY",
    "BANK",
    "INDEX_CODE",
    "MARKET_INDEXES",
    "PARK_BONDS",
    "FEE_FREE_CODES",
    "T0_CODES",
    "is_t0",
    "BOOK_OHLCV_CODES",
]
