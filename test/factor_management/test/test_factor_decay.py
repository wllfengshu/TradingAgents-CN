"""因子衰减与 active_factors profiles（strategy_config.resolve_active_factors）。"""

from zstock.common.config.strategy_config import resolve_active_factors


def test_apply_decay_reversal_override(strategy_params):
    import copy

    cfg = copy.deepcopy(strategy_params)
    cfg["factor_decay"] = {
        "enabled": True,
        "by_regime": {
            "reversal": {"field_overrides": {"f31b_rps_percentile": 0.35}}
        },
    }
    scaled = resolve_active_factors(cfg, "reversal")
    dragon = scaled["dragon"]["reversal"]
    f31 = next(x for x in dragon if x["field"] == "f31b_rps_percentile")
    raw = next(
        x for x in cfg["active_factors"]["dragon"]["reversal"]
        if x["field"] == "f31b_rps_percentile"
    )
    assert f31["_decay_mult"] == 0.35
    assert abs(sum(float(x["weight"]) for x in dragon) - 1.0) < 1e-8
    assert f31["weight"] < float(raw["weight"])


def test_green_stock_factors_stay_on_momentum(strategy_params):
    from zstock.common.config.strategy_config import factor_regime_for_grade

    assert factor_regime_for_grade("reversal", "green") == "reversal"
    assert factor_regime_for_grade("neutral", "yellow") == "neutral"
    out = resolve_active_factors(strategy_params, "momentum", "green")
    fields = {x["field"] for x in out["dragon"]["momentum"]}
    base = {x["field"] for x in strategy_params["active_factors"]["dragon"]["momentum"]}
    assert fields == base
    assert "f31b_rps_percentile" in fields
    sector = out["sector"]["momentum"]
    rps = next(x for x in sector if x["field"] == "f21_rps_20d")
    assert rps["polarity"] == "positive"
    assert abs(sum(float(x["weight"]) for x in sector) - 1.0) < 1e-8
    unchanged = resolve_active_factors(strategy_params, "momentum", "yellow")
    assert unchanged is strategy_params["active_factors"]


def test_decay_disabled_passthrough(strategy_params):
    cfg = dict(strategy_params)
    cfg["factor_decay"] = {"enabled": False}
    out = resolve_active_factors(cfg, "reversal")
    assert out is cfg["active_factors"]
