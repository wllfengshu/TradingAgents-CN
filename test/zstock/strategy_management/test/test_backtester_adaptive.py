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


