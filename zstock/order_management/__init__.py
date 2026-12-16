"""
zstock 订单管理模块（执行层）

目标持仓 → 订单 → 按时段提交 QMT → 对账。

模块：
- orders: 订单生成与对账
- broker: QMT 桥客户端与下单
- timing: 集合竞价 / TWAP / 尾盘
- pipeline: 单次下单执行编排

日内风控逻辑全部在 web 层，不在 zstock。
"""

from .orders import OrderGenerator, TradeSettlement
from .broker import XtQuantExecutor, QMTClientFactory, QMTConnectionError
from .timing import ExecutionStrategy
from .pipeline import OrderManagementPipeline

__all__ = [
    "OrderGenerator",
    "TradeSettlement",
    "XtQuantExecutor",
    "QMTClientFactory",
    "QMTConnectionError",
    "ExecutionStrategy",
    "OrderManagementPipeline",
]
