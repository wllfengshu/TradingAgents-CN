import random

from zstock.strategy_management.market_book import (
    VOL_REGIME_HIGH,
    resolve_volatility_brake,
    vol_percentile,
)


def _quiet_then_volatile(n_quiet: int = 270, n_volatile: int = 30) -> list[float]:
    random.seed(42)
    closes = [100.0]
    for i in range(n_quiet + n_volatile):
        shock = random.gauss(0, 0.005) if i < n_quiet else random.gauss(0, 0.05)
        closes.append(closes[-1] * (1 + shock))
    return closes


def _instant_regime(closes: list[float], brake: dict) -> str:
    from zstock.strategy_management.market_book import (
        classify_volatility_regime,
        volatility_regime_thresholds,
    )

    pct = vol_percentile(
        closes,
        vol_window=int(brake.get("vol_window", 20)),
        lookback=int(brake.get("lookback_days", 252)),
    )
    low_max, high_min = volatility_regime_thresholds(brake)
    return classify_volatility_regime(float(pct), low_max=low_max, high_min=high_min)


def test_confirm_delays_regime_vs_instant():
    closes = _quiet_then_volatile(n_quiet=290, n_volatile=4)
    base = {
        "enabled": True,
        "vol_window": 20,
        "lookback_days": 252,
        "regime_low_max": 0.5,
        "regime_high_min": 0.7,
        "high_regime_scale": 0.5,
    }
    assert _instant_regime(closes, base) == VOL_REGIME_HIGH

    _, confirmed_fast = resolve_volatility_brake(closes, {**base, "confirm_days": 1})
    _, confirmed_slow = resolve_volatility_brake(closes, {**base, "confirm_days": 5})
    assert confirmed_fast == VOL_REGIME_HIGH
    assert confirmed_slow != VOL_REGIME_HIGH


def test_confirm_five_days_switches_after_spike():
    closes = _quiet_then_volatile(n_quiet=290, n_volatile=5)
    brake = {
        "enabled": True,
        "vol_window": 20,
        "lookback_days": 252,
        "regime_low_max": 0.5,
        "regime_high_min": 0.7,
        "confirm_days": 5,
    }
    _, regime = resolve_volatility_brake(closes, brake)
    assert regime == VOL_REGIME_HIGH
