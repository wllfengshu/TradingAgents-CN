"""行业 ETF 轮动策略（消费 factor_management.factors_etf 的原始值做选择/加权）。"""

from zstock.strategy_management.strategy_etf.rotation import (
    IndustryEtfStrategy,
    industry_targets,
)

__all__ = ["IndustryEtfStrategy", "industry_targets"]
