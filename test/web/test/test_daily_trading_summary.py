from web.backend import daily_trading_summary as dts
from web.backend.daily_trading_summary import compute_weight_diff


def test_compute_weight_diff_l1():
    shadow = {"600000": 0.10, "511090": 0.05}
    actual = {"600000": 0.08, "511090": 0.10}
    out = compute_weight_diff(shadow, actual)
    assert out["l1_tracking_error"] == 0.07
    assert "600000" in out["rows"][0]["code"] or out["rows"][0]["code"] == "511090"


def test_build_daily_summary_drops_order_items(monkeypatch):
    """逐笔委托明细不进日结摘要（订单表是权威源），但汇总与未成交清单保留。"""
    monkeypatch.setattr(dts, "_actual_portfolio_weights", lambda day: {"available": False, "weights": {}})
    monkeypatch.setattr(dts, "load_limit_blocks", lambda day: [])
    items = [
        {"order_id": f"20261217-{i}", "stock_code": "511090", "direction": "buy",
         "volume": 100, "price": None, "status": "created"}
        for i in range(60)
    ]
    orders = {"available": True, "total": len(items), "by_status": {"created": len(items)},
              "items": items}
    summary = dts.build_daily_summary("2026-12-17", tasks={}, orders=orders,
                                      shadow={"available": False})
    assert "items" not in summary["orders"], "逐笔明细不应写进日结摘要"
    assert summary["orders"]["total"] == len(items)  # 汇总总数仍是全量
    assert summary["orders"]["by_status"] == {"created": len(items)}

    # 未成交/失败清单从原始 orders 筛，不受 items 移除影响：rejected / cancel_failed 要进，
    # created / cancelled 不进。
    orders2 = {"available": True, "total": 4,
               "by_status": {"rejected": 1, "cancel_failed": 1, "created": 1, "cancelled": 1},
               "items": [
                   {"order_id": "R1", "stock_code": "511090", "status": "rejected",
                    "price": 1.0, "reject_reason": "废单"},
                   {"order_id": "CF1", "stock_code": "511260", "status": "cancel_failed",
                    "price": 2.0},
                   {"order_id": "C1", "stock_code": "511260", "status": "created"},
                   {"order_id": "CX1", "stock_code": "511090", "status": "cancelled"},
               ]}
    summary2 = dts.build_daily_summary("2026-12-17", tasks={}, orders=orders2,
                                       shadow={"available": False})
    unfilled = summary2["orders_unfilled_or_failed"]
    assert [u["order_id"] for u in unfilled] == ["R1", "CF1"]

