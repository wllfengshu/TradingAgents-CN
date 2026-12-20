"""日结对账落库：组合级结论一天一条，供历史查询。

18:00 盘后复盘的产物原本只落在 ``logs/daily_summary/<day>.json``（同日覆盖、
无查询入口、还可能被测试/手工调用冲掉）和 ``output/postmarket/<day>.{md,json}``。
这里把「一天一条」的组合级结论按 trade_date upsert 进 Mongo，作为权威源：

- shadow_tracking：影子权重 vs 实盘权重、L1 跟踪误差、逐代码偏离
- tasks / orders / shadow：任务状态、委托汇总+逐笔委托明细、影子账快照信息
- limit_blocks 汇总、orders_unfilled_or_failed、order_reconciliation 回写统计
- analysis：AI 复盘结论（risk_level / summary / issues / recommendation）

订单级结论（reconcile_status 等）不在这里，见 order_reconciliation.py。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from web.backend.job_scripts._base import run_async_with_isolated_db

DAILY_RECON_COLLECTION = "daily_reconciliation"
MAX_HISTORY = 365


def build_reconciliation_doc(
    trade_date: str,
    *,
    summary: Optional[Dict[str, Any]] = None,
    analysis: Optional[Dict[str, Any]] = None,
    result: Optional[Dict[str, Any]] = None,
    order_reconciliation: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """把日结摘要 + AI 结论 + 复盘结果 + 订单回写统计合成一条对账文档。

    ``orders.items``（逐笔委托明细，采集端已限量 50 笔）保留，和影子账逐代码
    偏离对称，供日结对账页逐笔核对。刻意不塞的是 ``limit_blocks.items`` / 完整
    prompt：那些属于 jsonl / 本地报告，塞进 Mongo 一天一条的文档只会把集合撑大。
    """
    summary = summary or {}
    analysis = analysis or {}
    result = result or {}
    limits = summary.get("limit_blocks") or {}
    return {
        "trade_date": (trade_date or "")[:10],
        "generated_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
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
        "orders": summary.get("orders") or {},
        "shadow": summary.get("shadow") or {},
        "shadow_tracking": summary.get("shadow_tracking") or {},
        "limit_blocks": {
            "count": len(limits.get("items") or []) if limits.get("items") is not None else limits.get("count", 0),
            "by_reason": limits.get("by_reason") or {},
        },
        "orders_unfilled_or_failed": summary.get("orders_unfilled_or_failed") or [],
        "order_reconciliation": order_reconciliation or {},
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
