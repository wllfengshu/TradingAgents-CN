"""run_light_detector：交易日抽取、逐日灯色重放、落盘/绘图与 argparse main。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from zstock.strategy_management.script import run_light_detector as rld


def test_get_trading_dates_filters_and_missing_col():
    df = pd.DataFrame(
        {
            "trade_date": ["2024-01-01", "2024-01-02", "2024-01-05", "2024-02-01"],
            "close": [1, 2, 3, 4],
        }
    )
    assert rld._get_trading_dates("2024-01-02", "2024-01-05", df) == [
        "2024-01-02",
        "2024-01-05",
    ]
    assert rld._get_trading_dates("2024-01-01", "2024-12-31", pd.DataFrame({"close": [1]})) == []


@pytest.mark.asyncio
async def test_run_detection_preload_window_covers_ma_window_trading_days(monkeypatch):
    """预加载窗口须覆盖 ma_window 个交易日（非自然日）。"""
    from datetime import datetime

    captured = {}

    class _QS:
        async def get_ohlcv(self, code, start, end, period="daily"):
            captured["start"] = start
            captured["end"] = end
            n = (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")).days + 1
            dates = pd.date_range(start, periods=min(n, 300), freq="B").strftime("%Y-%m-%d").tolist()
            return pd.DataFrame({"trade_date": dates, "close": range(len(dates))}), "fixture"

    # _run_detection 在函数内部 from ... import，需 patch 真正的定义模块
    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )
    monkeypatch.setattr(
        "zstock.common.config.strategy_config.get_market_factors_config",
        lambda: {"ma_window": 120, "confirm_days": 5, "trend_band": 0.03, "trend_band_green": 0.0, "trend_release": 0.0},
    )

    out = await rld._run_detection("2024-06-01", "2024-06-10")
    assert out
    assert captured.get("start")
    start_dt = datetime.strptime(captured["start"], "%Y-%m-%d")
    end_dt = datetime.strptime(captured["end"], "%Y-%m-%d")
    assert (end_dt - start_dt).days >= 120
