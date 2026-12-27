"""
zstock 数据管理模块

分层：db/（基础设施）→ stores/（仓储）→ query_service / shadow_store / strategy_store（门面与兼容薄层）
→ script/（同步、夜跑、审计脚本）；生命周期入口在 common.utils.db_utils。
详见 doc/README.md。
"""

from .query_service import DataQueryService
from . import strategy_store

__all__ = [
    "DataQueryService",
    "strategy_store",
]
