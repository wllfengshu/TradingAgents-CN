"""低波防御策略（消费 factor_management.factors_low 的原始值做选择/配权）。"""

from zstock.strategy_management.strategy_low.allocation import (
    LowVolatilityStrategy,
    low_volatility_targets,
)

__all__ = ["LowVolatilityStrategy", "low_volatility_targets"]
