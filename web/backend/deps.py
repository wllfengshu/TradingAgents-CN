"""FastAPI 依赖：Mongo 初始化。"""
from __future__ import annotations

from fastapi import HTTPException

from zstock.common.utils import db_utils as db_module


async def get_db():
    """主循环 API 依赖：始终用进程级客户端，不受隔离任务 ContextVar 影响。"""
    if db_module.db_manager.mongo_db is None:
        try:
            await db_module.db_manager.init_mongodb()
        except Exception as e:
            raise HTTPException(status_code=503, detail=f"MongoDB 不可用: {e}") from e
    db = db_module.db_manager.mongo_db
    if db is None:
        raise HTTPException(status_code=503, detail="MongoDB 未初始化")
    return db
