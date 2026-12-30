"""market_book：日期截断、指数收盘读取、持仓换算的边界。"""

from __future__ import annotations

import pandas as pd
import pytest

from zstock.strategy_management import market_book as mb
from zstock.common.book_codes import BOND, GOLD, INDEX_CODE, INDUSTRY_ETFS
from zstock.strategy_management.market_book import load_index_closes, positions_to_weights_frame
from zstock.strategy_management.strategy_etf import industry_targets



def test_industry_targets_short_and_cap():
    # 历史不够 min_history(60) → is_ready 全部不通过 → 空仓（不再塞给国债）
    short = {c: [100.0] * 10 for c in INDUSTRY_ETFS}
    short[BOND] = [100.0] * 10
    short[GOLD] = [100.0] * 10
    w = industry_targets(short, held=[])
    assert w == {}


def test_filter_date_helpers_and_build_edge():
    assert mb._date_before("2024-01-10", 1) == "2024-01-09"
    empty = mb._filter_through(pd.DataFrame(), "2024-01-02")
    assert empty.empty
    no_td = mb._filter_through(pd.DataFrame({"close": [1.0]}), "2024-01-02")
    assert "close" in no_td.columns
    # positions volume*price fallback + empty/zero capital
    assert positions_to_weights_frame(None, 1e6).empty
    assert positions_to_weights_frame([], 1e6).empty
    assert positions_to_weights_frame([{"code": "600000", "market_value": 1}], 0).empty
    wf = positions_to_weights_frame(
        [{"code": "600000", "volume": 100, "current_price": 10.0}],
        10_000,
    )
    assert float(wf["weight"].sum()) == pytest.approx(0.1)


@pytest.mark.asyncio
async def test_load_index_closes_mocked(monkeypatch):
    dates = pd.bdate_range("2023-11-01", periods=50).strftime("%Y-%m-%d").tolist()
    n = len(dates)
    idx = pd.DataFrame(
        {
            "trade_date": dates,
            "close": [3500.0 + i for i in range(n)],
            "high": [3510.0 + i for i in range(n)],
            "low": [3490.0 + i for i in range(n)],
            "volume": [1.0] * n,
        }
    )

    class _QS:
        async def get_ohlcv_batch(self, codes, start, end, **kwargs):
            out = {INDEX_CODE: idx, BOND: idx.copy()}
            return out

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )
    closes = await load_index_closes("2024-01-15", lookback_calendar_days=60)
    assert closes and closes[0] == 3500.0

    # empty batch
    class _Empty:
        async def get_ohlcv_batch(self, *a, **k):
            return {}

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _Empty(),
    )
    assert await load_index_closes("2024-01-15") == []



@pytest.mark.asyncio
async def test_load_index_closes_can_include_trade_date_close(monkeypatch):
    """夜跑影子账按 signal_day 收盘算次日目标：include_trade_date=True 含当日收盘。"""
    dates = ["2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21"]
    idx = pd.DataFrame({
        "trade_date": dates,
        "close": [10.0, 11.0, 12.0, 13.0],
        "high": [10.0, 11.0, 12.0, 13.0],
        "low": [10.0, 11.0, 12.0, 13.0],
        "volume": [1.0] * 4,
    })

    class _QS:
        async def get_ohlcv_batch(self, codes, start, end, **kwargs):
            return {INDEX_CODE: idx, BOND: idx.copy()}

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )
    assert await load_index_closes("2026-12-18") == [10.0, 11.0]  # 默认不含当日
    assert await load_index_closes("2026-12-18", include_trade_date=True) == [10.0, 11.0, 12.0]
