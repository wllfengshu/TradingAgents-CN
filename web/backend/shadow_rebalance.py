"""18:00 盘后「影子账调仓结果」回写：按当日订单终态给出每只目标标的的真实调仓结果。

背景：早盘 9:15 写入的 ``zstock_shadow_receipts.by_code`` 是报单时点快照，
``submitted`` 只代表“委托提交成功”，不反映后续成交 / 拒单 / 撤单。影子账页
把它翻译成“已完成调仓”会误导。本模块在订单对账（``reconcile_today_orders``）
之后运行，按订单终态给每只标的生成盘后结果，写回同一份回执的
``postmarket_by_code`` 字段（保留早盘 by_code 做对照），供影子账页展示
“有没有真的调到目标”。

结果取值（写回 by_code 的 value）：
- filled 成交完成 / partial 部分成交
- limit_blocked 涨跌停拦截 / rejected 委托被拒 / cancel_failed 撤单失败
- cancelled 已撤单 / unfilled 未成交 / unchanged 无需调仓 / no_order 无委托

任何异常都不拖垮 18:00 复盘主流程，失败只返回 available=False 的统计。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from web.backend.job_scripts._base import run_async_with_isolated_db
from zstock.common.utils.common_utils import shanghai_now_iso

COL_ORDERS = "zstock_orders"
COL_RECEIPTS = "zstock_shadow_receipts"

# 同标的当日多笔订单（补发 / 重挂）时取“最能反映实际结果”的状态。
_RESULT_RANK: Dict[str, int] = {
    "no_order": 0,
    "unfilled": 1,
    "cancelled": 2,
    "cancel_failed": 3,
    "rejected": 4,
    "limit_blocked": 5,
    "partial": 6,
    "filled": 7,
    "unchanged": 8,  # 无需调仓是终态，不该被一笔补发单覆盖
}


def _code_key(value: Any) -> str:
    """代码归一：去掉交易所后缀，与影子账 holdings / 回执 by_code 对齐。"""
    return str(value or "").strip().upper().split(".")[0]


def result_from_order(doc: Dict[str, Any]) -> str:
    """单笔订单 → 盘后调仓结果 code。优先用订单对账终态，回退原始 status。"""
    recon = str(doc.get("reconcile_status") or "").strip().lower()
    st = str(doc.get("status") or "").strip().lower()
    if recon in ("filled", "partial", "limit_blocked", "rejected", "cancelled",
                 "cancel_failed", "unfilled"):
        return recon
    if st in ("filled",):
        return "filled"
    if st in ("partial", "partial_filled"):
        return "partial"
    if st == "cancelled":
        return "cancelled"
    if st == "cancel_failed":
        return "cancel_failed"
    if st in ("rejected", "failed", "error") or doc.get("reject_reason") or doc.get("rejection_reason"):
        return "rejected"
    return "unfilled"


def build_postmarket_by_code(
    orders: List[Dict[str, Any]],
    early_by_code: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """按标的聚合当日订单终态；早盘标 unchanged 且无订单的标的保持 unchanged。"""
    merged: Dict[str, str] = {}

    def _put(code: str, result: str) -> None:
        code = _code_key(code)
        if not code:
            return
        old = merged.get(code)
        if old is None or _RESULT_RANK.get(result, 0) > _RESULT_RANK.get(old, 0):
            merged[code] = result

    for doc in orders or []:
        code = _code_key(doc.get("stock_code") or doc.get("code"))
        if code:
            _put(code, result_from_order(doc))

    for code, status in (early_by_code or {}).items():
        key = _code_key(code)
        if key and key not in merged and str(status).strip().lower() == "unchanged":
            merged[key] = "unchanged"

    return merged


def reconcile_shadow_rebalance(trade_date: str) -> Dict[str, Any]:
    """读当日订单终态 + 早盘回执，生成盘后调仓结果并写回回执表。

    在 ``reconcile_today_orders`` 之后调用，确保订单已带 reconcile_status。
    只 ``$set`` 新增字段，不覆盖早盘 by_code / status / executed_at。
    """
    day = (trade_date or "").strip()[:10]
    if not day:
        return {"available": False, "trade_date": day, "error": "trade_date 为空"}

    async def _run() -> Dict[str, Any]:
        from zstock.common.utils.db_utils import get_database
        from web.backend.routers.orders import order_date_clause

        db = get_database()
        orders = await db[COL_ORDERS].find(order_date_clause(day)).to_list(length=None)
        receipt = await db[COL_RECEIPTS].find_one({"_id": day}) or {}
        early_by_code = receipt.get("by_code") if isinstance(receipt.get("by_code"), dict) else {}
        by_code = build_postmarket_by_code(list(orders or []), early_by_code)
        now_iso = shanghai_now_iso()
        await db[COL_RECEIPTS].update_one(
            {"_id": day},
            {"$set": {"postmarket_by_code": by_code, "postmarket_at": now_iso}},
            upsert=True,
        )
        by_result: Dict[str, int] = {}
        for v in by_code.values():
            by_result[v] = by_result.get(v, 0) + 1
        return {
            "available": True,
            "trade_date": day,
            "by_code": by_code,
            "by_result": by_result,
            "postmarket_at": now_iso,
            "order_count": len(orders or []),
        }

    try:
        return run_async_with_isolated_db(_run)
    except Exception as e:  # 落库失败不打断复盘
        return {
            "available": False,
            "trade_date": day,
            "by_code": {},
            "by_result": {},
            "error": str(e)[:300],
        }
