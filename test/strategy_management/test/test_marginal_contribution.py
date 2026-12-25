"""边际贡献/灯控基准对比脚本的纯函数部分：不碰数据库，只验证算法本身。"""

import json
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


@pytest.mark.asyncio
async def test_apply_variant_patched_callables_execute():
    """各变体打上的补丁函数被真实调用，验证 no_* / constant / simple_ma 语义。"""
    import zstock.strategy_management.sleeve_combine as sleeve_combine
    from zstock.strategy_management.pipeline import StrategyPipeline, _state_for_grade
    from zstock.strategy_management.strategy_etf import IndustryEtfStrategy
    from zstock.strategy_management.strategy_low import LowVolatilityStrategy
    from zstock.strategy_management.script import marginal_contribution as mc

    assert mc._state_for_grade_safe("green") == _state_for_grade("green")

    # no_stock
    p = _Patcher()
    try:
        _apply_variant(p, "no_stock")
        assert sleeve_combine.cap_stock_budget({"600000": 0.5}, 0.5) == {}
    finally:
        p.restore()

    # no_etf
    p = _Patcher()
    try:
        _apply_variant(p, "no_etf")
        assert await IndustryEtfStrategy.select(object(), protected={"x": 1}) == {}
    finally:
        p.restore()

    # no_lowvol
    p = _Patcher()
    try:
        _apply_variant(p, "no_lowvol")
        assert await LowVolatilityStrategy.select(object()) == {}
    finally:
        p.restore()

    # constant_70_30：force_green / equity_budget / combine_by_light
    p = _Patcher()
    orig_targets = StrategyPipeline._targets_by_light
    seen = {}

    async def fake_orig(self, trade_date, *, grade, state, results, **kwargs):
        seen["grade"] = grade
        seen["state"] = state
        return "done"

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(StrategyPipeline, "_targets_by_light", staticmethod(fake_orig))
    try:
        _apply_variant(p, "constant_70_30")
        assert sleeve_combine.equity_budget("red", "weak") == 1.0
        res = {}
        assert await StrategyPipeline._targets_by_light(
            object(), "2024-01-02", grade="red", state="weak", results=res
        ) == "done"
        assert seen["grade"] == "green" and res["raw_grade"] == "red"
        assert sleeve_combine.combine_by_light("red", {}, {}, {"511260": 1.0}) == pytest.approx({"511260": 1.0})
    finally:
        p.restore()
        monkeypatch.undo()
        assert StrategyPipeline._targets_by_light is orig_targets

    # simple_ma_timing：历史不足回落 raw；充足时按均线判定
    p = _Patcher()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(StrategyPipeline, "_targets_by_light", staticmethod(fake_orig))
    try:
        _apply_variant(p, "simple_ma_timing")
        res = {}
        await StrategyPipeline._targets_by_light(
            object(), "2024-01-02", grade="yellow", state="flat",
            results=res, index_closes=[1.0] * 10,
        )
        assert seen["grade"] == "yellow" and res["raw_grade"] == "yellow"
        res = {}
        await StrategyPipeline._targets_by_light(
            object(), "2024-01-02", grade="red", state="weak",
            results=res, index_closes=[10.0] * 199 + [11.0],
        )
        assert seen["grade"] == "green" and res["raw_grade"] == "red"
    finally:
        p.restore()
        monkeypatch.undo()


@pytest.mark.asyncio
async def test_main_async_runs_variants_and_writes_reports(monkeypatch, tmp_path):
    """main_async 全链路：init/close DB、loader、逐变体运行、summary.json/md 落盘。"""
    import zstock.common.utils.db_utils as db_utils
    from zstock.strategy_management.script import marginal_contribution as mc
    from zstock.strategy_management.script.backtester import Backtester

    events = []

    class _DB:
        async def init_mongodb(self):
            events.append("init")

        async def close_zstock_database(self):
            events.append("close")

    monkeypatch.setattr(db_utils, "db_manager", _DB())
    monkeypatch.setattr(db_utils, "close_zstock_database", _DB().close_zstock_database)

    class _FakeBacktester:
        def __init__(self, fee_rate=None, etf_fee_rate=None, initial_capital=0):
            self._ohlcv_full = {("2024-01-02", "600000"): {"close": 10.0}}

        async def run_real_data(self, **kwargs):
            events.append("load")

        async def run(self, **kwargs):
            events.append(kwargs["strategy_config"])
            return SimpleNamespace(
                metrics={
                    "total_return": 0.1, "annualized_return": 0.05, "annualized_vol": 0.1,
                    "sharpe": 0.5, "max_drawdown": -0.2, "avg_turnover": 0.05,
                    "total_cost": 0.01, "win_rate": 0.55,
                },
                daily_returns=pd.Series([0.01, -0.01]),
                holdings_log=[
                    {"holdings": [{"code": "600000", "weight": 0.3}, {"code": "511260", "weight": 0.7}]}
                ],
            )

    monkeypatch.setattr("zstock.strategy_management.script.backtester.Backtester", _FakeBacktester)
    monkeypatch.setattr(
        "zstock.strategy_management.script.backtester.make_ohlcv_provider_from_dict",
        lambda d: ("provider", d),
    )
    monkeypatch.setattr(mc, "OUT_ROOT", tmp_path)

    out = await mc.main_async("2024-01-02", "2024-01-05", ["baseline", "no_stock"], 0.001, 0.0005)
    assert events[0] == "init" and events[-1] == "close" and "load" in events
    assert (out / "summary.json").is_file()
    assert (out / "summary.md").is_file()
    rows = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert [r["variant"] for r in rows] == ["baseline", "no_stock"]
    assert "+0.000" in (out / "summary.md").read_text(encoding="utf-8")


def test_main_parses_args_and_runs(monkeypatch):
    import zstock.strategy_management.script.marginal_contribution as mc

    seen = {}

    async def fake_main_async(start, end, variants, fee, etf_fee):
        seen.update(start=start, end=end, variants=variants, fee=fee, etf_fee=etf_fee)
        return tmp_path_stub()

    def tmp_path_stub():
        return "OUT"

    monkeypatch.setattr(mc, "main_async", fake_main_async)
    monkeypatch.setattr(
        "sys.argv",
        ["marginal_contribution", "--start", "2024-01-01", "--end", "2024-02-01",
         "--fee", "0.001", "--etf-fee", "0.0002", "--variants", "baseline, no_stock"],
    )
    assert mc.main() == 0
    assert seen == {
        "start": "2024-01-01", "end": "2024-02-01",
        "variants": ["baseline", "no_stock"], "fee": 0.001, "etf_fee": 0.0002,
    }
