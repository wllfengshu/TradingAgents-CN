"""账户层 / 行情同步共用的指数与债基 ETF 代码（与策略 market_book 契约一致）。"""

from __future__ import annotations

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
    "562500",  # 机器人
    "561360",  # 石油
)
# 2026-12-10 池子扩容：银行（512800）退出轮动池——它已经是低波策略 30% 档位的
# 候选标的（strategy_low/allocation.py 的 BANK），同一只标的留在两个 sleeve 里
# 没有意义。新增的 4 只是对 2024-01~2026-12 真实收益算相关系数后筛出来的：
# 与原池子（消费/医药/证券/军工/有色/半导体）两两相关系数都 < 0.5（机器人例外，
# 和军工 0.74、半导体 0.71 都偏高，但重仓股申万二级不重叠，按宽松规则留下）。
BOND = "511260"  # 十年国债 ETF
BOND_FALLBACK = "511010"  # 五年国债 ETF
BOND30 = "511090"  # 三十年国债 ETF
GOLD = "518880"  # 黄金 ETF
POLICY = "511520"  # 政金债 ETF
# 银行 ETF：2026-12-10 退出行业 ETF 轮动池，只留在低波 30% 档位，但仍是合法的
# book 持仓——单独列一个常量，不再依赖"是否在 INDUSTRY_ETFS 里"来判断它是不是
# 股票（sleeve_combine.is_stock 和 BOOK_OHLCV_CODES 都要用到）。
BANK = "512800"
INDEX_CODE = "399300"
PARK_BONDS = frozenset({BOND, BOND_FALLBACK})
# 场内债基/黄金：回测按免佣金、免印花税（实盘常见零佣或极低摩擦）
FEE_FREE_CODES: frozenset[str] = frozenset(
    {BOND, BOND_FALLBACK, BOND30, GOLD, POLICY}
)
# 国债、政金债、黄金 ETF 当日可回转。股票和股票 ETF（含银行）是 T+1。
T0_CODES: frozenset[str] = FEE_FREE_CODES
BOOK_OHLCV_CODES: tuple[str, ...] = (
    INDEX_CODE,
    *INDUSTRY_ETFS,
    BOND,
    BOND_FALLBACK,
    BOND30,
    GOLD,
    POLICY,
    BANK,
)

def is_t0(code: str) -> bool:
    """国债 / 政金债 / 黄金可以当天买卖。"""
    return normalize_code(str(code)) in T0_CODES


__all__ = [
    "INDUSTRY_ETFS",
    "BOND",
    "BOND_FALLBACK",
    "BOND30",
    "GOLD",
    "POLICY",
    "BANK",
    "INDEX_CODE",
    "PARK_BONDS",
    "FEE_FREE_CODES",
    "T0_CODES",
    "is_t0",
    "BOOK_OHLCV_CODES",
]
