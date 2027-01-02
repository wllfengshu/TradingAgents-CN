from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List

from fastapi import APIRouter

from web.backend.job_store import job_store
from web.backend.market_quotes import get_market_bundle
from web.backend.routers.jobs import nightly_status
from web.backend.workbench_trust import build_trust
from zstock.data_management import strategy_store as store
from zstock.data_management.stores import order_store, system_store
from zstock.monitor_management.collectors import collect_news

logger = logging.getLogger(__name__)

# 工作台资讯：与盘前/盘后复盘同一快讯源。页面至少展示 2 条，多取几条备用。
_NEWS_LIMIT = 6
_NEWS_MIN = 2
_NEWS_TTL_SEC = 600.0
_NEWS_CACHE: Dict[str, Any] = {"ts": 0.0, "items": []}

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

    news_task = asyncio.create_task(_ai_news())
    try:
        data_health, strategies, backtests, order_count, nightly, market = await asyncio.gather(
            system_store.table_stats(_KEY_TABLES),
            store.list_strategies(limit=3),
            store.list_backtests(limit=3),
            order_store.count_all_orders(),
            _nightly_safe(),
            get_market_bundle(),
        )
    except Exception as exc:  # noqa: BLE001
        # 库不可用时仍返回页面骨架，具体原因放进 trust / runtime.database。
        data_health, strategies, backtests, order_count = [], [], [], 0
        nightly = {"exists": False, "status": None, "error": str(exc)}
        market = {}
    news = await news_task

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

    payload = {
        "headline": headline,
        "ohlcv_latest": ohlcv_latest,
        "nightly": {
            "exists": bool(nightly.get("exists")),
            "status": nightly.get("status"),
            "next_run": nightly.get("next_run"),
            "last_run": nightly.get("last_run"),
            "last_status": nightly.get("last_status"),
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
    try:
        payload.update(await build_trust(data_health=list(data_health)))
    except Exception as exc:  # noqa: BLE001
        payload.update({
            "trust": {"level": "bad", "summary": "今日状态汇总失败"},
            "session": None,
            "shadow": None,
            "execution": None,
            "runtime": None,
            "freshness": [],
            "actions": [{
                "level": "bad",
                "title": "今日状态汇总失败",
                "detail": str(exc)[:200],
                "href": "/",
            }],
        })
    return payload


async def _nightly_safe() -> Dict[str, Any]:
    try:
        return await asyncio.wait_for(nightly_status(), timeout=4.0)
    except Exception as e:
        return {"exists": False, "status": None, "error": str(e)}


def _normalize_news(raw_items: Any) -> List[Dict[str, str]]:
    items: List[Dict[str, str]] = []
    seen = set()
    for raw in raw_items or []:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        if not title or title in seen:
            continue
        seen.add(title)
        items.append({
            "title": title,
            "summary": str(raw.get("summary") or "").strip()[:180],
            "url": str(raw.get("url") or "").strip(),
            "published_at": str(raw.get("published_at") or "").strip(),
        })
        if len(items) >= _NEWS_LIMIT:
            break
    return items


async def _ai_news() -> list:
    """工作台资讯。优先用缓存；抓取失败时退回上次成功结果，不把整页拖垮。"""
    now = time.monotonic()
    cached = list(_NEWS_CACHE.get("items") or [])
    if len(cached) >= _NEWS_MIN and now - float(_NEWS_CACHE.get("ts") or 0) < _NEWS_TTL_SEC:
        return cached
    try:
        payload = await asyncio.wait_for(
            asyncio.to_thread(collect_news, _NEWS_LIMIT),
            timeout=8.0,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("工作台资讯抓取失败: %s", exc)
        return cached
    items = _normalize_news(payload.get("items") if isinstance(payload, dict) else [])
    if len(items) >= _NEWS_MIN:
        _NEWS_CACHE["ts"] = now
        _NEWS_CACHE["items"] = items
        return items
    return items or cached
