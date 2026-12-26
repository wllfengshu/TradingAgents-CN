"""交易日结摘要：七任务状态 + 影子 vs 实盘偏离 + 涨跌停拦截清单。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from web.backend.limit_order_audit import load_limit_blocks
from zstock.common.logging_setup import output_dir

logger = logging.getLogger(__name__)

_SUMMARY_DIR = output_dir("daily_summary")

# 注：逐笔委托明细不写进日结摘要（orders.items 已移除）。订单表 zstock_orders
# 是权威源，日结页按 trade_date 实时查 /api/orders。逐笔明细仍留在 18:00 的
# markdown 报告（build_prompt 用原始采集 orders）与 logs/postmarket_review/<day>.log。


def compute_weight_diff(
    shadow_weights: Dict[str, float],
    actual_weights: Dict[str, float],
) -> Dict[str, Any]:
    """影子权重 vs 实盘市值权重对比。"""
    keys = sorted(set(shadow_weights) | set(actual_weights))
    rows: List[Dict[str, Any]] = []
    l1 = 0.0
    for code in keys:
        sw = float(shadow_weights.get(code, 0.0) or 0.0)
        aw = float(actual_weights.get(code, 0.0) or 0.0)
        delta = aw - sw
        l1 += abs(delta)
        if abs(delta) < 1e-6 and sw <= 0 and aw <= 0:
            continue
        rows.append(
            {
                "code": code,
                "shadow_weight": round(sw, 6),
                "actual_weight": round(aw, 6),
                "delta": round(delta, 6),
            }
        )
    rows.sort(key=lambda r: abs(r["delta"]), reverse=True)
    return {
        "l1_tracking_error": round(l1, 6),
        "rows": rows,
        "only_in_shadow": sorted(set(shadow_weights) - set(actual_weights)),
        "only_in_actual": sorted(set(actual_weights) - set(shadow_weights)),
    }


def _actual_portfolio_weights(trade_date: str) -> Dict[str, Any]:
    from web.backend.job_scripts._base import _new_executor, run_async_with_isolated_db
    from zstock.common.utils.common_utils import normalize_code

    out: Dict[str, Any] = {"available": False, "weights": {}, "cash": 0.0, "total_value": 0.0, "error": None}

    async def _run():
        ex = _new_executor()
        account = ex.get_account_info() or {}
        positions = ex.get_positions() or []
        codes = [normalize_code(str(p.get("code") or "")) for p in positions]
        codes = [c for c in codes if c]
        price_map = ex.get_price_map(codes) if codes else {}
        try:
            cash = float(account.get("cash") or 0.0)
            total = float(account.get("total_value") or 0.0)
        except (TypeError, ValueError):
            cash, total = 0.0, 0.0
        if total <= 0:
            return {"available": False, "weights": {}, "cash": cash, "total_value": total, "error": "total_value<=0"}
        weights: Dict[str, float] = {}
        for p in positions:
            code = normalize_code(str(p.get("code") or ""))
            if not code:
                continue
            try:
                vol = int(p.get("volume") or 0)
            except (TypeError, ValueError):
                vol = 0
            px = float(price_map.get(code) or p.get("current_price") or 0.0)
            mv = vol * px
            if mv > 0:
                weights[code] = mv / total
        weights["__CASH__"] = cash / total if total > 0 else 0.0
        return {"available": True, "weights": weights, "cash": cash, "total_value": total, "error": None}

    try:
        data = run_async_with_isolated_db(_run)
        out.update(data or {})
    except Exception as e:
        out["error"] = str(e)[:300]
        logger.error("日结摘要：读取实盘持仓失败 trade_date=%s: %s", trade_date, e)
    return out


def build_daily_summary(
    trade_date: str,
    *,
    tasks: Dict[str, Any],
    orders: Dict[str, Any],
    shadow: Dict[str, Any],
) -> Dict[str, Any]:
    day = trade_date[:10]
    shadow_w: Dict[str, float] = {}
    if shadow.get("available"):
        for h in shadow.get("holdings") or []:
            c = str(h.get("code") or "").strip()
            if not c:
                continue
            from zstock.common.utils.common_utils import normalize_code

            shadow_w[normalize_code(c)] = float(h.get("weight") or 0.0)

    actual = _actual_portfolio_weights(day)
    actual_w = dict(actual.get("weights") or {})
    # 对比持仓标的时用影子权重之和与股票市值；现金单独看 __CASH__
    shadow_for_diff = dict(shadow_w)
    actual_for_diff = {k: v for k, v in actual_w.items() if k != "__CASH__"}
    diff = compute_weight_diff(shadow_for_diff, actual_for_diff)
    cash_pct = round(float(actual_w.get("__CASH__", 0.0)), 6)
    bond_pct = round(float(actual_for_diff.get("511090", 0.0)), 6)

    limits = load_limit_blocks(day)
    limit_summary: Dict[str, int] = {}
    for row in limits:
        key = str(row.get("reason") or "unknown")
        limit_summary[key] = limit_summary.get(key, 0) + 1

    unfilled_limit_like: List[Dict[str, Any]] = []
    if orders.get("available"):
        terminal_ok = {"filled", "partial_filled", "cancelled"}
        # 从原始采集 orders 里筛未成交/失败单；这份清单有业务价值，保留。
        # 但逐笔明细本身不再写进摘要 orders.items。
        for it in orders.get("items") or []:
            st = str(it.get("status") or "").lower()
            if st in terminal_ok:
                continue
            if st in {"failed", "rejected", "error", "cancel_failed"} or st in {"pending", "submitted", "partial"}:
                unfilled_limit_like.append(
                    {
                        "order_id": it.get("order_id"),
                        "code": it.get("stock_code"),
                        "direction": it.get("direction"),
                        "status": it.get("status"),
                        "price": it.get("price"),
                        "reject_reason": it.get("reject_reason") or it.get("rejection_reason"),
                    }
                )

    return {
        "trade_date": day,
        "generated_at": datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None).isoformat(sep=" ", timespec="seconds"),
        "tasks": tasks,
        "orders": {
            "available": orders.get("available"),
            "total": orders.get("total"),
            "by_status": orders.get("by_status"),
            "by_direction": orders.get("by_direction"),
            "bond_bought": orders.get("bond_bought"),
            "error": orders.get("error"),
            # 逐笔委托明细不写这里：订单表是权威源，日结页实时查 /api/orders。
        },
        "shadow": {
            "available": shadow.get("available"),
            "trade_date": shadow.get("trade_date"),
            "holding_count": len(shadow.get("holdings") or []),
            "error": shadow.get("error"),
        },
        "shadow_tracking": {
            "actual_available": actual.get("available"),
            "actual_error": actual.get("error"),
            "total_value": actual.get("total_value"),
            "cash_pct": cash_pct,
            "bond_511090_pct": bond_pct,
            **diff,
        },
        "limit_blocks": {
            "count": len(limits),
            "by_reason": limit_summary,
            "items": limits,
        },
        "orders_unfilled_or_failed": unfilled_limit_like,
        "intraday_profit_note": (
            "盘中浮盈保护详见 trading_intraday 日志，检索 INTRADAY_PROFIT 且 event=sell；"
            "scenario 字段区分 A/B/C 卖出路径。"
        ),
    }


def write_daily_summary_file(trade_date: str, summary: Dict[str, Any]) -> Path:
    day = trade_date[:10]
    _SUMMARY_DIR.mkdir(parents=True, exist_ok=True)
    path = _SUMMARY_DIR / f"{day}.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("日结摘要已写入 %s", path)
    return path

