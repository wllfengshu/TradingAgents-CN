"""M1 灯：收盘相对 120 日均线。风格分类仍在本文件后半。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from zstock.strategy_management.sentiment import (
    detect_style,
    score_market_from_closes,
    score_market_from_doc,
    score_market_from_gap,
    score_market_sentiment,
)
from test.factor_management.test.conftest import make_ohlcv


def _rising(n: int = 160, step: float = 1.0) -> pd.DataFrame:
    close = 100.0 + step * np.arange(n, dtype=float)
    return make_ohlcv(n, close=close, volume=1_000_000.0)


def test_insufficient_bars_is_neutral():
    short = make_ohlcv(11, close=100.0)
    out = score_market_sentiment(short, index_name="沪深300")
    assert out["market_risk_level"] == "yellow"
    assert out["market_composite_score"] == 50.0
    assert out["allow_new_open"] is True
    # 2026-12-12 起 position_scale_factor 固定为 1.0（market_factors.scale_*
    # 已删除，这个字段从不参与仓位合成，只是历史诊断字段）。
    assert out["position_scale_factor"] == 1.0
    assert out["detail"]["reason"] == "data_insufficient"


def test_missing_close_is_neutral():
    df = _rising().drop(columns=["close"])
    out = score_market_sentiment(df)
    assert out["market_risk_level"] == "yellow"
    assert out["detail"]["reason"] == "missing_col_close"


def test_trend_gap_matches_close_over_ma120():
    df = _rising()
    close = df["close"].to_numpy()
    expected = float(close[-1] / close[-120:].mean() - 1.0)
    out = score_market_sentiment(df)
    assert out["detail"]["trend_gap"] == pytest.approx(expected)
    assert out["trend_gap"] == pytest.approx(expected)
    assert expected > 0.03
    assert out["market_risk_level"] == "green"
    assert out["position_scale_factor"] == 1.0
    assert out["allow_new_open"] is True


def test_flat_market_is_yellow():
    df = make_ohlcv(160, close=100.0, volume=1_000_000.0)
    out = score_market_sentiment(df)
    assert out["trend_gap"] == pytest.approx(0.0)
    assert out["market_risk_level"] == "yellow"
    assert out["market_composite_score"] == pytest.approx(50.0)
    assert out["position_scale_factor"] == 1.0


def test_decline_is_red():
    close = 200.0 - np.arange(160, dtype=float)
    df = make_ohlcv(160, close=close, volume=1_000_000.0)
    out = score_market_sentiment(df)
    assert out["trend_gap"] < -0.03
    assert out["market_risk_level"] == "red"
    assert out["allow_new_open"] is False
    assert out["position_scale_factor"] == 1.0


def test_gap_band_edges():
    assert score_market_from_gap(0.01)["market_risk_level"] == "green"
    assert score_market_from_gap(0.0)["market_risk_level"] == "yellow"
    assert score_market_from_gap(-0.03)["market_risk_level"] == "red"
    assert score_market_from_gap(-0.029)["market_risk_level"] == "yellow"
    nan = score_market_from_gap(float("nan"))
    assert nan["market_risk_level"] == "yellow"
    assert nan["data_missing"] is False


def test_score_from_closes_uses_last_window():
    closes = [100.0] * 119 + [103.0]
    out = score_market_from_closes(closes)
    ma = (100.0 * 119 + 103.0) / 120.0
    assert out["trend_gap"] == pytest.approx(103.0 / ma - 1.0)
    short = score_market_from_closes([100.0] * 10)
    assert short["market_risk_level"] == "yellow"
    assert short["detail"]["reason"] == "data_insufficient"


def test_score_from_doc_matches_gap():
    live = score_market_from_gap(0.05)
    doc = score_market_from_doc({"trend_gap": 0.05})
    assert doc["market_risk_level"] == live["market_risk_level"]
    assert doc["market_composite_score"] == pytest.approx(live["market_composite_score"])
    missing = score_market_from_doc({})
    assert missing["data_missing"] is True
    assert missing["market_risk_level"] == "yellow"


def test_replay_from_detail_matches_live():
    df = _rising(step=0.2)
    live = score_market_sentiment(df)
    replay = score_market_from_gap(float(live["detail"]["trend_gap"]))
    assert replay["market_risk_level"] == live["market_risk_level"]
    assert replay["market_composite_score"] == pytest.approx(live["market_composite_score"])


FAST = {
    "market_factors": {
        "ma_window": 120,
        "trend_band": 0.03,
        "trend_band_green": 0.0,
        "trend_release": 0.0,
        "confirm_days": 1,
    }
}


def test_light_holds_until_price_returns_to_average():
    # 站上均线就亮绿灯。下一天仍在均线上方，灯保持。
    up = [100.0] * 119 + [101.0]
    assert score_market_from_closes(up, params=FAST)["market_risk_level"] == "green"
    held = score_market_from_closes(up + [101.5], params=FAST)
    assert held["trend_gap"] < 0.03
    assert held["market_risk_level"] == "green"
    # 回到均线下方，绿灯灭，还没到 -3%，是黄灯。
    back = score_market_from_closes(up + [101.5, 99.0], params=FAST)
    assert back["trend_gap"] < 0
    assert back["market_risk_level"] == "yellow"

    down = [100.0] * 119 + [96.0]
    assert score_market_from_closes(down, params=FAST)["market_risk_level"] == "red"
    held_red = score_market_from_closes(down + [99.0], params=FAST)
    assert held_red["trend_gap"] < 0
    assert held_red["trend_gap"] > -0.03
    assert held_red["market_risk_level"] == "red"
    released = score_market_from_closes(down + [99.0, 102.0], params=FAST)
    assert released["trend_gap"] > 0
    assert released["market_risk_level"] == "green"


def test_light_waits_five_days_before_changing():
    one = [100.0] * 119 + [101.0]
    assert score_market_from_closes(one)["market_risk_level"] == "yellow"
    five = [100.0] * 119 + [101.0] * 5
    assert score_market_from_closes(five)["market_risk_level"] == "green"


def test_days_below_the_average_add_up_across_yellow_and_red():
    # 先站上均线并确认成绿灯，再连续收在均线下方。黄灯档和红灯档交替，天数仍累加。
    green = [100.0] * 119 + [101.0] * 5
    assert score_market_from_closes(green)["market_risk_level"] == "green"
    four = score_market_from_closes(green + [99.0, 99.0, 96.0, 96.0])
    assert four["market_risk_level"] == "green"
    # 第 5 天只低于均线、还没到 −3%，落成黄灯。
    fifth_yellow = score_market_from_closes(green + [99.0, 99.0, 96.0, 96.0, 99.0])
    assert fifth_yellow["trend_gap"] < 0
    assert fifth_yellow["trend_gap"] > -0.03
    assert fifth_yellow["market_risk_level"] == "yellow"
    # 第 5 天已经低于 −3%，落成红灯。
    fifth_red = score_market_from_closes(green + [99.0, 99.0, 96.0, 96.0, 96.0])
    assert fifth_red["trend_gap"] <= -0.03
    assert fifth_red["market_risk_level"] == "red"
    # 中间站回均线上方，天数清零，之后不满 5 天仍是绿灯。
    reset = score_market_from_closes(green + [99.0, 99.0, 101.0, 99.0, 99.0, 99.0, 99.0])
    assert reset["market_risk_level"] == "green"


def test_detect_style_empty_and_missing_close_are_neutral():
    empty = detect_style(None)
    assert empty["regime"] == "neutral"
    assert empty["momentum_weight"] == 0.5
    assert empty["reversal_weight"] == 0.5
    no_close = detect_style(pd.DataFrame({"open": [1.0, 2.0]}))
    assert no_close["regime"] == "neutral"


RAW = {
    "style_detector": {
        "momentum_threshold": 0.1,
        "reversal_threshold": -0.1,
        "release": 0.0,
        "short_window": 20,
        "base_window": 120,
        "price_window": 20,
        "price_band": 0.02,
    }
}


def _style_frame(n, close, amount):
    return make_ohlcv(n, close=close, amount=amount)


def test_heavy_volume_and_rising_price_is_momentum():
    n = 140
    close = np.linspace(100.0, 120.0, n)
    amount = np.full(n, 1_000_000.0)
    amount[-20:] = 1_400_000.0
    out = detect_style(_style_frame(n, close, amount), params=RAW)
    assert out["regime"] == "momentum"


def test_heavy_volume_and_falling_price_is_reversal():
    n = 140
    close = np.linspace(120.0, 100.0, n)
    amount = np.full(n, 1_000_000.0)
    amount[-20:] = 1_400_000.0
    out = detect_style(_style_frame(n, close, amount), params=RAW)
    assert out["regime"] == "reversal"


def test_quiet_rise_is_neutral_not_reversal():
    n = 140
    close = np.linspace(100.0, 120.0, n)
    amount = np.full(n, 1_000_000.0)
    amount[-20:] = 700_000.0
    out = detect_style(_style_frame(n, close, amount), params=RAW)
    assert out["regime"] == "neutral"


def test_two_day_spike_does_not_change_style():
    n = 140
    close = np.linspace(100.0, 110.0, n)
    amount = np.full(n, 1_000_000.0)
    amount[-2:] = 3_000_000.0
    out = detect_style(_style_frame(n, close, amount), params=RAW)
    assert out["regime"] == "neutral"
    from zstock.strategy_management.sentiment import _hold_style

    assert _hold_style("momentum", 0.05, 0.03, 0.1, -0.1, 0.0, 0.02) == "momentum"
    assert _hold_style("momentum", -0.01, 0.03, 0.1, -0.1, 0.0, 0.02) == "neutral"
    assert _hold_style("neutral", 0.15, -0.03, 0.1, -0.1, 0.0, 0.02) == "reversal"
    assert _hold_style("reversal", -0.2, 0.03, 0.1, -0.1, 0.0, 0.02) == "neutral"


def test_calculate_market_sentiment_on_hs300(hs300_ohlcv):
    asof = hs300_ohlcv[hs300_ohlcv["trade_date"] <= "2024-01-02"]
    out = score_market_sentiment(
        asof, index_name="沪深300", trade_date="2024-01-02"
    )
    if len(asof) < 120:
        assert out["market_risk_level"] == "yellow"
        assert "reason" in out["detail"]
        return
    assert out["market_risk_level"] in {"green", "yellow", "red"}
    assert 0.0 <= out["market_composite_score"] <= 100.0
    assert out["position_scale_factor"] == 1.0
    assert out["allow_new_open"] == (out["market_risk_level"] != "red")


def test_detect_on_hs300_around_jan2024(hs300_ohlcv):
    out = detect_style(hs300_ohlcv, trade_date="2024-01-02")
    assert out["regime"] in {"momentum", "reversal", "neutral"}
    assert 0.0 <= out["strength"] <= 1.0
    assert abs(out["momentum_weight"] + out["reversal_weight"] - 1.0) < 1e-9
