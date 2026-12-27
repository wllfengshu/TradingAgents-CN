"""同步脚本：stockdb → PostgreSQL（ohlcv / capital_flow / nightly）。"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from test.store_fakes import FakeMarketStore


def _stub_storage(monkeypatch):
    monkeypatch.setattr(
        "zstock.data_management.db.connection.init_storage", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "zstock.data_management.db.connection.close_storage", lambda *a, **k: None
    )


@pytest.fixture(autouse=True)
def _no_real_stockdb_service(monkeypatch):
    """本模块直接调 np.run_nightly：隔离本机 stockdb.exe 与真实 pipeline.lock。"""
    import contextlib
    import zstock.common.utils.stockdb_utils as su
    import zstock.data_management.script.nightly_pipeline_lock as lock_mod

    monkeypatch.setattr(
        su, "ensure_stockdb_service",
        lambda **kw: {"ok": True, "started": False, "alive": True, "exe": "stub", "port": 7899},
    )

    @contextlib.contextmanager
    def _free_lock():
        yield True

    monkeypatch.setattr(lock_mod, "nightly_pipeline_locked", _free_lock)


LIVE = (
    Path(__file__).resolve().parents[3]
    / "zstock"
    / "factor_management"
    / "test"
    / "fixtures"
    / "live_calc_20240102.json"
)


@pytest.mark.asyncio
async def test_sync_ohlcv_main(stock_ohlcv_docs, hs300_rows, stock_info_sample, monkeypatch):
    _stub_storage(monkeypatch)
    store = FakeMarketStore().install(monkeypatch)
    stocks = [
        d for d in stock_info_sample["sample"] if d["code"] in {"603201", "601107", "000060"}
    ]
    if not stocks:
        stocks = [{"code": "603201", "name": "常润股份", "is_mainboard": True, "is_st": False}]
    store.stock_info_rows = [dict(d) for d in stocks]
    df_stocks = pd.DataFrame([d for d in stock_ohlcv_docs if d["code"] == "603201"][:8])
    df_idx = pd.DataFrame(hs300_rows[:8])

    def _load(codes, start, end, **k):
        symbols = list(codes)
        if symbols == ["399300"]:
            return df_idx
        if symbols == ["399001"]:
            raise RuntimeError("timeout")
        if len(symbols) == 1 and symbols[0] in {"399006", "899050"}:
            return pd.DataFrame()
        return df_stocks

    monkeypatch.setattr(
        "zstock.data_management.script.sync_ohlcv._load_bars",
        _load,
    )
    monkeypatch.setattr(
        "zstock.data_management.script.sync_ohlcv._load_index_bars_akshare",
        lambda *a, **k: pd.DataFrame(),
    )
    monkeypatch.setattr("sys.argv", ["sync_ohlcv.py", "--start", "2024-01-02", "--end", "2024-01-16"])
    from zstock.data_management.script.sync_ohlcv import main

    await main()
    assert sum(1 for r in store.ohlcv if r.get("code") == "603201") >= 1


@pytest.mark.asyncio
async def test_sync_capital_flow_stockdb(monkeypatch):
    if not LIVE.is_file():
        pytest.skip("缺少资金流夹具")
    with open(LIVE, encoding="utf-8") as f:
        rows = json.load(f)["flow"]["000060"]
    df = pd.DataFrame(rows)
    _stub_storage(monkeypatch)
    store = FakeMarketStore().install(monkeypatch)
    store.stock_info_rows = [{"code": "000060", "name": "中金岭南"}]

    monkeypatch.setattr(
        "zstock.data_management.script.sync_capital_flow._load_money_flow",
        lambda codes, start, end: {"000060": df},
    )
    from zstock.data_management.script.sync_capital_flow import (
        PERIOD_L2_DAILY,
        sync_capital_flow_range,
    )

    n = await sync_capital_flow_range("2024-01-01", "2024-01-02", code_batch=10, pause=0)
    assert n >= 1
    docs = store.capital_flow_rows_data
    assert any(d.get("period") == PERIOD_L2_DAILY for d in docs)
    assert any(d.get("code") == "000060" for d in docs)


@pytest.mark.asyncio
async def test_nightly_pipeline_skips(monkeypatch, tmp_path):
    _stub_storage(monkeypatch)
    from zstock.data_management.script import nightly_pipeline as np

    calls = {"ohlcv": 0, "flow": 0, "lhb": 0, "factors": 0}

    async def fake_ohlcv(start, end):
        calls["ohlcv"] += 1

    async def fake_flow(start, end):
        calls["flow"] += 1
        return 0

    async def fake_lhb(start, end):
        # 不真的打外部 stockdb 接口（测试不该依赖真实网络）。
        calls["lhb"] += 1
        return {"written": 0, "total": 0}

    async def fake_pre(start, end, lookback):
        calls["factors"] += 1
        return {"market": 1}

    async def fake_completeness(trade_date, **kwargs):
        # 第 6 步打真实库，"今天"是否完整取决于夜跑是否已经跑过——
        # 不 mock 会让这个测试随运行时刻真假不定，和这里要测的"按 skip
        # 标志决定跑哪几步"完全无关。
        return {"ok": True, "window": {"start": trade_date, "end": trade_date}}

    async def fake_shadow(day):
        # 影子账步骤依赖真实库（沪深300指数最新交易日）；这里只测 skip 标志，
        # 用桩避免随库里指数是否补齐而真假不定。
        return {"trade_date": day, "holdings": []}

    monkeypatch.setattr(np, "_run_ohlcv_sync", fake_ohlcv)
    monkeypatch.setattr(np, "_run_capital_flow_sync", fake_flow)
    monkeypatch.setattr(np, "_run_lhb_sync", fake_lhb)
    monkeypatch.setattr(np, "_run_precompute", fake_pre)
    monkeypatch.setattr(np, "_run_shadow", fake_shadow)
    monkeypatch.setattr(
        "zstock.data_management.script.audit_db_completeness.quick_completeness_check",
        fake_completeness,
    )

    args = np._parse_args(
        [
            "--skip-data-update",
            "--skip-sync",
            "--skip-factors",
            "--log-dir",
            str(tmp_path),
        ]
    )
    assert await np.run_nightly(args) == 0
    assert calls == {"ohlcv": 0, "flow": 0, "lhb": 0, "factors": 0}

    args2 = np._parse_args(
        ["--skip-data-update", "--sync-days", "3", "--factor-days", "2", "--log-dir", str(tmp_path)]
    )
    assert await np.run_nightly(args2) == 0
    assert calls == {"ohlcv": 1, "flow": 1, "lhb": 1, "factors": 1}
