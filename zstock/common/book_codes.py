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
    "561360",  # 石油
    "513500",  # 标普500（QDII）
)
# 2026-12-10 池子扩容：银行（512800）退出轮动池——它已经是低波策略 30% 档位的
# 候选标的（strategy_low/allocation.py 的 BANK），同一只标的留在两个 sleeve 里
# 没有意义。新增标的最初用 2024-01~2026-12 的真实收益算过相关系数，但这段
# 窗口和拿来评估改动效果的 2025/2026 回测区间几乎完全重叠——用同一段历史
# 既选成分又验证效果，天然会偏乐观（过拟合）。改用不重叠的样本外窗口
# 2023-11~2024-12 重新校准：煤炭(0.59)/绿色电力(0.58)/石油(0.76) 在这个干净
# 窗口下其实都已经超过 0.5 的门槛（没有像最初以为的那样"干净"，但先保留，
# 机器人(0.83，比三者都更超标，且重仓股和军工/半导体同属"硬科技"因子，
# 宽松规则也救不回来）2026-12-10 换成标普500（QDII，跟踪美股，样本外相关
# 系数 0.01~0.07，是目前查过的候选里最干净的一个）。标普500和同为美股
# 大盘的纳指 ETF（513100）相关性 0.85，二选一即可，不需要都加。
# QDII 已知风险（本仓库现有数据查不到，需要你自己注意）：场内交易价和境外
# 市场净值之间有溢价/折价，境外休市时这边仍可能正常交易产生日历缺口。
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
