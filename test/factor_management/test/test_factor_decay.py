"""因子衰减与 active_factors（strategy_config.resolve_active_factors）。"""

import copy

from zstock.common.config.strategy_config import resolve_active_factors


def test_apply_decay_field_override(strategy_params):
    cfg = copy.deepcopy(strategy_params)
    dragon_field = next(
        x["field"] for x in cfg["active_factors"]["dragon"] if "field" in x
    )
    cfg["factor_decay"] = {
        "enabled": True,
        "field_overrides": {dragon_field: 0.35},
    }
    scaled = resolve_active_factors(cfg)
    dragon = scaled["dragon"]
    hit = next(x for x in dragon if x["field"] == dragon_field)
    raw = next(x for x in cfg["active_factors"]["dragon"] if x["field"] == dragon_field)
    assert hit["_decay_mult"] == 0.35
    assert abs(sum(float(x["weight"]) for x in dragon) - 1.0) < 1e-8
    assert hit["weight"] < float(raw["weight"])


def test_decay_disabled_returns_deepcopy(strategy_params):
    cfg = dict(strategy_params)
    cfg["factor_decay"] = {"enabled": False}
    out = resolve_active_factors(cfg)
    assert out["sector"] == strategy_params["active_factors"]["sector"]
    assert out is not strategy_params["active_factors"]
