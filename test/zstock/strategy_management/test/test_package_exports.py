from zstock.strategy_management import (
    StrategyPipeline,
    TurnoverController,
)


def test_public_exports():
    """PortfolioOptimizer/RiskManager 已删除：它们从未被 pipeline.py 或
    strategy_section 下任何模块实际消费（仓位分配/风控上限由
    sleeve_combine.py 的纯函数直接读 cfg["portfolio"] 完成），是完全独立、
    未接入主流程的重复实现。顶层包公开 API 只剩 StrategyPipeline /
    TurnoverController。
    """
    assert StrategyPipeline is not None
    assert TurnoverController is not None
