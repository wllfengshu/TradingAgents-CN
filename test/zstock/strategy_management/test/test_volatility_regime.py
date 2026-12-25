from zstock.strategy_management.market_book import (
    VOL_REGIME_HIGH,
    VOL_REGIME_LOW,
    VOL_REGIME_NORMAL,
    classify_volatility_regime,
    resolve_volatility_brake,
    risk_scale_for_volatility_regime,
)


def test_classify_three_tiers():
    assert classify_volatility_regime(0.49, low_max=0.5, high_min=0.7) == VOL_REGIME_LOW
    assert classify_volatility_regime(0.5, low_max=0.5, high_min=0.7) == VOL_REGIME_NORMAL
    assert classify_volatility_regime(0.69, low_max=0.5, high_min=0.7) == VOL_REGIME_NORMAL
    assert classify_volatility_regime(0.7, low_max=0.5, high_min=0.7) == VOL_REGIME_HIGH


def test_risk_scale_three_tiers():
    brake = {
        "low_regime_scale": 1.0,
        "normal_regime_scale": 0.8,
        "high_regime_scale": 0.5,
    }
    assert risk_scale_for_volatility_regime(VOL_REGIME_LOW, brake) == 1.0
    assert risk_scale_for_volatility_regime(VOL_REGIME_NORMAL, brake) == 0.8
    assert risk_scale_for_volatility_regime(VOL_REGIME_HIGH, brake) == 0.5


def test_resolve_disabled_is_normal_full():
    scale, regime = resolve_volatility_brake([100.0] * 300, {"enabled": False})
    assert scale == 1.0
    assert regime == VOL_REGIME_NORMAL
