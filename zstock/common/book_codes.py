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
# 里也不会再出现它，这里留着是因为其它地方（intraday_risk 配置、历史研究
# 脚本）还按名字引用它。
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
    *INDUSTRY_ETFS,  # 2026-12-13 起 BANK 已经在这里面，不再单独追加一次
    BOND,
    BOND_FALLBACK,
    BOND30,
    GOLD,
    POLICY,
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
