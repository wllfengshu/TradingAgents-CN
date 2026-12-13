"""StrategyPipeline：配置旋钮、红灯开仓、仓位缩放、漏斗入口（mock）。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pandas as pd
import pytest

from zstock.strategy_management.pipeline import StrategyPipeline
from test.strategy_management.test.conftest import make_offline_pipeline


def test_cfg_helpers_and_universe_fallback(monkeypatch):
    monkeypatch.setattr(
        "zstock.strategy_management.pipeline.get_data_query_service",
        lambda: object(),
    )
    monkeypatch.setattr(
        "zstock.strategy_management.pipeline.PreFilters",
        lambda: object(),
    )
    pipe = StrategyPipeline(
        config_override={
            "universe_mode": "bogus",
            "final_score": {
                "top_k": 5,
                "weights": {"sector": 0.5},
                "by_regime": {"reversal": {"top_k": 2}},
                # 2026-12-11 修复：_apply_config_override 是和真实
                # strategy_params.json 深合并，不是整段替换——这里不显式给
                # candidate_n 的话，会悄悄继承真实配置当前的 candidate_n=4
                # （真实生产已经从"预留一个远大于 top_k 的退出候选池"简化成
                # "退出候选池和 top_k 同一个量级"），让下面 _exit_universe_n
                # 的断言实际测的是生产配置的当前值，不是这里显式设置的值，
                # 配置一变这条断言就会跟着漂移。显式给一个和 top_k 明显不同
                # 的值，断言才是真的在测 _exit_universe_n 的 max(candidate_n,
                # top_k) 公式本身，不依赖外部配置这一刻是多少。
                "candidate_n": 30,
            },
            "sector_layer": {"top_sectors": 6, "gates": []},
            "dragon_layer": {"top_per_sector": 4},
            "style_switching": False,
        }
    )
    assert pipe._universe_mode() == "funnel"
    assert pipe._cfg_top_sectors() == 6
    assert pipe._cfg_top_per_sector() == 4
    assert pipe._cfg_top_k("reversal") == 2
    assert pipe._cfg_top_k("momentum") == 5
    # candidate_n=30 > top_k("reversal")=2，_exit_universe_n 应该取较大值。
    assert pipe._exit_universe_n("reversal") == 30
    assert pipe._cfg_final_weights()["sector"] == 0.5
    assert pipe._cfg_layer_gates("sector_layer") == []
    assert pipe._cfg_layer_gates("missing_layer") is None
    # 2026-12-13：_factor_stops_on_red/_allow_new_open_in_signals 已删除
    # （连同配置 market_selection.stops_on_red/strategy_blocks_new_on_red）——
    # 红灯不开新仓完全由组合层 equity_budget/combine_by_light 决定，这两个
    # 方法是对同一个结论的重复判断，删除后没有方法可测，这些断言随之删除。
    # 2026-12-12：market_overlay/position_scale_applied_in="factor" 分支和
    # _output_position_scale/_resolve_position_scale 方法都已删除（生产一直
    # 是 "strategy"，那条分支从未真正生效过）。funnel.py 现在直接写死
    # `scale = 1.0`，没有方法可测，这条断言随之删除。


@pytest.mark.asyncio
async def test_detect_style_cache_and_neutral(monkeypatch):
    monkeypatch.setattr(
        "zstock.strategy_management.pipeline.get_data_query_service",
        lambda: object(),
    )
    monkeypatch.setattr(
        "zstock.strategy_management.pipeline.PreFilters",
        lambda: object(),
    )
    pipe = StrategyPipeline(config_override={"style_switching": False})
    s1 = await pipe._detect_style("2024-01-02")
    assert s1["regime"] == "neutral"

    pipe2 = StrategyPipeline(config_override={"style_switching": True})

    class QS:
        async def get_ohlcv(self, *a, **k):
            raise RuntimeError("no idx")

    pipe2._query_service = QS()
    s2 = await pipe2._detect_style("2024-01-02")
    assert s2["regime"] == "neutral"
    # cache hit
    s3 = await pipe2._detect_style("2024-01-02")
    assert s3 is s2


@pytest.mark.asyncio
async def test_offline_compute_signals_delegate():
    class Sig:
        async def score_signals(self, td):
            return pd.DataFrame({"code": ["600000"], "signal_type": ["buy"]})

        async def compute_signals(self, **kwargs):
            return await self.score_signals(kwargs.get("trade_date"))

    pipe = make_offline_pipeline()
    pipe._signals = Sig()
    # duck path via execute may use precomputed; direct score via _signals if wired
    out = await pipe._signals.score_signals("2024-01-02")
    assert len(out) == 1


@pytest.mark.asyncio
async def test_result_to_signals_and_precomputed_red(monkeypatch):
    pipe = make_offline_pipeline()
    pipe.config = {
        "final_score": {"top_k": 2},
        "universe_mode": "full",
    }

    empty = pipe._result_to_signals_df(
        {
            "early_exit": True,
            "trade_date": "2024-01-02",
            "market_risk_level": "red",
            "position_scale_factor": 0.0,
            "regime": "neutral",
            "ranked_all": [],
            "funnel": {"stop": "red", "n_m3": 0, "n_m4": 0, "n_buy": 0, "regime": "neutral"},
        }
    )
    assert empty.empty

    # 2026-12-13：market_selection.stops_on_red 已删除——红灯日
    # _run_funnel_precomputed 不再提前短路，照样走正常路径加载全市场/板块、
    # 跑完 M1-M5。这里全市场/板块都是空，自然会在 M3 阶段 no_candidates 退出
    # （不是因为灯色，是因为确实没有候选），验证的是"不再有红灯专属短路分支"
    # 这件事，而不是最终退出原因本身。
    async def fake_load(method, td, **kwargs):
        if method == "get_factor_market_range":
            return [{"trend_gap": -0.05, "trade_date": "2024-01-02"}]  # 占位；情绪由 mock 覆盖
        if method == "get_factor_sectors":
            # M2 对空文档会直接 raise（"无预计算 M2 数据"），给一个最小非空
            # 文档避开这个和本次改动无关的既有保护；板块本身不在 M3 阶段
            # 的 filtered_sectors 里也无妨——这里只验证红灯不再专属短路。
            return [{"sector_code": "SW2A", "f21_rps_10d": 0.0}]
        return []

    monkeypatch.setattr(
        "zstock.strategy_management.pipeline.score_market_from_doc_series",
        lambda docs, **kwargs: {
            "market_risk_level": "red",
            "position_scale_factor": 0.0,
            "market_composite_score": 5.0,
        },
    )
    pipe._load_factor_docs = fake_load
    pipe._get_all_stocks_cached = AsyncMock(return_value=[])
    pipe._get_sectors_cached = AsyncMock(return_value=[])
    result = await pipe._run_funnel_precomputed("2024-01-02")
    assert result["early_exit"] is True
    assert result["exit_reason"] == "no_candidates"
    assert result["market_risk_level"] == "red"
