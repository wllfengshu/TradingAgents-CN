"""pipeline：配置 helpers、universe_mode、仓位缩放、duck-typed signals。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from test.strategy_management.test.conftest import make_offline_pipeline
from zstock.strategy_management.pipeline import StrategyPipeline
from zstock.strategy_management.strategy_section import schema as signal_schema


def test_cfg_helpers_and_universe_mode_fallback(strategy_params):
    pipe = make_offline_pipeline()
    pipe.config = {
        "sector_layer": {"top_sectors": 3},
        "dragon_layer": {"top_per_sector": 1},
        "final_score": {"top_k": 7, "by_regime": {"reversal": {"top_k": 2}}, "weights": {"sector": 0.5}},
        "universe_mode": "bogus",
        "dragon_layer": {"top_per_sector": 1, "gates": [{"name": "x"}]},
    }
    assert pipe._universe_mode() == "funnel"
    pipe.config["universe_mode"] = "full"
    assert pipe._universe_mode() == "full"
    assert pipe._cfg_top_sectors() == 3
    assert pipe._cfg_top_per_sector() == 1
    assert pipe._cfg_top_k("reversal") == 2
    assert pipe._cfg_top_k("momentum") == 7
    assert pipe._exit_universe_n("reversal") == 10
    w = pipe._cfg_final_weights()
    assert w["sector"] == 0.5
    assert "dragon" in w
    assert pipe._cfg_layer_gates("dragon_layer") == [{"name": "x"}]
    assert pipe._cfg_layer_gates("sector_layer") is None
    # 2026-12-13：_market_selection/_factor_stops_on_red/
    # _allow_new_open_in_signals 已删除（连同配置 market_selection.
    # stops_on_red/strategy_blocks_new_on_red）——红灯不开新仓完全由组合层
    # equity_budget/combine_by_light 决定，这几个方法是对同一个结论的重复
    # 判断，删除后没有方法可测，相关断言随之删除。
    # 2026-12-12：market_overlay/position_scale_applied_in="factor" 分支和
    # _output_position_scale/_resolve_position_scale 方法都已删除（生产一直
    # 是 "strategy"，那条分支从未真正生效过）。funnel.py 现在直接写死
    # `scale = 1.0`，没有方法可测，这两条断言随之删除。


def test_apply_config_override_and_merge():
    pipe = make_offline_pipeline()
    pipe.config = {
        "a": {"x": 1, "y": 2, "z": {"n": 1}},
        "b": 1,
        "portfolio": {},
        "final_score": {"top_k": 5},
    }
    pipe._apply_config_override({"a": {"y": 9, "z": {"m": 2}}, "c": 3})
    assert pipe.config["a"]["x"] == 1
    assert pipe.config["a"]["y"] == 9
    assert pipe.config["a"]["z"]["n"] == 1
    assert pipe.config["a"]["z"]["m"] == 2
    assert pipe.config["c"] == 3
    # 2026-12-12：portfolio_optimization 派生段已删除（确认过零读取）。
    assert "portfolio" in pipe.runtime
    merged = pipe._resolve_exec_config({"portfolio": {"max_holdings": 9}, "extra": 1})
    assert merged["portfolio"]["max_holdings"] == 9
    assert merged["extra"] == 1
    assert pipe._resolve_exec_config(None)


def test_strategy_pipeline_own_turnover_controller_gets_real_etf_fee_rate():
    """2026-12-13 修复：不经过 Backtester 直接构造 StrategyPipeline 时
    （生产实盘/web后端走的正是这条路径），它自己构造的 TurnoverController
    之前从没被传过 etf_fee_rate，会静默落回和股票相同的费率。现在
    build_runtime_config 派生出 turnover_control.etf_fee_rate，
    StrategyPipeline.__init__ 把它传给 TurnoverController，两者应该不相等
    （真实配置里股票万0.85、ETF万0.5）。"""
    from zstock.strategy_management.pipeline import StrategyPipeline

    pipe = StrategyPipeline(signals=object())  # 离线构造，跳过真实 query_service
    tc = pipe._turnover_controller
    assert tc.fee_rate != tc.etf_fee_rate
    assert tc.etf_fee_rate == pytest.approx(0.00005)
    assert tc.fee_rate == pytest.approx(0.000085)

    # _apply_config_override 覆盖 backtest.etf_fee_rate 时（真实来源键，
    # turnover_control.etf_fee_rate 是从这里派生的，不是独立配置项），
    # TurnoverController 的 etf_fee_rate 也要能独立跟着变，不能只同步股票
    # 那一个 fee_rate。
    pipe._apply_config_override({"backtest": {"etf_fee_rate": 0.0001}})
    assert tc.etf_fee_rate == pytest.approx(0.0001)
    assert tc.fee_rate == pytest.approx(0.000085)


@pytest.mark.asyncio
async def test_compute_signals_duck_typed(monkeypatch):
    called = {}

    class Duck:
        async def compute_signals(self, **kwargs):
            called["kwargs"] = kwargs
            return signal_schema.empty_signals_df("2024-01-02", "yellow", 0.5)

        async def score_signals(self, trade_date):
            return await self.compute_signals(trade_date=trade_date)

    pipe = StrategyPipeline(signals=Duck())  # type: ignore[arg-type]
    df2 = await pipe._generate_signals(trade_date="2024-01-02")
    assert df2.attrs.get("market_grade") == "yellow"
    assert called.get("kwargs") is not None
    out = await pipe._signals.compute_signals(trade_date="2024-01-02")
    assert out.attrs.get("market_grade") == "yellow"


@pytest.mark.asyncio
async def test_compute_signals_prefer_precomputed_fallback(monkeypatch):
    pipe = make_offline_pipeline()

    async def _boom(td):
        raise ValueError("无预计算")

    async def _live(**kwargs):
        return signal_schema.empty_signals_df("2024-01-02", "green", 1.0)

    monkeypatch.setattr(pipe, "score_signals", _boom)
    monkeypatch.setattr(pipe, "score_signals_live", _live)
    df = await pipe.compute_signals(trade_date="2024-01-02", prefer_precomputed=True)
    assert df.attrs.get("market_grade") == "green"


@pytest.mark.asyncio
async def test_detect_style_cache_and_disabled(monkeypatch):
    pipe = make_offline_pipeline()
    pipe.config = {"style_switching": False}
    out = await pipe._detect_style("2024-01-02")
    assert out.get("regime") == "neutral" or "regime" in out or out

    pipe.config = {"style_switching": True}
    pipe._style_cache["2024-01-02"] = {"regime": "momentum", "cached": True}
    assert (await pipe._detect_style("2024-01-02"))["cached"] is True

    pipe._style_cache.clear()
    pipe._query_service = SimpleNamespace(
        get_ohlcv=AsyncMock(side_effect=RuntimeError("net"))
    )
    # offline pipe may have query_service None — set it
    out2 = await pipe._detect_style("2024-01-03")
    assert "regime" in out2


@pytest.mark.asyncio
async def test_execute_full_pipeline_no_signals_and_generate(monkeypatch):
    pipe = make_offline_pipeline()
    empty = signal_schema.empty_signals_df("2024-01-02", "yellow", 0.5)
    # ensure empty
    empty = empty.iloc[0:0]
    empty.attrs["market_grade"] = "yellow"
    out = await pipe.execute_full_pipeline(
        trade_date="2024-01-02",
        precomputed_signals=empty,
    )
    assert out["status"] == "success"
    assert float(out["results"]["final_holdings"]["weight"].sum()) == pytest.approx(1.0)

    async def _gen(**kwargs):
        return signal_schema.empty_signals_df("2024-01-02", "red", 0.0)

    monkeypatch.setattr(pipe, "_generate_signals", _gen)
    out2 = await pipe.execute_full_pipeline(trade_date="2024-01-02")
    assert out2["status"] == "success"


@pytest.mark.asyncio
async def test_result_to_signals_and_resolve_m4():
    pipe = make_offline_pipeline()
    pipe.config = {
        "final_score": {"top_k": 5},
    }
    result = {
        "regime": "neutral",
        "market_risk_level": "green",
        "ranked": [],
        "funnel": {},
    }
    df = pipe._result_to_signals_df(result)
    assert isinstance(df, pd.DataFrame)
    thr, mode, n = pipe._resolve_m4_gate_settings(
        {"threshold_pct": 0.02, "mode": "inflow", "min_count": 1},
        "neutral",
    )
    assert isinstance(thr, float)


@pytest.mark.asyncio
async def test_score_signals_live_with_prebuilt(monkeypatch):
    pipe = make_offline_pipeline()

    async def _funnel_live(data, td):
        return {
            "regime": "neutral",
            "market_risk_level": "yellow",
            "ranked": [],
            "funnel": {},
        }

    monkeypatch.setattr(pipe, "_run_funnel_live", _funnel_live)
    df = await pipe.score_signals_live(
        "2024-01-02",
        prebuilt_data={
            "trade_date": "2024-01-02",
            "all_stocks": [],
            "stock_infos": {},
            "sectors": [],
            "index_ohlcv": {},
        },
    )
    assert isinstance(df, pd.DataFrame)


def test_etf_min_hold_protected_disabled_by_default():
    """2026-12-12 新增：min_hold_days<=0 时直接返回空集，不管持仓怎样——
    新增机制默认关闭，不改变现有行为。"""
    positions = pd.DataFrame(
        [{"code": "512010", "weight": 0.2, "entry_date": "2024-06-05"}]
    )
    out = StrategyPipeline._etf_min_hold_protected(
        positions, "2024-06-05", 0, {"512010"}
    )
    assert out == set()


def test_etf_min_hold_protected_within_window():
    """同一天买入（entry_date==trade_date）：持有 0 天，min_hold_days=2 时
    必须保护。"""
    positions = pd.DataFrame(
        [{"code": "512010", "weight": 0.2, "entry_date": "2024-06-05"}]
    )
    out = StrategyPipeline._etf_min_hold_protected(
        positions, "2024-06-05", 2, {"512010"}
    )
    assert out == {"512010"}


def test_etf_min_hold_protected_past_window():
    """持有已经超过 min_hold_days：不再保护，交给正常的门槛/排名判断。"""
    positions = pd.DataFrame(
        [{"code": "512010", "weight": 0.2, "entry_date": "2024-06-01"}]
    )
    out = StrategyPipeline._etf_min_hold_protected(
        positions, "2024-06-05", 2, {"512010"}
    )
    assert out == set()


def test_etf_min_hold_protected_ignores_non_industry_codes_and_zero_weight():
    positions = pd.DataFrame(
        [
            {"code": "511260", "weight": 0.3, "entry_date": "2024-06-05"},  # 不是行业ETF，不保护
            {"code": "512010", "weight": 0.0, "entry_date": "2024-06-05"},  # 权重为0（已清仓），不保护
        ]
    )
    out = StrategyPipeline._etf_min_hold_protected(
        positions, "2024-06-05", 2, {"512010"}
    )
    assert out == set()


def test_etf_min_hold_protected_missing_entry_date_is_skipped():
    """entry_date 缺失（理论上不该发生，_track_entry_dates 已经补全过）时
    不崩，也不误判为需要保护。"""
    positions = pd.DataFrame([{"code": "512010", "weight": 0.2, "entry_date": None}])
    out = StrategyPipeline._etf_min_hold_protected(
        positions, "2024-06-05", 2, {"512010"}
    )
    assert out == set()
