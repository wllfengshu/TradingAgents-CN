from zstock.strategy_management import (
    StrategyPipeline,
    TurnoverController,
)


def test_public_exports():
    """PortfolioOptimizer/RiskManager 不再从顶层包导出：它们从未被 pipeline.py
    或 strategy_section 下任何模块实际消费（仓位分配/风控上限由
    sleeve_combine.py 的纯函数直接读 cfg["portfolio"] 完成），继续把它们标注为
    顶层公开 API 会误导读者以为改它们能影响最终持仓。类定义仍在
    strategy_section.optimizer / strategy_section.risk，未删除，只是不再是
    顶层包的"核心导出"。
    """
    assert StrategyPipeline is not None
    assert TurnoverController is not None
