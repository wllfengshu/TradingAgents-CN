"""日结对账查询接口：18:00 复盘落库的组合级结论，支持历史按交易日查看。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from web.backend import daily_reconciliation as recon

router = APIRouter(prefix="/api/reconciliation", tags=["reconciliation"])


@router.get("")
async def list_reconciliations(
    limit: int = Query(30, ge=1, le=recon.MAX_HISTORY),
):
    items = await recon.list_reconciliations(None, limit)
    return {"items": items, "count": len(items)}


@router.get("/{trade_date}")
async def reconciliation_detail(trade_date: str):
    doc = await recon.get_reconciliation(None, trade_date)
    if not doc:
        raise HTTPException(404, "该交易日暂无对账记录（18:00 盘后复盘生成）")
    return doc
