from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from zstock.data_management import strategy_store as store

router = APIRouter(prefix="/api/backtests", tags=["backtests"])


@router.get("")
async def list_backtests(strategy_id: Optional[str] = Query(None)):
    return {"items": await store.list_backtests(strategy_id=strategy_id)}


@router.get("/{backtest_id}")
async def get_backtest(backtest_id: str):
    doc = await store.get_backtest(backtest_id=backtest_id)
    if not doc:
        raise HTTPException(404, "回测不存在")
    return doc
