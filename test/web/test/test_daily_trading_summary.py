from web.backend import daily_trading_summary as dts
from web.backend.daily_trading_summary import compute_weight_diff


def test_compute_weight_diff_l1():
    shadow = {"600000": 0.10, "511090": 0.05}
    actual = {"600000": 0.08, "511090": 0.10}
    out = compute_weight_diff(shadow, actual)
    assert out["l1_tracking_error"] == 0.07
    assert "600000" in out["rows"][0]["code"] or out["rows"][0]["code"] == "511090"


def test_build_daily_summary_keeps_order_items_up_to_limit(monkeypatch):
    """逐笔委托明细要保留进日结摘要（含 created 补跑单），但限量防撑大文档。"""
    monkeypatch.setattr(dts, "_actual_portfolio_weights", lambda day: {"available": False, "weights": {}})
    monkeypatch.setattr(dts, "load_limit_blocks", lambda day: [])
    items = [
        {"order_id": f"20261217-{i}", "stock_code": "511090", "direction": "buy",
         "volume": 100, "price": None, "status": "created"}
        for i in range(dts.MAX_ORDER_ITEM_DETAILS + 10)
    ]
    orders = {"available": True, "total": len(items), "by_status": {"created": len(items)},
              "items": items}
    summary = dts.build_daily_summary("2026-12-17", tasks={}, orders=orders,
                                      shadow={"available": False})
    kept = summary["orders"]["items"]
    assert len(kept) == dts.MAX_ORDER_ITEM_DETAILS
    assert kept[0]["order_id"] == "20261217-0"
    assert summary["orders"]["total"] == len(items)  # 汇总总数仍是全量

