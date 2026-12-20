"""订单页收益曲线接口：实际成交账户净值 / 回撤 / 实盘资产对照点。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from web.backend import performance as perf
from web.backend.deps import get_db

router = APIRouter(prefix="/api/performance", tags=["performance"])


@router.get("")
async def performance(
    range: str = Query(perf.DEFAULT_RANGE, description="1m | 3m | 6m | 1y | all"),
    db=Depends(get_db),
):
    return await perf.build_performance(db, range)
