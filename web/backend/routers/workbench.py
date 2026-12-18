from __future__ import annotations

import asyncio
from typing import Any, Dict

from fastapi import APIRouter, Depends

from web.backend.deps import get_db
from web.backend.job_store import job_store
from web.backend.market_quotes import get_market_bundle
from web.backend.routers.jobs import nightly_status
from zstock.data_management import strategy_store as store
from zstock.data_management.query_service import (
    COL_CAPITAL_FLOW,
    COL_FACTOR_DRAGON,
    COL_FACTOR_FORCE,
    COL_FACTOR_MARKET,
    COL_FACTOR_SECTOR,
    COL_OHLCV,
)

router = APIRouter(prefix="/api/workbench", tags=["workbench"])

_KEY_COLS = [
    COL_OHLCV,
    COL_CAPITAL_FLOW,
    COL_FACTOR_MARKET,
    COL_FACTOR_SECTOR,
    COL_FACTOR_DRAGON,
    COL_FACTOR_FORCE,
]


async def _col_health(db, name: str) -> Dict[str, Any]:
    col = db[name]
    try:
        count = await col.estimated_document_count()
    except Exception:
        count = await col.count_documents({})
    latest = None
    # ohlcv 体量过大且未必有 trade_date 索引，避免拖垮工作台
    timeout_ms = 800 if name == COL_OHLCV else 2000
    try:
        doc = await asyncio.wait_for(
            col.find_one(
                {"trade_date": {"$exists": True, "$ne": None}},
                sort=[("trade_date", -1)],
                projection={"trade_date": 1, "_id": 0},
            ),
            timeout=timeout_ms / 1000.0,
        )
        if doc:
            latest = doc.get("trade_date")
    except Exception:
        latest = None
    return {"collection": name, "count": int(count or 0), "latest_trade_date": latest}


@router.get("/summary")
async def workbench_summary(db=Depends(get_db)):
    await store.ensure_strategy_indexes(db)

    data_health, strategies, backtests, order_count, nightly, market = await asyncio.gather(
        asyncio.gather(*[_col_health(db, name) for name in _KEY_COLS]),
        store.list_strategies(db, limit=3),
        store.list_backtests(db, limit=3),
        db["zstock_orders"].count_documents({}),
        _nightly_safe(),
        get_market_bundle(),
    )

    jobs = job_store.list(limit=20)
    running = [j for j in jobs if j.status in ("queued", "running")]

    ohlcv_latest = next(
        (x["latest_trade_date"] for x in data_health if x["collection"] == COL_OHLCV),
        None,
    )
    market_latest = ohlcv_latest or next(
        (
            x["latest_trade_date"]
            for x in data_health
            if x["collection"] in (COL_FACTOR_MARKET, COL_CAPITAL_FLOW)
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
