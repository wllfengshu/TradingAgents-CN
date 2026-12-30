"""2026-12-10：波动率刹车——灯色只看趋势，没有波动率输入，价格还在均线上方
（绿灯满仓预算）时无法对异常放大的波动率提前降仓，只能等回撤刹车这个滞后
信号。新增独立的波动率刹车（沪深300近N日年化波动相对自己历史的分位）。
"""

from __future__ import annotations

import random

import pytest

from zstock.strategy_management.market_book import resolve_volatility_brake, vol_percentile


def _quiet_then_volatile_series(n_quiet: int = 270, n_volatile: int = 30) -> list[float]:
    random.seed(42)
    closes = [100.0]
    for i in range(n_quiet + n_volatile):
        shock = random.gauss(0, 0.005) if i < n_quiet else random.gauss(0, 0.05)
        closes.append(closes[-1] * (1 + shock))
    return closes


def test_vol_percentile_ranks_recent_spike_near_top():
    closes = _quiet_then_volatile_series()
    p = vol_percentile(closes, vol_window=20, lookback=252)
    assert p is not None
    assert p > 0.85  # 刚经历高波动期，分位应该接近顶部


def test_vol_percentile_ranks_quiet_period_low():
    closes = _quiet_then_volatile_series(n_quiet=300, n_volatile=0)
    p = vol_percentile(closes, vol_window=20, lookback=252)
    assert p is not None
    assert p < 0.6  # 一直很安静，分位不该靠近顶部


def test_vol_percentile_returns_none_when_history_insufficient():
    assert vol_percentile([100.0] * 15, vol_window=20, lookback=252) is None
    assert vol_percentile([], vol_window=20, lookback=252) is None


def test_production_brake_is_on_and_quiet_market_is_not_high_vol(strategy_params):
    brake = strategy_params["book_regime"]["volatility_brake"]
    assert brake["enabled"] is True
    scale, regime = resolve_volatility_brake(_quiet_then_volatile_series(300, 0), brake)
    assert regime != "high" and scale > 0.5


def test_spike_scales_down():
    scale, regime = resolve_volatility_brake(_quiet_then_volatile_series(), {"enabled": True})
    assert (scale, regime) == (0.5, "high")


@pytest.mark.parametrize("closes", [None, [], [100.0] * 5])
def test_missing_history_counts_as_high_vol(closes):
    assert resolve_volatility_brake(closes, {"enabled": True}) == (0.5, "high")


def test_disabled_brake_is_neutral():
    assert resolve_volatility_brake(None, {"enabled": False}) == (1.0, "normal")
