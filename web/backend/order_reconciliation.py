"""18:00 盘后「订单级」对账：把复盘结论回写 zstock_orders。

postmarket_1800 只负责只读地汇总订单，本模块负责把订单级结论写回订单文档：

- ``reconcile_status``：终态分类（filled / partial / unfilled / rejected /
  cancelled / cancel_failed / limit_blocked / unknown）
- ``limit_block_reason``：涨跌停拦截原因，能按 order_id 精确匹配就精确，
  历史 jsonl 没有 order_id 时退化为 (code, side) 匹配
- ``reconciled_at`` / ``reconcile_trade_date``：回写时间与所属交易日

组合级结论（L1 跟踪误差、任务状态、AI 分析等）一天一条，不写订单表，
见 daily_reconciliation.py。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from web.backend.job_scripts._base import run_async_with_isolated_db
from web.backend.limit_order_audit import load_limit_blocks
from zstock.common.utils.common_utils import shanghai_now_iso

COL_ORDERS = "zstock_orders"

_FAILED = {"failed", "rejected", "error"}
_OPEN = {"created", "submitting", "submitted", "pending", "partial", "partial_filled"}


def _num(value: Any) -> Optional[float]:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n


def block_reason_maps(blocks: List[Dict[str, Any]]):
    """返回 (按 order_id, 按 (code, side)) 两份拦截原因索引。

    顶层 order_id 优先；兼容早期只写在 extra["order_id"] 的 jsonl。
    同键多条时取最后一条（最新的拦截记录）。
    """
    by_order: Dict[str, str] = {}
    by_code_side: Dict[Tuple[str, str], str] = {}
    for row in blocks or []:
        reason = str(row.get("reason") or "").strip()
        if not reason:
            continue
        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        oid = str(row.get("order_id") or extra.get("order_id") or "").strip()
        code = str(row.get("code") or "").strip()
        side = str(row.get("side") or "").lower()
        if oid:
            by_order[oid] = reason
        if code and side:
            by_code_side[(code, side)] = reason
    return by_order, by_code_side


def classify_order(doc: Dict[str, Any], block_reason: Optional[str] = None) -> str:
    """按订单文档自身字段 + 拦截留痕给出对账终态标签。"""
    if block_reason:
        return "limit_blocked"
    st = str(doc.get("status") or "").lower()
    if st in _FAILED or doc.get("reject_reason"):
        return "rejected"
    if st == "cancelled":
        return "cancelled"
    if st == "cancel_failed":
        # 撤单失败：委托仍在场、未成交，既不是已撤(cancelled)也不是拒单(rejected)。
        return "cancel_failed"
    vol = _num(doc.get("volume"))
    filled = _num(doc.get("filled_volume"))
    if st == "filled" or (vol and vol > 0 and filled is not None and filled >= vol):
        return "filled"
    if filled is not None and filled > 0:
        return "partial"
    if st in _OPEN or st in _FAILED:
        return "unfilled"
    return "unknown"


def _order_code_side(doc: Dict[str, Any]) -> Tuple[str, str]:
    code = str(doc.get("stock_code") or doc.get("code") or "").strip()
    side = str(doc.get("direction") or doc.get("side") or "").lower()
    return code, side


def reconcile_today_orders(
    trade_date: str,
    blocks: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """在隔离 DB 会话里，把今日订单的对账结论批量回写。

    任何异常都不该拖垮 18:00 复盘主流程，失败只返回 available=False 的统计。
    """
    day = (trade_date or "")[:10]
    rows = blocks if blocks is not None else load_limit_blocks(day)
    by_order, by_code_side = block_reason_maps(rows)

    async def _run() -> Dict[str, Any]:
        from zstock.common.utils.db_utils import get_database
        from web.backend.routers.orders import order_date_clause

        db = get_database()
        docs = await db[COL_ORDERS].find(order_date_clause(day)).to_list(length=None)
        now_iso = shanghai_now_iso()
        by_status: Dict[str, int] = {}
        blocks_matched = 0
        exact = 0
        for doc in docs or []:
            oid = str(doc.get("order_id") or "").strip()
            reason = by_order.get(oid)
            if reason and oid:
                exact += 1
            if not reason:
                reason = by_code_side.get(_order_code_side(doc))
            status = classify_order(doc, reason)
            if reason:
                blocks_matched += 1
            payload = {
                "reconcile_status": status,
                "limit_block_reason": reason,
                "reconciled_at": now_iso,
                "reconcile_trade_date": day,
            }
            key = {"order_id": oid} if oid else {"_id": doc.get("_id")}
            await db[COL_ORDERS].update_one(key, {"$set": payload})
            by_status[status] = by_status.get(status, 0) + 1
        return {
            "available": True,
            "trade_date": day,
            "total": len(docs or []),
            "by_status": by_status,
            "blocks_matched": blocks_matched,
            "blocks_exact_by_order_id": exact,
            "reconciled_at": now_iso,
        }

    try:
        return run_async_with_isolated_db(_run)
    except Exception as e:  # 落库失败不打断复盘
        return {
            "available": False,
            "trade_date": day,
            "total": 0,
            "by_status": {},
            "blocks_matched": 0,
            "blocks_exact_by_order_id": 0,
            "error": str(e)[:300],
        }
