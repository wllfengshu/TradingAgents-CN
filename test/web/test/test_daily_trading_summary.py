from web.backend.daily_trading_summary import compute_weight_diff


def test_compute_weight_diff_l1():
    shadow = {"600000": 0.10, "511090": 0.05}
    actual = {"600000": 0.08, "511090": 0.10}
    out = compute_weight_diff(shadow, actual)
    assert out["l1_tracking_error"] == 0.07
    assert "600000" in out["rows"][0]["code"] or out["rows"][0]["code"] == "511090"

