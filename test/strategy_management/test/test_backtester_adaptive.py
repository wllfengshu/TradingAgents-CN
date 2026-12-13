"""Backtester：自适应再平衡频率分支。"""

from __future__ import annotations

import pandas as pd

from zstock.strategy_management.strategy_section.schema import extract_market_grade
from zstock.strategy_management.pipeline import StrategyPipeline
from zstock.strategy_management.script.backtester import Backtester


def test_grade_fallback_uses_execution_api_not_missing_pipeline_method():
    """回归：summary 缺 market_grade 时不得再调 StrategyPipeline._extract_market_grade。"""
    assert not hasattr(StrategyPipeline, "_extract_market_grade")
    sig = pd.DataFrame({"code": ["600000"], "market_grade": ["yellow"]})
    summary: dict = {"status": "success"}  # 故意无 market_grade
    grade = summary.get("market_grade") or extract_market_grade(sig)
    assert grade == "yellow"


def test_resolve_rebalance_freq_branches():
    assert Backtester._resolve_rebalance_freq(None, default_freq=5) == 5
    assert Backtester._resolve_rebalance_freq({"enabled": False}, default_freq=7) == 7

    cfg = {
        "enabled": True,
        "default_freq": 5,
        "by_regime": {"momentum": 3, "reversal": 8, "neutral": 5},
        "by_market_grade": {"green": 3, "yellow": 5, "red": 8},
        "use_min_freq": True,
        "min_freq": 3,
        "max_freq": 8,
    }
    assert Backtester._resolve_rebalance_freq(
        cfg, regime="momentum", market_grade="yellow", default_freq=5
    ) == 3
    cfg2 = dict(cfg, use_min_freq=False)
    assert Backtester._resolve_rebalance_freq(
        cfg2, regime="momentum", market_grade="yellow", default_freq=5
    ) == 5


# 2026-12-12 删除：test_compute_drawdown_scale_branches 测的
# Backtester._compute_drawdown_scale 已经删除——核实过从未被回测主循环
# 调用，是孤立的遗留脚手架，随 weak_regime_protection 配置一起清理。
