"""批次级同步失败不能被悄悄吞掉：sync_ohlcv / sync_capital_flow 必须在有
失败批次时让调用方（nightly_pipeline.py）能感知到，而不是打完日志就返回"ok"。

底层存储用 ``FakeMarketStore`` 替身（``market_store`` 全接口），并把存储
``init_storage/close_storage`` 打桩为 noop，不碰真实 PostgreSQL。
"""

from __future__ import annotations

import pandas as pd
import pytest

from test.store_fakes import FakeMarketStore
from zstock.data_management.script import sync_capital_flow, sync_ohlcv


async def _noop(*_a, **_k):
    return None


def _stub_storage(monkeypatch):
    monkeypatch.setattr(
        "zstock.data_management.db.connection.init_storage", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "zstock.data_management.db.connection.close_storage", lambda *a, **k: None
    )


def _set_trading_async(monkeypatch, outcome):
    """桩 trading_day_status_async：outcome 可为 True/False/None 或异常实例。"""

    async def _fn(day, **_kwargs):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(
        "zstock.common.utils.common_utils.trading_day_status_async", _fn
    )


@pytest.mark.asyncio
async def test_sync_ohlcv_sync_one_freq_raises_when_batch_fails(monkeypatch):
    """_load_bars 对某一批股票抛异常：main() 必须 raise，不能只打日志。"""
    _stub_storage(monkeypatch)
    FakeMarketStore().install(monkeypatch)

    def _boom(codes, start, end, frequency="1d"):
        raise RuntimeError("stockdb 连不上")

    monkeypatch.setattr(sync_ohlcv, "_load_bars", _boom)

    with pytest.raises(RuntimeError, match="失败批次"):
        await sync_ohlcv.main(["--freq", "1d", "--codes", "600000,600001", "--sleep", "0", "--no-index"])


@pytest.mark.asyncio
async def test_sync_ohlcv_main_returns_summary_when_all_ok(monkeypatch):
    """没有失败批次时，main() 正常返回摘要而不是 None（供 nightly_pipeline 记录细节）。"""
    _stub_storage(monkeypatch)
    FakeMarketStore().install(monkeypatch)

    def _one_row(codes, start, end, frequency="1d"):
        return pd.DataFrame(
            [{"code": "600000", "trade_date": "2026-12-01", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]
        )

    monkeypatch.setattr(sync_ohlcv, "_load_bars", _one_row)
    monkeypatch.setattr(sync_ohlcv, "_persist_ohlcv", _noop)

    result = await sync_ohlcv.main(
        ["--freq", "1d", "--codes", "600000", "--sleep", "0", "--no-index"]
    )
    assert result["failed_batches"] == 0
    assert result["ohlcv_rows"] >= 1


@pytest.mark.asyncio
async def test_sync_ohlcv_require_end_day_bars_catches_zero_rows(monkeypatch):
    """2026-12-25 事故回归：交易日 0 行个股日线（指数降级兜底）不能静默 ok。"""
    _stub_storage(monkeypatch)
    store = FakeMarketStore().install(monkeypatch)
    store.stock_info_rows = [{"code": "600000"}]

    monkeypatch.setattr(sync_ohlcv, "_load_bars", lambda *a, **k: pd.DataFrame())
    # 复现 12-25：个股 0 行，但 4 个指数经 akshare 降级各补 1 行，failed_batches=0
    monkeypatch.setattr(
        sync_ohlcv, "_load_index_bars_akshare",
        lambda *a, **k: pd.DataFrame(
            [{"trade_date": "2026-12-25", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]
        ),
    )

    state = {"count": 0}

    async def _count_ohlcv_day(trade_date, period="D", *, exclude_codes=()):
        assert trade_date == "2026-12-25"
        assert period == "D"
        assert "000300" in [str(c) for c in exclude_codes] or "399300" in [
            str(c) for c in exclude_codes
        ]
        return state["count"]

    monkeypatch.setattr(
        "zstock.data_management.stores.market_store.count_ohlcv_day", _count_ohlcv_day
    )
    _set_trading_async(monkeypatch, True)

    argv = ["--freq", "1d", "--start", "2026-12-25", "--end", "2026-12-25",
            "--sleep", "0", "--require-end-day-bars"]

    with pytest.raises(RuntimeError, match="个股日线仅 0 条"):
        await sync_ohlcv.main(argv)

    state["count"] = sync_ohlcv.MIN_REQUIRED_END_DAY_STOCKS
    out = await sync_ohlcv.main(argv)
    assert out["ohlcv_rows"] == 0
    assert out["failed_batches"] == 0

    _set_trading_async(monkeypatch, False)
    state["count"] = 0
    out = await sync_ohlcv.main(argv)
    assert out["failed_batches"] == 0

    # 补跑历史日/同日重复执行：库里已有足量日线直接放行，不碰日历接口；
    # 日历不可用时缺数据也保守跳过，避免误报。
    _set_trading_async(monkeypatch, AssertionError("已有足量日线时不应调用交易日历"))
    state["count"] = sync_ohlcv.MIN_REQUIRED_END_DAY_STOCKS
    out = await sync_ohlcv.main(argv)
    assert out["failed_batches"] == 0

    _set_trading_async(monkeypatch, None)
    state["count"] = 0
    out = await sync_ohlcv.main(argv)
    assert out["failed_batches"] == 0


@pytest.mark.asyncio
async def test_sync_capital_flow_range_raises_when_batch_fails(monkeypatch):
    """_load_money_flow 对某一批股票抛异常：sync_capital_flow_range 必须 raise。"""
    _stub_storage(monkeypatch)
    store = FakeMarketStore().install(monkeypatch)
    store.stock_info_rows = [{"code": "600000"}]

    def _boom(codes, start, end):
        raise RuntimeError("stockdb 连不上")

    monkeypatch.setattr(sync_capital_flow, "_load_money_flow", _boom)

    with pytest.raises(RuntimeError, match="失败批次"):
        await sync_capital_flow.sync_capital_flow_range("2026-12-01", "2026-12-01", code_batch=80, pause=0)


@pytest.mark.asyncio
async def test_sync_capital_flow_require_end_day_flow_catches_zero_rows(monkeypatch):
    """交易日资金流写 0 条且 failed_batches=0 不能静默 ok（补跑幂等同 OHLCV 口径）。"""
    _stub_storage(monkeypatch)
    store = FakeMarketStore().install(monkeypatch)
    store.stock_info_rows = [{"code": "600000"}]

    monkeypatch.setattr(sync_capital_flow, "_load_money_flow", lambda *a, **k: {})
    monkeypatch.setattr(sync_capital_flow, "_load_ohlcv_amount_map", _noop)

    state = {"count": 0}

    async def _count_flow_day(trade_date, period=None):
        assert trade_date == "2026-12-25"
        assert period == "L2_daily"
        return state["count"]

    monkeypatch.setattr(
        "zstock.data_management.stores.market_store.count_capital_flow_day", _count_flow_day
    )
    _set_trading_async(monkeypatch, True)

    kwargs = dict(code_batch=80, pause=0, require_end_day_flow=True)

    with pytest.raises(RuntimeError, match="资金流仅 0 条"):
        await sync_capital_flow.sync_capital_flow_range("2026-12-25", "2026-12-25", **kwargs)

    # 达到阈值直接放行（含补跑历史日/同日重复执行）
    state["count"] = sync_capital_flow.MIN_REQUIRED_END_DAY_FLOW_ROWS
    assert await sync_capital_flow.sync_capital_flow_range("2026-12-25", "2026-12-25", **kwargs) == 0

    # 休市日跳过
    _set_trading_async(monkeypatch, False)
    state["count"] = 0
    assert await sync_capital_flow.sync_capital_flow_range("2026-12-25", "2026-12-25", **kwargs) == 0

    # 补跑/重复执行：数据齐全时不应调用交易日历接口
    _set_trading_async(monkeypatch, AssertionError("已有足量资金流时不应调用交易日历"))
    state["count"] = sync_capital_flow.MIN_REQUIRED_END_DAY_FLOW_ROWS
    assert await sync_capital_flow.sync_capital_flow_range("2026-12-25", "2026-12-25", **kwargs) == 0

    # 日历不可用时缺数据保守跳过，避免误报
    _set_trading_async(monkeypatch, None)
    state["count"] = 0
    assert await sync_capital_flow.sync_capital_flow_range("2026-12-25", "2026-12-25", **kwargs) == 0


@pytest.mark.asyncio
async def test_nightly_capital_flow_sync_enables_end_day_check(monkeypatch):
    """20:00 夜跑与 18:00 盘后复盘共用的入口必须开启结束日资金流校验。"""
    from zstock.data_management.script import nightly_pipeline

    seen = {}

    async def _fake_range(start, end, **kwargs):
        seen.update(start=start, end=end, **kwargs)
        return 1

    monkeypatch.setattr(sync_capital_flow, "sync_capital_flow_range", _fake_range)
    assert await nightly_pipeline._run_capital_flow_sync("2026-12-25", "2026-12-25") == 1
    assert seen["require_end_day_flow"] is True
