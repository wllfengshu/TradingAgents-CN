from __future__ import annotations

import asyncio
from typing import Any, Dict

from fastapi import APIRouter

from web.backend.job_store import job_store
from web.backend.market_quotes import get_market_bundle
from web.backend.routers.jobs import nightly_status
from zstock.data_management import strategy_store as store
from zstock.data_management.stores import order_store, system_store

router = APIRouter(prefix="/api/workbench", tags=["workbench"])

# 工作台数据健康卡关注的表（PG 表名；接口字段仍叫 collection 以兼容前端 DataStat）
_KEY_TABLES = [
    "ohlcv",
    "capital_flow",
    "factor_market",
    "factor_sector",
    "factor_dragon",
    "factor_force",
]


@router.get("/summary")
async def workbench_summary():
    await store.ensure_strategy_indexes()

    data_health, strategies, backtests, order_count, nightly, market = await asyncio.gather(
        system_store.table_stats(_KEY_TABLES),
        store.list_strategies(limit=3),
        store.list_backtests(limit=3),
        order_store.count_all_orders(),
        _nightly_safe(),
        get_market_bundle(),
    )

    jobs = job_store.list(limit=20)
    running = [j for j in jobs if j.status in ("queued", "running")]

    ohlcv_latest = next(
        (x["latest_trade_date"] for x in data_health if x["collection"] == "ohlcv"),
        None,
    )
    market_latest = ohlcv_latest or next(
        (
            x["latest_trade_date"]
            for x in data_health
            if x["collection"] in ("factor_market", "capital_flow")
            and x.get("latest_trade_date")
        ),
        None,
    )

    index = (market or {}).get("index") or {}
    index_px = index.get("price")
    index_pct = index.get("change_pct")
    if index_px is not None:
        pct_txt = ""
        if index_pct is not None:
            pct_txt = f" {index_pct:+.2f}%"
        headline = f"{index.get('name') or '上证'} {index_px:.2f}{pct_txt}"
        if market_latest:
            headline += f" · 行情 {market_latest}"
    elif market_latest and nightly.get("exists"):
        headline = f"行情最新 {market_latest} · 夜跑 {nightly.get('status') or '未知'}"
    elif market_latest:
        headline = f"行情最新 {market_latest} · 夜跑未注册"
    elif nightly.get("exists"):
        headline = f"夜跑 {nightly.get('status') or '未知'} · 行情日期未知"
    else:
        headline = "数据与任务状态待确认"

    news = await _ai_news()

    return {
        "headline": headline,
        "ohlcv_latest": ohlcv_latest,
        "nightly": {
            "exists": bool(nightly.get("exists")),
            "status": nightly.get("status"),
            "next_run": nightly.get("next_run"),
            "last_run": nightly.get("last_run"),
        },
        "data_health": list(data_health),
        "recent_strategies": strategies,
        "recent_backtests": backtests,
        "order_count": int(order_count or 0),
        "running_jobs": len(running),
        "recent_jobs": [
            {
                "id": j.id,
                "kind": j.kind,
                "status": j.status,
                "message": j.message,
                "created_at": j.created_at,
            }
            for j in jobs[:5]
        ],
        "market": market,
        "news": news,
    }


async def _nightly_safe() -> Dict[str, Any]:
    try:
        return await asyncio.wait_for(nightly_status(), timeout=4.0)
    except Exception as e:
        return {"exists": False, "status": None, "error": str(e)}


async def _ai_news() -> list:
    """资讯占位：后续可接真实 AI 汇总；当前返回空列表由前端写空态。"""
    return []
