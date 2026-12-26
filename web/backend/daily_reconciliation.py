"""日结对账落库：组合级结论一天一条，供历史查询。

18:00 盘后复盘的产物原本只落在 ``output/daily_summary/<day>.json``（同日覆盖、
无查询入口、还可能被测试/手工调用冲掉）和 ``output/postmarket/<day>.{md,json}``。
这里把「一天一条」的组合级结论按 trade_date upsert 进 Mongo，作为权威源：

- shadow_tracking：影子权重 vs 实盘权重、L1 跟踪误差、逐代码偏离
- tasks / orders / shadow：任务状态、委托汇总、影子账快照信息
- limit_blocks 汇总、orders_unfilled_or_failed、order_reconciliation 回写统计
- analysis：AI 复盘结论（risk_level / summary / issues / recommendation）

逐笔委托明细不在本表（orders.items 已移除）：订单表 zstock_orders 是权威源，
日结页按 trade_date 实时查 /api/orders。订单级结论（reconcile_status 等）
见 order_reconciliation.py。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from web.backend.job_scripts._base import run_async_with_isolated_db

logger = logging.getLogger(__name__)

DAILY_RECON_COLLECTION = "daily_reconciliation"
MAX_HISTORY = 365
_SHANGHAI_TZ = timezone(timedelta(hours=8))


async def ensure_daily_reconciliation_indexes(db: Any) -> None:
    """保证 trade_date 唯一索引；历史重复按最新一条去重后再建，异常不阻断启动。"""
    try:
        col = db[DAILY_RECON_COLLECTION]
        await col.create_index([("trade_date", 1)], unique=True, name="trade_date_unique")
        return
    except Exception as e:
        logger.warning("日结对账唯一索引创建失败，尝试清理历史重复: %s", e)
    try:
        col = db[DAILY_RECON_COLLECTION]
        docs = await col.find({}).to_list(length=None)
        seen: Dict[str, Any] = {}
        for doc in docs or []:
            day = str(doc.get("trade_date") or "")[:10]
            if not day:
                continue
            prev = seen.get(day)
            if prev is None or str(doc.get("_id", "")) >= str(prev.get("_id", "")):
                seen[day] = doc
        for doc in docs or []:
            day = str(doc.get("trade_date") or "")[:10]
            if day and seen.get(day) is not doc and doc.get("_id") is not None:
                await col.delete_one({"_id": doc["_id"]})
        await col.create_index([("trade_date", 1)], unique=True, name="trade_date_unique")
    except Exception as e:
        logger.warning("日结对账去重/唯一索引创建失败: %s", e)


async def check_order_scan_integrity(db: Any, *, max_scan: int = 0) -> Dict[str, Any]:
    """订单账本完整性自检：全量订单数必须等于收益曲线键集分页实际扫描条数。

    收益曲线（``performance.build_performance``）按 ``_id`` 键集分页读订单，
    一旦分页漏读/超上限，净值会静默算错。这里用两条互不依赖的路径对照：
    ``count_documents({})`` 全量计数 vs ``_iter_order_batches`` 实际逐条扫描数；
    不相等或扫描超上限都返回 ``ok=False`` + 明确 error，供盘后任务记失败并告警。

    ``max_scan``（扫描条数上限）默认用 performance 模块同一常量，可注入小值做单测。
    """
    from web.backend import performance as perf

    cap = int(max_scan) if max_scan else int(perf._MAX_ORDER_SCAN)
    out: Dict[str, Any] = {"ok": False, "total": None, "scanned": 0, "error": None}
    col = db[perf.COL_ORDERS]
    try:
        out["total"] = int(await col.count_documents({}))
    except Exception as e:
        out["error"] = f"订单全量计数失败: {str(e)[:200]}"
        return out
    scanned = 0
    try:
        async for _doc in perf._iter_order_batches(col, max_scan=cap):
            scanned += 1
    except perf.OrderScanTruncated as e:
        out["scanned"] = scanned
        out["error"] = str(e)
        return out
    except Exception as e:
        out["scanned"] = scanned
        out["error"] = f"订单键集扫描失败: {str(e)[:200]}"
        return out
    out["scanned"] = scanned
    if scanned != out["total"]:
        out["error"] = (
            f"订单扫描条数 {scanned} != 全量订单数 {out['total']}，"
            "可能有订单被静默漏读（收益曲线/账本会失真）"
        )
        return out
    out["ok"] = True
    return out


def check_order_ledger_integrity() -> Dict[str, Any]:
    """盘后任务用的同步入口：开隔离事件循环 + 独立 Mongo 会话跑完整性自检。"""

    async def _run() -> Dict[str, Any]:
        from zstock.common.utils.db_utils import get_database

        return await check_order_scan_integrity(get_database())

    try:
        return run_async_with_isolated_db(_run)
    except Exception as e:
        return {"ok": False, "total": None, "scanned": 0,
                "error": f"订单扫描完整性自检异常: {str(e)[:200]}"}


def build_reconciliation_doc(
    trade_date: str,
    *,
    summary: Optional[Dict[str, Any]] = None,
    analysis: Optional[Dict[str, Any]] = None,
    result: Optional[Dict[str, Any]] = None,
    order_reconciliation: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """把日结摘要 + AI 结论 + 复盘结果 + 订单回写统计合成一条对账文档。

    刻意不塞逐笔明细：``orders.items``（订单表是更活的源，日结页按 trade_date
    实时查订单接口）、``limit_blocks.items``（属于 jsonl / 本地报告）、完整
    prompt——这些塞进 Mongo 一天一条的文档只会造出一份会过期的重复快照。

    ``orders`` 只保留汇总（total / by_status / by_direction / bond_bought），
    用于回答「18:00 那一刻看到多少笔委托」；逐笔明细请以订单表为准。
    """
    summary = summary or {}
    analysis = analysis or {}
    result = result or {}
    limits = summary.get("limit_blocks") or {}
    raw_orders = summary.get("orders") or {}
    # orders 汇总保留，逐笔 items 去掉：订单表才是委托明细的权威源。
    orders_summary = {k: v for k, v in raw_orders.items() if k != "items"}
    return {
        "trade_date": (trade_date or "")[:10],
        "generated_at": datetime.now(_SHANGHAI_TZ).replace(tzinfo=None).isoformat(sep=" ", timespec="seconds"),
        "status": result.get("status"),
        "message": result.get("message"),
        "pushed": bool(result.get("pushed")),
        "push_skip_reason": result.get("push_skip_reason"),
        "analysis": {
            "risk_level": analysis.get("risk_level"),
            "summary": analysis.get("summary"),
            "issues": analysis.get("issues") or [],
            "recommendation": analysis.get("recommendation"),
        },
        "tasks": summary.get("tasks") or {},
        "orders": orders_summary,
        "shadow": summary.get("shadow") or {},
        "shadow_tracking": summary.get("shadow_tracking") or {},
        "limit_blocks": {
            "count": len(limits.get("items") or []) if limits.get("items") is not None else limits.get("count", 0),
            "by_reason": limits.get("by_reason") or {},
        },
        "orders_unfilled_or_failed": summary.get("orders_unfilled_or_failed") or [],
        "order_reconciliation": order_reconciliation or {},
        # 订单扫描完整性自检（全量订单数 == 键集扫描条数）；空字典表示本次未采集
        "order_ledger_integrity": result.get("order_ledger_integrity") or {},
        "daily_summary_path": result.get("daily_summary_path"),
        "intraday_profit_note": summary.get("intraday_profit_note"),
    }


def save_daily_reconciliation(doc: Dict[str, Any]) -> Dict[str, Any]:
    """按 trade_date upsert（同日重跑覆盖，历史每天一条）；异常不外抛。

    兜底防线：失败运行的复盘（status=error，如影子账缺失）不允许写入权威源，
    即使调用方忘了判断也不会生成伪对账结论。
    """
    day = str(doc.get("trade_date") or "")[:10]
    if str(doc.get("status") or "").lower() == "error":
        return {
            "available": False, "trade_date": day,
            "skipped": "复盘状态=error，拒绝写入日结对账结论",
        }
    # 实盘账户取数失败时 total_value=0、L1 跟踪误差=1 都是伪值，
    # 写进权威源会让收益曲线的实盘对照点消失、对账页显示假偏离。
    tracking = doc.get("shadow_tracking") or {}
    if tracking.get("actual_available") is False:
        return {
            "available": False, "trade_date": day,
            "skipped": f"实盘账户取数失败（{str(tracking.get('actual_error') or 'actual_available=False')[:120]}），拒绝写入伪对账结论",
        }
    try:
        total_value = float(tracking.get("total_value")) if tracking.get("total_value") is not None else None
    except (TypeError, ValueError):
        total_value = None
    if total_value is not None and total_value <= 0:
        return {
            "available": False, "trade_date": day,
            "skipped": "实盘 total_value<=0，拒绝写入伪对账结论",
        }

    async def _run() -> Dict[str, Any]:
        from zstock.common.utils.db_utils import get_database

        db = get_database()
        await db[DAILY_RECON_COLLECTION].update_one(
            {"trade_date": day}, {"$set": doc}, upsert=True
        )
        return {"available": True, "trade_date": day}

    try:
        return run_async_with_isolated_db(_run)
    except Exception as e:
        return {"available": False, "trade_date": day, "error": str(e)[:300]}


async def list_reconciliations(db: Any, limit: int = 30) -> List[Dict[str, Any]]:
    """按交易日倒序取历史对账结果（主循环 API 用，db 由 get_db 注入）。"""
    size = max(1, min(int(limit), MAX_HISTORY))
    cursor = db[DAILY_RECON_COLLECTION].find({}).sort("trade_date", -1).limit(size)
    items: List[Dict[str, Any]] = []
    async for doc in cursor:
        doc["id"] = str(doc.pop("_id", ""))
        items.append(doc)
    return items


async def get_reconciliation(db: Any, trade_date: str) -> Optional[Dict[str, Any]]:
    doc = await db[DAILY_RECON_COLLECTION].find_one({"trade_date": (trade_date or "")[:10]})
    if not doc:
        return None
    doc["id"] = str(doc.pop("_id", ""))
    return doc
