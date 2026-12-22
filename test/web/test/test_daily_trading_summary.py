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


def test_compute_weight_diff_skips_zero_pair():
    out = compute_weight_diff({"a": 0.0}, {"a": 0.0})
    assert out["rows"] == [] and out["l1_tracking_error"] == 0.0


def _patch_actual(monkeypatch, ex):
    from web.backend.job_scripts import _base

    monkeypatch.setattr(_base, "_new_executor", lambda: ex)

    def _run(fn):
        import asyncio
        return asyncio.run(fn())

    monkeypatch.setattr(_base, "run_async_with_isolated_db", _run)


def test_actual_portfolio_weights_branches(monkeypatch):
    class _Ex:
        def __init__(self, account=None, positions=None, prices=None, raise_exc=False):
            self.account = account
            self.positions = positions
            self.prices = prices or {}
            self.raise_exc = raise_exc

        def get_account_info(self):
            if self.raise_exc:
                raise RuntimeError("qmt down")
            return self.account

        def get_positions(self):
            return self.positions

        def get_price_map(self, codes):
            return self.prices

    _patch_actual(monkeypatch, _Ex({"cash": "bad", "total_value": "bad"}, []))
    out = dts._actual_portfolio_weights("2026-12-20")
    assert out["available"] is False and out["error"] == "total_value<=0"

    ex = _Ex(
        {"cash": 100.0, "total_value": 1000.0},
        [
            {"code": "600000.SH", "volume": "100"},
            {"code": "000001", "volume": "bad", "current_price": 10},
            {"code": "", "volume": 10},
            {"code": "000002", "volume": 0},
        ],
        {"600000": 5.0},
    )
    _patch_actual(monkeypatch, ex)
    out2 = dts._actual_portfolio_weights("2026-12-20")
    assert out2["available"] is True
    assert out2["weights"]["600000"] == 0.5 and out2["weights"]["__CASH__"] == 0.1
    assert "000001" not in out2["weights"]
    assert out2["total_value"] == 1000.0

    _patch_actual(monkeypatch, _Ex(raise_exc=True))
    out3 = dts._actual_portfolio_weights("2026-12-20")
    assert out3["available"] is False and "qmt down" in out3["error"]


def test_build_daily_summary_full_fields(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(dts, "_actual_portfolio_weights", lambda day: {
        "available": True, "weights": {"511090": 0.6, "__CASH__": 0.1},
        "total_value": 1000.0, "error": None})
    monkeypatch.setattr(dts, "load_limit_blocks", lambda day: [
        {"reason": "limit_up"}, {"reason": "limit_up"}, {"reason": None}])
    shadow = {
        "available": True, "trade_date": "2026-12-20",
        "holdings": [{"code": "511090", "weight": 0.5}, {"code": "000001", "weight": 0.2}, {"code": ""}],
    }
    orders = {
        "available": True, "total": 4, "by_status": {"failed": 1}, "by_direction": {"buy": 1},
        "bond_bought": 1, "error": None,
        "items": [
            {"order_id": "o1", "stock_code": "511090", "direction": "buy", "status": "failed",
             "price": 1, "reject_reason": "r"},
            {"order_id": "o2", "stock_code": "511090", "direction": "sell", "status": "partial",
             "price": 2, "rejection_reason": "rr"},
            {"order_id": "o3", "stock_code": "000001", "status": "filled"},
            {"order_id": "o4", "stock_code": "000001", "status": "weird"},
        ],
    }
    summary = dts.build_daily_summary("2026-12-20 00:00:00", tasks={"a": "ok"}, orders=orders, shadow=shadow)
    assert summary["trade_date"] == "2026-12-20"
    assert summary["shadow_tracking"]["cash_pct"] == 0.1
    assert summary["shadow_tracking"]["bond_511090_pct"] == 0.6
    assert summary["shadow_tracking"]["total_value"] == 1000.0
    assert summary["limit_blocks"]["count"] == 3
    assert summary["limit_blocks"]["by_reason"] == {"limit_up": 2, "unknown": 1}
    assert [u["order_id"] for u in summary["orders_unfilled_or_failed"]] == ["o1", "o2"]
    assert summary["orders_unfilled_or_failed"][1]["reject_reason"] == "rr"
    assert summary["shadow"]["holding_count"] == 3

    monkeypatch.setattr(dts, "_SUMMARY_DIR", tmp_path)
    p = dts.write_daily_summary_file("2026-12-20", summary)
    assert p.exists() and json.loads(p.read_text(encoding="utf-8"))["trade_date"] == "2026-12-20"

