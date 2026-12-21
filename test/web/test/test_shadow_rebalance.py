"""18:00 影子账调仓结果回写：按订单终态收敛，写回回执 postmarket_by_code。"""
from __future__ import annotations

from web.backend import shadow_rebalance as sr


def test_result_from_order_uses_reconcile_status():
    for recon, expected in [
        ("filled", "filled"), ("partial", "partial"),
        ("rejected", "rejected"), ("cancelled", "cancelled"),
        ("limit_blocked", "limit_blocked"),
    ]:
        assert sr.result_from_order({"reconcile_status": recon, "status": "submitted"}) == expected


def test_result_from_order_falls_back_to_raw_status():
    assert sr.result_from_order({"status": "cancel_failed"}) == "cancel_failed"
    assert sr.result_from_order({"status": "filled"}) == "filled"
    assert sr.result_from_order({"status": "rejected"}) == "rejected"
    assert sr.result_from_order({"status": "rejection_reason_holder", "rejection_reason": "x"}) == "rejected"
    assert sr.result_from_order({"status": "created"}) == "unfilled"


def test_build_postmarket_by_code_merges_and_keeps_unchanged():
    orders = [
        {"stock_code": "511090.SH", "reconcile_status": "rejected"},
        {"stock_code": "511090", "reconcile_status": "filled"},  # 补发成功覆盖拒单
        {"stock_code": "511260", "status": "cancel_failed"},
    ]
    early = {"511090": "submitted", "511260": "deferred", "518880": "unchanged"}
    out = sr.build_postmarket_by_code(orders, early)
    assert out["511090"] == "filled"
    assert out["511260"] == "cancel_failed"
    assert out["518880"] == "unchanged"


def test_build_postmarket_by_code_empty_orders_keeps_unchanged():
    out = sr.build_postmarket_by_code([], {"511090": "submitted", "518880": "unchanged"})
    assert out == {"518880": "unchanged"}


def test_terminal_states_are_not_reported_as_pending_in_router():
    """拒单/撤单失败/涨跌停=失败，未成交/撤单=未成交；只有无委托才是待执行。"""
    from web.backend.routers.shadow import _conclude_rebalance

    for detail in ("cancel_failed", "rejected", "limit_blocked"):
        assert _conclude_rebalance(detail, "submitted") == "failed"
    for detail in ("unfilled", "cancelled"):
        assert _conclude_rebalance(detail, "submitted") == "unfilled"
    assert _conclude_rebalance("no_order", "submitted") == "pending"
    assert _conclude_rebalance("partial", "submitted") == "partial"
    assert _conclude_rebalance("filled", "submitted") == "completed"
    assert _conclude_rebalance(None, "unchanged") == "unchanged"
