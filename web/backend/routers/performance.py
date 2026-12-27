"""订单页收益曲线接口：实际成交账户净值 / 回撤 / 实盘资产对照点。"""
from __future__ import annotations

from fastapi import APIRouter, Query

from web.backend import performance as perf

router = APIRouter(prefix="/api/performance", tags=["performance"])


@router.get("")
async def performance(
    range: str = Query(perf.DEFAULT_RANGE, description="1m | 3m | 6m | 1y | all"),
):
    return await perf.build_performance(range)


@router.get("/shadow")
async def shadow_performance(
    range: str = Query(perf.DEFAULT_RANGE, description="1m | 3m | 6m | 1y | all"),
):
    """影子账页收益曲线：按影子账目标持仓计算（订单页按实际成交订单计算）。"""
    return await perf.build_shadow_performance(range)
