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


def test_load_strategy_params_reloads_when_file_changes(
    strategy_params, tmp_path, monkeypatch
):
    """长时间运行的 Web 进程在配置被改后必须读到新值（不能永久用启动时缓存）。"""
    target = tmp_path / "params.json"
    payload = json.loads(json.dumps(strategy_params))
    payload["final_score"]["top_k"] = 5
    target.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(sc, "_STRATEGY_PARAMS_PATH", target)
    sc._clear_cache()

    first = sc.load_strategy_params()
    assert first["final_score"]["top_k"] == 5
    assert sc.load_strategy_params() is first  # 文件未变仍命中缓存
    mf = sc.get_market_factors_config()
    assert sc.get_market_factors_config() is mf

    payload["final_score"]["top_k"] = 999
    target.write_text(json.dumps(payload), encoding="utf-8")
    second = sc.load_strategy_params()
    assert second is not first
    assert second["final_score"]["top_k"] == 999
    # 依赖原始配置的派生缓存一并失效
    assert sc.get_market_factors_config() is not mf


def test_market_factors_config(strategy_params):
    mf = sc.get_market_factors_config()
    assert mf["ma_window"] == int(strategy_params["market_factors"]["ma_window"])
    assert mf["trend_band"] == pytest.approx(
        float(strategy_params["market_factors"]["trend_band"])
    )
    # trend_release 已从 strategy_params.json 移除（三色灯不再用该字段），配置派生缺省回落 0.0
    assert mf["trend_release"] == pytest.approx(
        float(strategy_params["market_factors"].get("trend_release", 0.0))
    )
    cached = sc.get_market_factors_config()
    assert cached is mf



def test_layer_factor_list_flat(strategy_params):
    af = strategy_params["active_factors"]
    lst = sc.layer_factor_list(af, "sector")
    assert isinstance(lst, list) and lst and "field" in lst[0]


def test_layer_factor_list_rejects_legacy_nested():
    """旧 momentum/reversal 嵌套结构不再兼容：取不到因子（各层统一扁平 list）。"""
    legacy = {"sector": {"momentum": [{"field": "f_x", "weight": 1.0}]}}
    assert sc.layer_factor_list(legacy, "sector") == []
    assert sc.layer_factor_list({"sector": "bad"}, "sector") == []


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


def test_resolve_active_factors_and_decay(strategy_params):
    base = sc.resolve_active_factors(strategy_params)
    assert "sector" in base
    assert isinstance(base["sector"], list)

    decay_on = json.loads(json.dumps(strategy_params))
    field = decay_on["active_factors"]["sector"][0]["field"]
    decay_on["factor_decay"] = {
        "enabled": True,
        "field_overrides": {field: 0.5},
    }
    raw_w = float(decay_on["active_factors"]["sector"][0]["weight"])
    resolved = sc.resolve_active_factors(decay_on)
    scaled = next(x for x in resolved["sector"] if x["field"] == field)
    assert scaled["_decay_mult"] == pytest.approx(0.5)
    total = sum(float(x["weight"]) for x in resolved["sector"])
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


def test_package_exports():
    import zstock.common as common

    assert callable(common.load_strategy_params)
    assert callable(common.build_runtime_config)
    assert callable(common.resolve_runtime_config)
    assert not hasattr(common, "build_risk_limits")  # 2026-12-12 删除：确认过零调用
    assert common.PreFilters is not None


def test_resolve_decay_field_overrides(strategy_params):
    payload = json.loads(json.dumps(strategy_params))
    field = payload["active_factors"]["sector"][0]["field"]
    payload["factor_decay"] = {
        "enabled": True,
        "field_overrides": {field: 0.2},
    }
    resolved = sc.resolve_active_factors(payload)
    assert any(x.get("_decay_mult") == 0.2 for x in resolved["sector"])
    payload["factor_decay"] = {"enabled": True, "field_overrides": {}}
    same = sc.resolve_active_factors(payload)
    assert "sector" in same


def test_derived_configs_pick_up_param_file_change(tmp_path, monkeypatch, strategy_params):
    """P2-10 回归：改 strategy_params.json 的 style_detector / market_factors 段后，
    下一次 get_*_config 必须拿到新值（不需要重启进程，也不靠手工 _clear_cache）。"""
    import os

    path = tmp_path / "params.json"
    payload = json.loads(json.dumps(strategy_params))
    payload["style_detector"] = {"short_window": 20, "base_window": 120}
    payload["market_factors"] = {"ma_window": 120}
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(sc, "_STRATEGY_PARAMS_PATH", path)
    sc._clear_cache()

    assert sc.get_style_detector_config()["short_window"] == 20
    assert sc.get_style_detector_config()["base_window"] == 120
    assert sc.get_market_factors_config()["ma_window"] == 120

    payload["style_detector"] = {"short_window": 55, "base_window": 99}
    payload["market_factors"]["ma_window"] = 60
    path.write_text(json.dumps(payload), encoding="utf-8")
    # 文件系统 mtime 精度可能只有 1s：显式推后 mtime，确保签名变化可被观测
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))

    assert sc.get_style_detector_config()["short_window"] == 55
    assert sc.get_style_detector_config()["base_window"] == 99
    assert sc.get_market_factors_config()["ma_window"] == 60
