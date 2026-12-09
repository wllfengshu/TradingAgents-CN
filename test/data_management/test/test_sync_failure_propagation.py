"""批次级同步失败不能被悄悄吞掉：sync_ohlcv / sync_capital_flow 必须在有
失败批次时让调用方（nightly_pipeline.py）能感知到，而不是打完日志就返回"ok"。
"""

from __future__ import annotations

import pandas as pd
import pytest

from zstock.common.utils import db_utils as db_module
from zstock.data_management.script import sync_capital_flow, sync_ohlcv


async def _noop(*_a, **_k):
    return None


@pytest.mark.asyncio
async def test_sync_ohlcv_sync_one_freq_raises_when_batch_fails(monkeypatch):
    """_load_bars 对某一批股票抛异常：main() 必须 raise，不能只打日志。"""

    class _FakeQS:
        async def ensure_indexes(self):
            return None

        async def get_all_stocks(self):
            return [{"code": "600000"}, {"code": "600001"}], "fake"

    def _boom(codes, start, end, frequency="1d"):
        raise RuntimeError("stockdb 连不上")

    monkeypatch.setattr(db_module.db_manager, "init_mongodb", _noop)
    monkeypatch.setattr(db_module.db_manager, "close_connections", _noop)
    monkeypatch.setattr("zstock.data_management.query_service.DataQueryService", lambda: _FakeQS())
    monkeypatch.setattr(sync_ohlcv, "_load_bars", _boom)

    with pytest.raises(RuntimeError, match="失败批次"):
        await sync_ohlcv.main(["--freq", "1d", "--codes", "600000,600001", "--sleep", "0", "--no-index"])


@pytest.mark.asyncio
async def test_sync_ohlcv_main_returns_summary_when_all_ok(monkeypatch):
    """没有失败批次时，main() 正常返回摘要而不是 None（供 nightly_pipeline 记录细节）。"""

    class _FakeQS:
        async def ensure_indexes(self):
            return None

        async def get_all_stocks(self):
            return [{"code": "600000"}], "fake"

    def _one_row(codes, start, end, frequency="1d"):
        return pd.DataFrame(
            [{"trade_date": "2026-12-01", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]
        )

    monkeypatch.setattr(db_module.db_manager, "init_mongodb", _noop)
    monkeypatch.setattr(db_module.db_manager, "close_connections", _noop)
    monkeypatch.setattr("zstock.data_management.query_service.DataQueryService", lambda: _FakeQS())
    monkeypatch.setattr(sync_ohlcv, "_load_bars", _one_row)
    monkeypatch.setattr(sync_ohlcv, "_persist_ohlcv", _noop)

    result = await sync_ohlcv.main(
        ["--freq", "1d", "--codes", "600000", "--sleep", "0", "--no-index"]
    )
    assert result["failed_batches"] == 0
    assert result["ohlcv_rows"] >= 1


@pytest.mark.asyncio
async def test_sync_capital_flow_range_raises_when_batch_fails(monkeypatch):
    """_load_money_flow 对某一批股票抛异常：sync_capital_flow_range 必须 raise。"""

    class _FakeQS:
        async def ensure_indexes(self):
            return None

        async def get_all_stocks(self):
            return [{"code": "600000"}], "fake"

    def _boom(codes, start, end):
        raise RuntimeError("stockdb 连不上")

    monkeypatch.setattr(db_module.db_manager, "init_mongodb", _noop)
    monkeypatch.setattr("zstock.data_management.query_service.DataQueryService", lambda: _FakeQS())
    monkeypatch.setattr(sync_capital_flow, "_load_money_flow", _boom)

    with pytest.raises(RuntimeError, match="失败批次"):
        await sync_capital_flow.sync_capital_flow_range("2026-12-01", "2026-12-01", code_batch=80, pause=0)
