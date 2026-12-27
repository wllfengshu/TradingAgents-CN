"""sentiment：红黄绿灯、确认天数、风格切换状态机的离线单测。"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from zstock.strategy_management import sentiment as s


def _params(**overrides):
    mf = {
        "ma_window": 3,
        "trend_band": 0.03,
        "trend_band_green": 0.01,
        "trend_release": 0.0,
        "confirm_days": 2,
    }
    sd = {
        "momentum_threshold": 0.10,
        "reversal_threshold": -0.10,
        "release": 0.0,
        "short_window": 2,
        "base_window": 6,
        "price_window": 2,
        "price_band": 0.02,
        "confirm_days": 2,
    }
    return {"market_factors": mf, "style_detector": sd, **overrides}


@pytest.mark.parametrize(
    "mf,expected",
    [
        ({"trend_band": -1, "trend_release": 0.0}, (0.0, 0.03, 0.0)),  # red<=0 兜底 0.03，green<0 归零
        ({"trend_band": 0.04, "trend_band_green": -0.5, "trend_release": 0.01}, (0.0, 0.04, 0.01)),
        ({"trend_band": 0.02, "trend_band_green": 0.005, "trend_release": 0.0}, (0.005, 0.02, 0.0)),
    ],
)
def test_band_normalizes_values(mf, expected):
    assert s._band({"market_factors": mf}) == expected


@pytest.mark.parametrize(
    "gap,expected",
    [(0.02, "green"), (0.0, "yellow"), (-0.03, "red"), (-0.031, "red")],
)
def test_instant_grade_thresholds(gap, expected):
    assert s._instant_grade(gap, 0.01, 0.03) == expected


@pytest.mark.parametrize(
    "state,desired,count,confirm,expected",
    [
        ("yellow", "yellow", 0, 5, ("yellow", 0)),
        ("yellow", "red", 0, 1, ("red", 0)),
        ("yellow", "red", 0, 3, ("yellow", 1)),
        ("yellow", "red", 2, 3, ("red", 0)),
        ("yellow", "green", 1, 3, ("yellow", 2)),
    ],
)
def test_apply_confirm_days(state, desired, count, confirm, expected):
    assert s.apply_confirm_days(state, desired, count, confirm) == expected
    assert s._apply_confirm(state, desired, count, confirm) == expected


@pytest.mark.parametrize(
    "previous,gap,expected",
    [
        ("green", -0.04, "red"),
        ("green", 0.0, "yellow"),
        ("green", 0.02, "green"),
        ("red", 0.02, "green"),
        ("red", -0.05, "red"),
        ("red", 0.0, "yellow"),
        ("yellow", 0.02, "green"),
        ("yellow", -0.04, "red"),
        ("yellow", 0.0, "yellow"),
    ],
)
def test_hold_light_hysteresis(previous, gap, expected):
    assert s._hold_light(previous, gap, 0.01, 0.03, 0.0) == expected
    # release > 0 时，越过灭灯线才退出当前灯色
    assert s._hold_light("green", 0.03, 0.01, 0.03, 0.02) == "green"
    assert s._hold_light("green", 0.001, 0.01, 0.03, 0.02) == "yellow"
    assert s._hold_light("red", -0.03, 0.01, 0.03, 0.02) == "red"
    assert s._hold_light("red", -0.01, 0.01, 0.03, 0.02) == "yellow"


def test_light_result_score_clipped_and_open_blocked_on_red():
    p = _params()
    green = s._light_result(0.05, "green", {}, params=p)
    assert green["market_composite_score"] == 100.0
    assert green["position_scale_factor"] == 1.0
    assert green["allow_new_open"] is True
    red = s._light_result(-0.05, "red", {}, params=p)
    assert red["market_composite_score"] == 0.0
    assert red["allow_new_open"] is False


def test_neutral_market_result_and_nan_gap():
    neutral = s._neutral_market_result("沪深300", reason="test", params=_params(), data_missing=True)
    assert neutral["market_risk_level"] == "yellow"
    assert neutral["allow_new_open"] is True
    assert neutral["data_missing"] is True
    assert neutral["detail"] == {"reason": "test"}

    nan_res = s.score_market_from_gap(float("nan"), params=_params())
    assert nan_res["detail"]["reason"] == "trend_gap_nan"
    assert nan_res["data_missing"] is False


def test_score_market_from_gap_and_doc():
    p = _params()
    assert s.score_market_from_gap(0.02, params=p)["market_risk_level"] == "green"
    assert s.score_market_from_gap(-0.04, params=p)["market_risk_level"] == "red"
    assert s.score_market_from_doc({"trend_gap": "bad"}, params=p)["data_missing"] is True
    assert s.score_market_from_doc({"trend_gap": -0.04}, params=p)["market_risk_level"] == "red"


def test_score_market_from_closes_insufficient_and_series():
    p = _params()
    assert s.score_market_from_closes([1, 2], params=p)["detail"]["reason"] == "data_insufficient"
    closes = [100, 100, 100, 100, 103, 106, 109]
    out = s.score_market_from_closes(closes, params=p)
    assert out["market_risk_level"] == "green"
    assert out["detail"]["trend_release"] == 0.0
    mixed = [100, None, "bad", -1, float("nan"), 100, 100, 95, 90, 85]
    assert s.score_market_from_closes(mixed, params=p)["market_risk_level"] in ("red", "yellow", "green")

    docs = [
        {"trade_date": "2026-01-01", "trend_gap": -0.05},
        {"trade_date": "2026-01-02", "trend_gap": "bad"},
        {"trade_date": "2026-01-03", "trend_gap": -0.05},
    ]
    out2 = s.score_market_from_doc_series(docs, params=p)
    assert out2["market_risk_level"] == "red"
    assert out2["detail"]["confirm_window_days"] == 2
    assert s.score_market_from_doc_series([], params=p)["data_missing"] is True
    assert s.score_market_from_doc_series([{"trend_gap": None}], params=p)["data_missing"] is True


def test_score_market_sentiment_fallback_when_raw_missing(monkeypatch):
    from zstock.factor_management import factors_market as fm

    monkeypatch.setattr(fm.MarketFactors, "compute_market_raw", lambda *a, **k: {"reason": "no_data"})
    out = s.score_market_sentiment(pd.DataFrame(), params=_params())
    assert out["detail"] == {"reason": "no_data"}
    assert out["market_risk_level"] == "yellow"


@pytest.mark.parametrize(
    "frame,expected",
    [
        (pd.DataFrame({"close": [1.0, 2.0]}), True),
        (pd.DataFrame({"close": [1.0, 2.0, 3.0]}), False),
        (pd.DataFrame({"close": [0.0, 2.0, 3.0]}), True),
        (pd.DataFrame({"close": ["bad", "bad", "bad"]}), True),
        (pd.DataFrame({"other": [1, 2, 3]}), True),
    ],
)
def test_price_return_guard_branches(frame, expected):
    assert math.isnan(s._price_return(frame, 2)) is expected


@pytest.mark.parametrize(
    "previous,gap,price_ret,expected",
    [
        ("neutral", float("nan"), 0.0, "neutral"),
        ("neutral", 0.2, 0.05, "momentum"),
        ("neutral", 0.2, -0.05, "reversal"),
        ("neutral", 0.0, 0.0, "neutral"),
        ("momentum", 0.2, -0.05, "reversal"),
        ("momentum", 0.3, 0.01, "momentum"),
        ("momentum", 0.3, 0.0, "reversal"),
        ("momentum", 0.2, 0.05, "momentum"),
        ("momentum", 0.05, 0.0, "neutral"),
        ("reversal", 0.2, 0.05, "momentum"),
        ("reversal", 0.2, 0.01, "neutral"),
        ("reversal", 0.2, 0.0, "reversal"),
        ("reversal", 0.0, 0.0, "reversal"),
    ],
)
def test_hold_style_branches(previous, gap, price_ret, expected):
    assert s._hold_style(previous, gap, price_ret, 0.10, -0.10, 0.0, 0.02) == expected


def test_style_on_frame_and_detect_style():
    """不再 monkeypatch ``_amount_series``：它必须真实存在（P1-5 回归）。

    旧用例用 ``monkeypatch.setattr(s, "_amount_series", ..., raising=False)``
    把丢失的函数「造」了出来，掩盖了 detect_style 必抛 NameError 的缺陷。
    """
    p = _params()
    assert s._style_on_frame(None, p)["regime"] == "neutral"

    neutral = pd.DataFrame({"close": [100.0] * 8, "amount": [100.0] * 8})
    assert s._style_on_frame(neutral, p)["regime"] == "neutral"

    momentum = pd.DataFrame(
        {"close": [100 + i for i in range(8)], "amount": [100.0] * 5 + [200.0] * 3}
    )
    out = s._style_on_frame(momentum, p)
    assert out["regime"] in ("momentum", "neutral")
    assert out["momentum_weight"] + out["reversal_weight"] == pytest.approx(1.0)

    reversal = pd.DataFrame(
        {"close": [100 - i for i in range(8)], "amount": [100.0] * 5 + [200.0] * 3}
    )
    out2 = s._style_on_frame(reversal, p)
    assert out2["regime"] in ("reversal", "neutral")

    assert s.detect_style(None, params=p)["regime"] == "neutral"
    df = momentum.copy()
    df["trade_date"] = [f"2026-01-{i + 1:02d}" for i in range(8)]
    assert s.detect_style(df, "2026-01-08", params=p)["regime"] in ("momentum", "neutral")


def test_style_detector_real_amount_series_momentum_and_reversal():
    """真实成交额序列 + 小窗口参数：放量上涨=动量、放量下跌=反转（无需任何桩）。"""
    params = {
        "style_detector": {
            "momentum_threshold": 0.10,
            "reversal_threshold": -0.10,
            "release": 0.0,
            "min_observations": 1,
            "short_window": 3,
            "base_window": 6,
            "price_window": 3,
            "price_band": 0.02,
            "confirm_days": 1,
        }
    }
    n = 10
    days = [f"2026-01-{i + 1:02d}" for i in range(n)]
    amounts = [100.0] * 6 + [200.0] * 4
    up = pd.DataFrame(
        {"trade_date": days, "close": [100.0 + i for i in range(n)], "amount": amounts}
    )
    out = s.detect_style(up, params=params)
    assert out["regime"] == "momentum"
    assert out["volume_gap"] > 0.10

    down = pd.DataFrame(
        {"trade_date": days, "close": [100.0 - i for i in range(n)], "amount": amounts}
    )
    out2 = s.detect_style(down, params=params)
    assert out2["regime"] == "reversal"

    # 没有 amount 列时退回 volume（_amount_series 的兜底分支）
    vol = up.drop(columns=["amount"]).assign(volume=amounts)
    assert s.detect_style(vol, params=params)["regime"] == "momentum"
    # 两列都没有：看作无成交额数据，中性
    bare = up[["trade_date", "close"]]
    assert s.detect_style(bare, params=params)["regime"] == "neutral"
