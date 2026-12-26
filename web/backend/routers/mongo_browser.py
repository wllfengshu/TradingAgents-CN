from __future__ import annotations

import json
import logging
import math
from typing import Any, Dict, List, Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query

from web.backend.deps import get_db
from zstock.common.utils import db_utils as db_module

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/mongo", tags=["mongo"])

# 深分页与计数护栏：避免任意页数/复杂 filter 拖垮 Mongo
_MAX_SKIP = 10_000
_COUNT_TIMEOUT_SEC = 2.0
_QUERY_MAX_TIME_MS = 5_000


def _clean_value(v: Any) -> Any:
    """递归：ObjectId → str，datetime → isoformat，NaN/Inf → None。

    2026-12-11 新增 NaN/Inf 处理：某些字段（比如振幅 amplitude，停牌/零成交量
    的交易日算不出来）落库时就是 NaN。Starlette 默认的 JSONResponse 用
    json.dumps(..., allow_nan=False)（严格模式），遇到 NaN/Inf 直接抛
    ValueError，整个请求 500，连 collection 列表这种无关接口都看不出问题——
    只有真的翻到带 NaN 的那条 doc 才会炸，而这是个通用的「浏览任意集合」
    接口，NaN 可能出现在嵌套 dict/list 里，不能只检查顶层字段。改成 None，
    前端页面上显示为空值，不是编造一个看起来正常的数字。
    """
    if isinstance(v, ObjectId):
        return str(v)
    if hasattr(v, "isoformat"):
        try:
            return v.isoformat()
        except Exception as e:
            logger.debug("isoformat 转换失败，按字符串兜底: %s", e)
            return str(v)
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, dict):
        return {k: _clean_value(val) for k, val in v.items()}
    if isinstance(v, list):
        return [_clean_value(item) for item in v]
    return v


def _serialize(doc: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {k: _clean_value(v) for k, v in doc.items()}
    if "_id" in out and "id" not in out:
        out["id"] = out["_id"]
    return out


@router.get("/status")
async def mongo_status(db=Depends(get_db)):
    import os

    client = db_module.db_manager.mongo_client
    cfg_host = os.environ.get("MONGODB_HOST", "localhost")
    cfg_port = int(os.environ.get("MONGODB_PORT", "27017") or 27017)
    database = os.environ.get("MONGODB_DATABASE", getattr(db, "name", "tradingagents"))

    ok = False
    message = ""
    try:
        if client is None:
            raise RuntimeError("Mongo 未初始化")
        await client.admin.command("ping")
        ok = True
        message = "ping=ok"
    except Exception as e:
        message = str(e)[:240]
    return {
        "ok": ok,
        "host": cfg_host,
        "port": cfg_port,
        "database": database,
        "message": message,
    }


@router.get("/collections")
async def list_collections(db=Depends(get_db)):
    """只列集合名；行数/最新日等统计放到选中查询时再算。"""
    names = sorted(
        n
        for n in await db.list_collection_names()
        if n and not str(n).startswith("system.")
    )
    return {"items": [{"name": n} for n in names]}


@router.get("/collections/{name}/meta")
async def collection_meta(name: str, db=Depends(get_db)):
    """单集合轻量元信息：估计行数 + 最近 trade_date（有则返回）。"""
    import asyncio

    names = await db.list_collection_names()
    if name not in names:
        raise HTTPException(404, f"集合不存在: {name}")

    col = db[name]
    count = 0
    try:
        count = int(await col.estimated_document_count() or 0)
    except Exception:
        count = 0

    latest = None
    if count and count < 2_000_000:
        try:
            doc = await asyncio.wait_for(
                col.find_one(
                    {"trade_date": {"$exists": True, "$ne": None}},
                    sort=[("trade_date", -1)],
                    projection={"trade_date": 1, "_id": 0},
                ),
                timeout=0.8,
            )
            if doc:
                latest = doc.get("trade_date")
        except Exception:
            latest = None

    return {"name": name, "count": count, "latest_trade_date": latest}


def _has_where(obj: Any) -> bool:
    """拒绝 Mongo $where（会在服务端执行任意 JS），包括嵌套条件。"""
    if isinstance(obj, dict):
        return any(str(k) == "$where" or _has_where(v) for k, v in obj.items())
    if isinstance(obj, list):
        return any(_has_where(x) for x in obj)
    return False


@router.get("/query")
async def query_collection(
    collection: str = Query(..., min_length=1),
    code: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    filter: Optional[str] = Query(None, description="JSON filter"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=200),
    db=Depends(get_db),
):
    names = await db.list_collection_names()
    if collection not in names:
        raise HTTPException(404, f"集合不存在: {collection}")

    query: Dict[str, Any] = {}
    if filter:
        try:
            extra = json.loads(filter)
            if not isinstance(extra, dict):
                raise ValueError("filter 须为 JSON 对象")
            if _has_where(extra):
                raise ValueError("filter 不允许 $where 表达式")
            query.update(extra)
        except Exception as e:
            raise HTTPException(400, f"filter 无效: {e}") from e
    if code:
        query["code"] = code.strip()
    if start or end:
        date_q: Dict[str, Any] = {}
        if start:
            date_q["$gte"] = start
        if end:
            date_q["$lte"] = end
        query["trade_date"] = date_q

    skip = (page - 1) * page_size
    if skip > _MAX_SKIP:
        raise HTTPException(400, f"深分页上限 {_MAX_SKIP} 条，请收窄 filter 后重试")

    col = db[collection]
    sort = [("trade_date", -1), ("_id", -1)]
    # 无过滤条件时用估计行数；带 filter 的精确 count 加超时，避免拖慢 Mongo
    try:
        import asyncio

        if query:
            total = await asyncio.wait_for(col.count_documents(query), timeout=_COUNT_TIMEOUT_SEC)
        else:
            total = int(await col.estimated_document_count() or 0)
    except Exception:
        total = 0

    # 真实 Motor Collection 支持 max_time_ms 做服务端超时；测试替身/简化游标
    # 不接受该参数时降级为普通 find，护栏仍有 skip 上限与 count 超时兜底。
    try:
        cursor = col.find(query, max_time_ms=_QUERY_MAX_TIME_MS)
    except TypeError:
        logger.debug("当前游标不支持 max_time_ms，降级为普通 find")
        cursor = col.find(query)
    rows: List[Dict[str, Any]] = []
    async for doc in cursor.sort(sort).skip(skip).limit(page_size):
        rows.append(_serialize(doc))

    fields: List[str] = []
    seen = set()
    for row in rows:
        for k in row.keys():
            if k not in seen:
                seen.add(k)
                fields.append(k)

    return {
        "items": rows,
        "page": page,
        "page_size": page_size,
        "total_estimate": int(total),
        "fields": fields,
    }
