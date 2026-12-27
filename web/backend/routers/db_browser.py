"""数据浏览路由（PostgreSQL 只读）：连通性 / 表目录 / 表元信息 / 分页查询。

数据库只读浏览（PostgreSQL 表）：接口形状保持稳定（items/page/page_size/
total_estimate/fields，返回行已把 payload 摊平回旧文档形态），只是把「集合」换成
「表」，filter JSON 支持等值与 $eq/$ne/$gt/$gte/$lt/$lte/$in/$nin（列名须真实存在）。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Query

from zstock.data_management.stores import system_store

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/db", tags=["db"])


@router.get("/status")
async def db_status() -> Dict[str, Any]:
    return await system_store.ping()


@router.get("/tables")
async def list_tables() -> Dict[str, Any]:
    """只列表名；行数/最新日等统计放到选中查询时再算。"""
    names = await system_store.table_names()
    return {"items": [{"name": n} for n in names]}


@router.get("/tables/{name}/meta")
async def table_meta(name: str) -> Dict[str, Any]:
    """单表轻量元信息：行数 + 最近 trade_date（有则返回）。"""
    meta = await system_store.table_meta(name)
    if meta is None:
        raise HTTPException(404, f"表不存在: {name}")
    return meta


@router.get("/query")
async def query_table(
    table: str = Query(..., min_length=1),
    code: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    filter: Optional[str] = Query(None, description="JSON filter"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=200),
) -> Dict[str, Any]:
    filter_obj: Optional[Dict[str, Any]] = None
    if filter:
        try:
            parsed = json.loads(filter)
            if not isinstance(parsed, dict):
                raise ValueError("filter 须为 JSON 对象")
        except Exception as e:
            raise HTTPException(400, f"filter 无效: {e}") from e
        filter_obj = parsed
    try:
        return await system_store.query_table(
            table,
            code=code or None,
            start=start or None,
            end=end or None,
            filter_obj=filter_obj,
            page=page,
            page_size=page_size,
        )
    except KeyError as e:
        raise HTTPException(404, f"表不存在: {table}") from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
