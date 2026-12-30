"""sentiment：红黄绿灯的离线单测。"""

from __future__ import annotations

import pandas as pd
import pytest

from zstock.strategy_management import sentiment as s
from zstock.strategy_management.market_book import apply_confirm_days


def _params(**overrides):
    mf = {
        "ma_window": 3,
        "trend_band": 0.03,
        "trend_band_green": 0.01,
    }
    return {"market_factors": mf, **overrides}


@pytest.mark.parametrize(
    "mf,expected",
    [
        ({"trend_band": -1}, (0.0, 0.03)),  # red<=0 兜底 0.03，green<0 归零
        ({"trend_band": 0.04, "trend_band_green": -0.5}, (0.0, 0.04)),
        ({"trend_band": 0.02, "trend_band_green": 0.005}, (0.005, 0.02)),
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
    assert apply_confirm_days(state, desired, count, confirm) == expected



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


def test_score_market_from_gap():
    p = _params()
    assert s.score_market_from_gap(0.02, params=p)["market_risk_level"] == "green"
    assert s.score_market_from_gap(-0.04, params=p)["market_risk_level"] == "red"


def test_score_market_from_closes_insufficient_and_series():
    p = _params()
    assert s.score_market_from_closes([1, 2], params=p)["detail"]["reason"] == "data_insufficient"
    closes = [100, 100, 100, 100, 103, 106, 109]
    out = s.score_market_from_closes(closes, params=p)
    assert out["market_risk_level"] == "green"
    mixed = [100, None, "bad", -1, float("nan"), 100, 100, 95, 90, 85]
    assert s.score_market_from_closes(mixed, params=p)["market_risk_level"] in ("red", "yellow", "green")

    docs = [
        {"trade_date": "2026-01-01", "trend_gap": -0.05},
        {"trade_date": "2026-01-02", "trend_gap": "bad"},
        {"trade_date": "2026-01-03", "trend_gap": -0.05},
    ]
    out2 = s.score_market_from_doc_series(docs, params=p)
    assert out2["market_risk_level"] == "red"
    assert s.score_market_from_doc_series([], params=p)["data_missing"] is True
    assert s.score_market_from_doc_series([{"trend_gap": None}], params=p)["data_missing"] is True


def test_score_market_sentiment_fallback_when_raw_missing(monkeypatch):
    from zstock.factor_management import factors_market as fm

    monkeypatch.setattr(fm.MarketFactors, "compute_market_raw", lambda *a, **k: {"reason": "no_data"})
    out = s.score_market_sentiment(pd.DataFrame(), params=_params())
    assert out["detail"] == {"reason": "no_data"}
    assert out["market_risk_level"] == "yellow"


def test_light_depends_only_on_the_latest_gap():
    """灯色只看当日距离：前面走势不同，最后一个窗口相同，灯色就相同。"""
    p = _params()
    tail = [100.0, 100.0, 102.5]
    a = s.score_market_from_closes([150.0, 60.0, *tail], params=p)
    b = s.score_market_from_closes([90.0, 95.0, *tail], params=p)
    assert a["market_risk_level"] == b["market_risk_level"] == "green"
    assert a["trend_gap"] == pytest.approx(b["trend_gap"])
