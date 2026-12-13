"""StrategyPipeline：预计算信号来自 Mongo 导出截面，配置来自 SSOT。"""

import pandas as pd
import pytest

from zstock.strategy_management.pipeline import StrategyPipeline
from test.strategy_management.test.conftest import make_offline_pipeline
from zstock.strategy_management.strategy_section import schema as signal_schema
from zstock.strategy_management.strategy_section.schema import extract_market_grade


def test_default_config_matches_ssot(strategy_params):
    from zstock.common.config.strategy_config import build_runtime_config

    cfg = build_runtime_config()
    top_k = int(strategy_params["final_score"]["top_k"])
    # 2026-12-12：portfolio_optimization 派生段已删除（max_holdings/
    # fill_weights_min_names 等全部确认零读取）。唯一真实有效的
    # max_weight_per_stock 现在直接读 portfolio 段本身。
    assert cfg["final_score"]["top_k"] == top_k
    assert cfg["portfolio"]["max_weight_per_stock"] == float(
        strategy_params["portfolio"]["max_weight_per_stock"]
    )
    assert cfg["turnover_control"]["buffer_threshold"] == float(
        strategy_params["turnover_control"]["buffer_threshold"]
    )
    assert cfg["exit_rules"]["hard_stop_loss_pct"] == float(
        strategy_params["exit_rules"]["hard_stop_loss_pct"]
    )
    assert cfg["exit_rules"]["trend_trail_pct"] == float(
        strategy_params["exit_rules"]["trend_trail_pct"]
    )
    assert cfg["exit_rules"]["min_stock_price"] == float(
        strategy_params["exit_rules"]["min_stock_price"]
    )
    # 2026-12-12 删除：no_signal_action 这个键已经从 strategy_params.json
    # 移除（驱动它的 backtester.py 死代码已删除，见 run() 里的注释）。
    for key in (
        "adaptive_rebalance",
        "market_selection",
        "final_score",
        "portfolio",
        "book_regime",
    ):
        assert key in cfg
        assert cfg[key] == (strategy_params.get(key) or {})


def test_extract_market_grade_from_attrs_and_columns(green_signals):
    assert extract_market_grade(green_signals) == "green"
    assert extract_market_grade(None) == "unknown"
    empty = pd.DataFrame()
    assert extract_market_grade(empty) == "unknown"


@pytest.mark.asyncio
async def test_empty_signals_without_index_park_in_bond():
    empty = signal_schema.empty_signals_df("2024-01-02", "red", 0.0)
    pipe = make_offline_pipeline()
    out = await pipe.execute_full_pipeline(trade_date="2024-01-02", precomputed_signals=empty)
    assert out["status"] == "success"
    assert out["book_state"] == "neutral"
    holdings = out["results"]["final_holdings"]
    assert float(holdings["weight"].sum()) == pytest.approx(1.0)
    assert "511260" in set(holdings["code"].astype(str))


@pytest.mark.asyncio
async def test_real_jan_signals_success_and_yellow_scale(real_signals, real_trade_date, strategy_params):
    pipe = make_offline_pipeline()
    out = await pipe.execute_full_pipeline(
        trade_date=real_trade_date,
        precomputed_signals=real_signals,
        total_capital=float(strategy_params["backtest"]["initial_capital"]),
        config=strategy_params,
    )
    assert out["status"] == "success"
    assert out["market_grade"] == "yellow"
    assert out["book_state"] == "neutral"
    holdings = out["results"]["final_holdings"]
    assert not holdings.empty
    assert float(holdings["weight"].sum()) == pytest.approx(1.0)
    assert float(holdings["weight"].sum()) > 0.90


def test_extract_grade_from_column(green_signals):
    df = green_signals.copy()
    df.attrs.clear()
    assert extract_market_grade(df) == "green"
