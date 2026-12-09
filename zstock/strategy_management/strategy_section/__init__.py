"""截面策略：因子打分、选股合成、权重分配。

本包不设顶层导出——各模块（funnel / rank_hold / schema / selection / universe）
按需从自己的子模块路径直接导入。曾有 optimizer.py（PortfolioOptimizer）/
risk.py（RiskManager）两个类，但它们从未被 pipeline.py 或本包任何模块实际
消费——真正的仓位分配、单票/板块上限是 sleeve_combine.py 的纯函数直接读
cfg["portfolio"] 完成的，这两个类是完全独立、未接入主流程的重复实现，已删除。
"""
