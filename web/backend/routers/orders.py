from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from zstock.common.utils.common_utils import normalize_code

from web.backend.deps import get_db
from web.backend.job_store import Job, job_store
from web.backend.stock_names import resolve_stock_names

router = APIRouter(prefix="/api/orders", tags=["orders"])

logger = logging.getLogger(__name__)

COL_ORDERS = "zstock_orders"


def _order_stock_code(doc: Dict[str, Any]) -> str:
    raw = (
        doc.get("stock_code")
        or doc.get("code")
        or doc.get("broker_code")
        or doc.get("symbol")
        or doc.get("security_code")
        or ""
    )
    c = normalize_code(str(raw))
    if not c:
        return ""
    c = c.split(".")[0]
    if c.isdigit() and len(c) <= 6:
        return c.zfill(6)
    return c


def order_date_clause(day: str) -> Dict[str, Any]:
    """按本地自然日筛订单。

    文档里日期不统一：有的是 trade_date，有的只写在 order_id 前缀，
    created_at 则是 UTC。三种都对上这一天。
    """
    text = (day or "").strip()[:10]
    try:
        start = datetime.strptime(text, "%Y-%m-%d")
    except ValueError as e:
        raise HTTPException(400, "日期需要 YYYY-MM-DD") from e
    tz = datetime.now().astimezone().tzinfo or timezone.utc
    start = start.replace(tzinfo=tz)
    end = start + timedelta(days=1)
    compact = text.replace("-", "")
    return {
        "$or": [
            {"trade_date": text},
            {"order_id": {"$regex": f"^{compact}"}},
            {
                "created_at": {
                    "$gte": start.astimezone(timezone.utc).isoformat(),
                    "$lt": end.astimezone(timezone.utc).isoformat(),
                }
            },
        ]
    }


def _and_query(query: Dict[str, Any], clause: Dict[str, Any]) -> Dict[str, Any]:
    if not query:
        return clause
    return {"$and": [query, clause]}


@router.get("")
async def list_orders(
    code: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    env: Optional[str] = Query(None, description="模拟/实盘等环境字段"),
    trade_date: Optional[str] = Query(None, description="交易日 YYYY-MM-DD"),
    limit: int = Query(100, ge=1, le=500),
    db=Depends(get_db),
):
    query: Dict[str, Any] = {}
    if code:
        code6 = str(code).zfill(6)
        query["$or"] = [
            {"stock_code": code6},
            {"code": code6},
            {"broker_code": {"$regex": f"^{code6}"}},
        ]
    if status:
        query["status"] = status
    if env:
        env_clause = [
            {"env": env},
            {"account_type": env},
            {"mode": env},
        ]
        if "$or" in query:
            query = {"$and": [{"$or": query["$or"]}, {"$or": env_clause}]}
        else:
            query["$or"] = env_clause
    if trade_date and trade_date.strip():
        query = _and_query(query, order_date_clause(trade_date))
    cursor = db[COL_ORDERS].find(query).sort([("_id", -1)]).limit(limit)
    items: List[Dict[str, Any]] = []
    async for doc in cursor:
        doc["id"] = str(doc.pop("_id"))
        items.append(doc)
    name_map = await resolve_stock_names(db, [_order_stock_code(d) for d in items])
    for doc in items:
        key = _order_stock_code(doc)
        if key:
            doc["stock_name"] = name_map.get(key, key)
    return {"items": items, "count": len(items)}


class ExecuteOrdersRequest(BaseModel):
    trade_date: Optional[str] = None  # 缺省用今天
    prefer_precomputed: bool = True


@router.post("/execute")
async def execute_orders(body: ExecuteOrdersRequest):
    """读 shadow/{trade_date}.json 目标仓 → 真实下单（通过 QMT 桥，与 09:15 早盘一致）。
    这里补上手动触发入口：异步起一个 job，调用方轮询 GET /api/jobs/{job_id} 看结果。
    """
    trade_date = body.trade_date or date.today().isoformat()

    async def _run(job: Job) -> Dict[str, Any]:
        job_store.log(job.id, f"execute_orders trade_date={trade_date}")
        from web.backend.signal_service import StrategySignalService

        svc = StrategySignalService.instance()
        result = await svc.execute_orders(
            trade_date,
            prefer_precomputed=body.prefer_precomputed,
        )
        execution = result.get("execution") or {}
        job_store.log(job.id, f"status={execution.get('status')}")
        return result

    job = await job_store.run(
        "order_execute",
        _run,
        message=f"下单执行 trade_date={trade_date}",
        isolated=False,
    )
    return {"job_id": job.id, "status": job.status, "trade_date": trade_date}
