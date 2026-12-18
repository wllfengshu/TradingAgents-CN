from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from web.backend.deps import get_db
from zstock.data_management import strategy_store as store

router = APIRouter(prefix="/api/backtests", tags=["backtests"])


@router.get("")
async def list_backtests(
    strategy_id: Optional[str] = Query(None),
    db=Depends(get_db),
):
    return {"items": await store.list_backtests(db, strategy_id=strategy_id)}


@router.get("/{backtest_id}")
async def get_backtest(backtest_id: str, db=Depends(get_db)):
    doc = await store.get_backtest(db, backtest_id)
    if not doc:
        raise HTTPException(404, "回测不存在")
    return doc
