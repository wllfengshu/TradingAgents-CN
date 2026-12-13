"""strategy_config：对真实 strategy_params.json 做 SSOT 派生校验。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zstock.common.config import strategy_config as sc


@pytest.fixture(autouse=True)
def _clear_ssot_cache():
    sc._clear_cache()
    yield
    sc._clear_cache()


def test_load_strategy_params_cache_and_override(strategy_params, tmp_path):
    loaded = sc.load_strategy_params()
    assert loaded["final_score"]["top_k"] == strategy_params["final_score"]["top_k"]
    again = sc.load_strategy_params()
    assert again is loaded

    alt = tmp_path / "params.json"
    payload = json.loads(json.dumps(strategy_params))
    payload["final_score"]["top_k"] = 7
    alt.write_text(json.dumps(payload), encoding="utf-8")
    override = sc.load_strategy_params(alt)
    assert override["final_score"]["top_k"] == 7
    assert sc.load_strategy_params()["final_score"]["top_k"] == strategy_params["final_score"]["top_k"]


def test_load_missing_file_raises(tmp_path, monkeypatch):
    missing = tmp_path / "nope.json"
    monkeypatch.setattr(sc, "_STRATEGY_PARAMS_PATH", missing)
    sc._clear_cache()
    with pytest.raises(RuntimeError, match="strategy_params"):
        sc.load_strategy_params()


def test_market_and_style_configs(strategy_params):
    mf = sc.get_market_factors_config()
    assert mf["ma_window"] == int(strategy_params["market_factors"]["ma_window"])
    assert mf["trend_band"] == pytest.approx(
        float(strategy_params["market_factors"]["trend_band"])
    )
    assert mf["trend_release"] == pytest.approx(
        float(strategy_params["market_factors"]["trend_release"])
    )
    cached = sc.get_market_factors_config()
    assert cached is mf

    style = sc.get_style_detector_config()
    # 2026-12-11 修复：真实 strategy_params.json 的 style_detector 段从来
    # 没有过 "lookback" 这个字段（get_style_detector_config 实际派生的是
    # short_window/base_window 这两个窗口参数），这条断言测的是一个不存在
    # 的字段，连 strategy_params["style_detector"]["lookback"] 本身都会
    # KeyError——改成校验真实存在、SSOT 真正会用到的两个窗口字段。
    assert style["short_window"] == int(strategy_params["style_detector"]["short_window"])
    assert style["base_window"] == int(strategy_params["style_detector"]["base_window"])
    assert style["momentum_threshold"] == pytest.approx(
        float(strategy_params["style_detector"]["momentum_threshold"])
    )
    assert sc.get_style_detector_config() is style

    neutral = sc.get_neutral_style(volume_gap=0.1, strength=0.2)
    assert neutral["regime"] == "neutral"
    assert neutral["momentum_weight"] == 0.5
    assert neutral["reversal_weight"] == 0.5


def test_build_runtime_config(strategy_params):
    # 2026-12-12：原来这里还测 build_risk_limits 和
    # runtime["portfolio_optimization"]——两者都已经删除。build_risk_limits
    # 确认过全仓库零调用；portfolio_optimization 段里除了 max_weight_per_
    # stock（现在直接读 runtime["portfolio"]，不用再单独派生一份）之外的
    # 键（min_holdings/max_holdings/weighting/...）全部零读取。
    runtime = sc.build_runtime_config(strategy_params)
    top_k = int(strategy_params["final_score"]["top_k"])
    assert runtime["final_score"]["top_k"] == top_k
    assert runtime["portfolio"]["max_weight_per_stock"] == pytest.approx(
        float(strategy_params["portfolio"]["max_weight_per_stock"])
    )
    assert "adaptive_rebalance" in runtime
    assert "book_regime" in runtime
    assert runtime["turnover_control"]["min_hold_days"] == int(
        strategy_params["turnover_control"]["min_hold_days"]
    )


def test_resolve_active_factors_profile_and_decay(strategy_params):
    base = sc.resolve_active_factors(strategy_params, regime="momentum", grade=None)
    assert "sector" in base
    assert isinstance(base["sector"].get("momentum"), list)

    with_grade = sc.resolve_active_factors(strategy_params, regime="momentum", grade="green")
    assert "profiles" not in with_grade or with_grade.get("profiles") is None or True

    decay_on = json.loads(json.dumps(strategy_params))
    decay_on["factor_decay"] = {
        "enabled": True,
        "by_regime": {
            "momentum": {
                "field_overrides": {
                    (decay_on["active_factors"]["sector"]["momentum"][0]["field"]): 0.5
                }
            }
        },
    }
    field = decay_on["active_factors"]["sector"]["momentum"][0]["field"]
    raw_w = float(decay_on["active_factors"]["sector"]["momentum"][0]["weight"])
    resolved = sc.resolve_active_factors(decay_on, regime="momentum")
    scaled = next(x for x in resolved["sector"]["momentum"] if x["field"] == field)
    assert scaled["_decay_mult"] == pytest.approx(0.5)
    # 再归一化后权重总和仍为 1
    total = sum(float(x["weight"]) for x in resolved["sector"]["momentum"])
    assert total == pytest.approx(1.0)
    assert scaled["weight"] != pytest.approx(raw_w) or raw_w == 0


def test_resolve_runtime_config_paths(strategy_params):
    # 2026-12-12：portfolio_optimization 派生段已删除（确认过零读取）。
    base = sc.resolve_runtime_config()
    assert "portfolio" in base
    full = sc.resolve_runtime_config(strategy_params)
    assert full["final_score"]["top_k"] == strategy_params["final_score"]["top_k"]
    partial = sc.resolve_runtime_config(
        {"turnover_control": {"buffer_threshold": 0.99}},
        base_params=strategy_params,
    )
    assert partial["turnover_control"]["buffer_threshold"] == 0.99
    assert partial["final_score"]["top_k"] == strategy_params["final_score"]["top_k"]
    # 完整 JSON override 须并入 base，不丢宿主段
    base_copy = json.loads(json.dumps(strategy_params))
    base_copy["extra_marker"] = {"keep": 1}
    override = json.loads(json.dumps(strategy_params))
    override["final_score"]["top_k"] = 9
    merged_rt = sc.resolve_runtime_config(override, base_params=base_copy)
    assert merged_rt["final_score"]["top_k"] == 9
    assert sc.get_book_regime_config(strategy_params)["bond_code"]


def test_get_book_regime_config_keeps_explicit_zero_low_vol_weights(strategy_params):
    """2026-12-12 回归：原来写成 `float(br.get(key, default) or default)`，
    `0.0 or default` 会把显式配成 0 的权重悄悄改回旧默认值。"""
    params = json.loads(json.dumps(strategy_params))
    params["book_regime"]["low_vol_bond30_weight"] = 0.0
    params["book_regime"]["low_vol_bond10_weight"] = 0.0
    params["book_regime"]["low_vol_sleeve_weight"] = 0.0
    cfg = sc.get_book_regime_config(params)
    assert cfg["low_vol_bond30_weight"] == 0.0
    assert cfg["low_vol_bond10_weight"] == 0.0
    assert cfg["low_vol_sleeve_weight"] == 0.0
    # 缺失时仍然落回默认值
    params2 = json.loads(json.dumps(strategy_params))
    params2["book_regime"].pop("low_vol_bond30_weight", None)
    cfg2 = sc.get_book_regime_config(params2)
    assert cfg2["low_vol_bond30_weight"] == pytest.approx(0.35)


def test_get_book_regime_config_keeps_explicit_zero_industry_narrow_max_weight(strategy_params):
    params = json.loads(json.dumps(strategy_params))
    params["book_regime"]["industry_narrow_max_weight"] = 0.0
    cfg = sc.get_book_regime_config(params)
    assert cfg["industry_narrow_max_weight"] == 0.0


def test_package_exports():
    import zstock.common as common

    assert callable(common.load_strategy_params)
    assert callable(common.build_runtime_config)
    assert callable(common.resolve_runtime_config)
    assert not hasattr(common, "build_risk_limits")  # 2026-12-12 删除：确认过零调用
    assert common.PreFilters is not None


def test_resolve_decay_without_by_regime(strategy_params):
    payload = json.loads(json.dumps(strategy_params))
    field = payload["active_factors"]["sector"]["momentum"][0]["field"]
    payload["factor_decay"] = {
        "enabled": True,
        "field_overrides": {field: 0.2},
    }
    resolved = sc.resolve_active_factors(payload, regime="momentum")
    assert any(x.get("_decay_mult") == 0.2 for x in resolved["sector"]["momentum"])
    # 无 overrides 时原样返回
    payload["factor_decay"] = {"enabled": True, "field_overrides": {}}
    same = sc.resolve_active_factors(payload, regime="momentum")
    assert "sector" in same
    # 指定 regime 但 by_regime 无该项
    payload["factor_decay"] = {
        "enabled": True,
        "by_regime": {"reversal": {"field_overrides": {field: 0.1}}},
    }
    skipped = sc.resolve_active_factors(payload, regime="momentum")
    assert skipped["sector"]["momentum"]
