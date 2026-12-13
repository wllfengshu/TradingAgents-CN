"""边际贡献/灯控基准对比脚本的纯函数部分：不碰数据库，只验证算法本身。"""

from types import SimpleNamespace

import pandas as pd
import pytest

from zstock.strategy_management.script.marginal_contribution import (
    _Patcher,
    _apply_variant,
    _constant_combine,
    _pack,
    _simple_ma_grade,
    _sleeve_avg_weights,
    _BASE_BRAKES,
    _NO_BRAKES,
)


def test_simple_ma_grade_needs_enough_history():
    assert _simple_ma_grade([1.0] * 100, window=200) is None
    assert _simple_ma_grade(None) is None
    assert _simple_ma_grade([], window=200) is None


def test_simple_ma_grade_above_and_below_ma():
    flat = [10.0] * 199
    above = flat + [11.0]  # 最新收盘高于过去200天均值
    below = flat + [9.0]
    assert _simple_ma_grade(above, window=200) == "green"
    assert _simple_ma_grade(below, window=200) == "red"


def test_constant_combine_scales_combined_risk_to_target():
    from zstock.common.book_codes import INDUSTRY_ETFS

    etf_code = INDUSTRY_ETFS[0]
    combine = _constant_combine(0.70)
    stocks = {"600000": 0.1, "600001": 0.1}
    industry = {etf_code: 0.2}
    low_vol = {"511260": 0.5, "511090": 0.5}
    out = combine("red", stocks, industry, low_vol)  # grade 被忽略，不会清仓
    risk_total = out.get("600000", 0) + out.get("600001", 0) + out.get(etf_code, 0)
    assert risk_total == pytest.approx(0.70, abs=1e-9)
    assert sum(out.values()) == pytest.approx(1.0, abs=1e-9)
    # 原始股票权重相等，缩放后比例仍然相等
    assert out["600000"] == pytest.approx(out["600001"])


def test_constant_combine_no_risk_signal_fills_all_lowvol():
    combine = _constant_combine(0.70)
    out = combine("green", {}, {}, {"511260": 1.0})
    assert out == pytest.approx({"511260": 1.0})


def test_patcher_restores_original_values():
    class Obj:
        attr = "original"

    patcher = _Patcher()
    patcher.patch(Obj, "attr", "patched")
    assert Obj.attr == "patched"
    patcher.restore()
    assert Obj.attr == "original"


def test_apply_variant_unknown_raises():
    with pytest.raises(ValueError):
        _apply_variant(_Patcher(), "not_a_real_variant")


def test_apply_variant_returns_explicit_full_override_each_time():
    """每个变体都要返回完整、自解释的覆盖字典，不能靠"不写等于默认值"——
    constant_70_30 关掉两个刹车，其余变体都显式写出生产默认值。"""
    for variant in ("baseline", "no_stock", "no_etf", "no_lowvol", "simple_ma_timing"):
        patcher = _Patcher()
        try:
            override = _apply_variant(patcher, variant)
        finally:
            patcher.restore()
        assert override == _BASE_BRAKES

    patcher = _Patcher()
    try:
        override = _apply_variant(patcher, "constant_70_30")
    finally:
        patcher.restore()
    assert override == _NO_BRAKES


def test_sleeve_avg_weights_and_pack():
    holdings_log = [
        {"holdings": [{"code": "600000", "weight": 0.2}, {"code": "511260", "weight": 0.8}]},
    ]
    result = SimpleNamespace(
        metrics={
            "total_return": 0.1, "annualized_return": 0.05, "annualized_vol": 0.1,
            "sharpe": 0.5, "max_drawdown": -0.2, "avg_turnover": 0.05,
            "total_cost": 0.01, "win_rate": 0.55,
        },
        daily_returns=pd.Series([0.01, -0.01]),
        holdings_log=holdings_log,
    )
    packed = _pack("baseline", result)
    assert packed["variant"] == "baseline"
    assert packed["days"] == 2
    assert packed["avg_weight"]["stock"] == pytest.approx(0.2)
    assert packed["avg_weight"]["lowvol"] == pytest.approx(0.8)
    assert packed["avg_weight"]["etf"] == pytest.approx(0.0)


def test_sleeve_avg_weights_empty_log():
    assert _sleeve_avg_weights([]) == {"stock": 0.0, "etf": 0.0, "lowvol": 0.0}
