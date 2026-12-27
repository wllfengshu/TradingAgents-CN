"""query_service 缺口：因子区间/重试、资金流与交易日窗口、基本面 as-of、单例 reset。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from test.store_fakes import FakeFactorStore, FakeMarketStore
from zstock.data_management.query_service import SOURCE_LABEL, DataQueryService

FACTOR_RAW = (
    Path(__file__).resolve().parents[4]
    / "test"
    / "zstock"
    / "factor_management"
    / "test"
    / "fixtures"
    / "factor_raw_20240102.json"
)


@pytest.fixture
def market(monkeypatch) -> FakeMarketStore:
    return FakeMarketStore().install(monkeypatch)


@pytest.fixture
def factor(monkeypatch) -> FakeFactorStore:
    return FakeFactorStore().install(monkeypatch)


def test_reset_instance(monkeypatch):
    import zstock.data_management.query_service as qs_mod

    monkeypatch.setattr(qs_mod.DataQueryService, "_instance", None)
    a = qs_mod.get_data_query_service()
    qs_mod.DataQueryService.reset_instance()
    b = qs_mod.get_data_query_service()
    assert a is not b
    assert b is qs_mod.get_data_query_service()
    assert qs_mod.DataQueryService.get_data_query_service() is b


@pytest.mark.asyncio
async def test_factor_ranges_and_sink(factor):
    if not FACTOR_RAW.is_file():
        pytest.skip("缺少因子原始值")
    with open(FACTOR_RAW, encoding="utf-8") as f:
        raw = json.load(f)
    market_doc = dict(raw["market"])
    market_doc["trade_date"] = "2024-01-02"
    sector = dict((raw.get("sectors") or [{"trade_date": "2024-01-02", "sector_code": "SW2出版"}])[0])
    sector["trade_date"] = "2024-01-02"
    factor.market = {
        "2024-01-02": market_doc,
        "2024-01-03": {**market_doc, "trade_date": "2024-01-03"},
    }
    factor.factor_sectors = [sector]
    qs = DataQueryService()

    docs = await qs.get_factor_market_range("2024-01-01", "2024-01-05")
    assert any(d["trade_date"] == "2024-01-02" for d in docs)
    assert all("2024-01-01" <= d["trade_date"] <= "2024-01-05" for d in docs)

    sink_rows = []
    await qs.get_factor_sectors_range(
        "2024-01-01",
        "2024-01-05",
        sink=lambda rows: sink_rows.extend(rows),
    )
    assert sink_rows
    assert sink_rows[0]["sector_code"] == sector["sector_code"]
    assert await qs.get_factor_market_range("2025-01-01", "2024-01-01") == []


@pytest.mark.asyncio
async def test_factor_range_empty_windows(factor):
    qs = DataQueryService()
    assert await qs.get_factor_dragons_range("2024-01-05", "2024-01-01") == []
    assert await qs.get_factor_forces_range("2024-01-05", "2024-01-01") == []
    assert await qs.get_factor_market("2024-01-02") is None


@pytest.mark.asyncio
async def test_window_with_retry(monkeypatch, factor):
    import zstock.data_management.stores.factor_store as fs_mod

    factor.market = {"2024-01-02": {"trade_date": "2024-01-02", "index_code": "399300"}}
    calls = {"n": 0}
    real_range = factor.factor_range

    async def flaky(kind, start, end):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("timed out")
        return await real_range(kind, start, end)

    monkeypatch.setattr(fs_mod, "factor_range", flaky)

    async def _no_sleep(_):
        return None

    monkeypatch.setattr(
        "zstock.data_management.query_service.asyncio.sleep",
        _no_sleep,
    )
    qs = DataQueryService()
    docs = await qs._window_with_retry("market", "2024-01-02", "2024-01-02", attempts=3)
    assert docs
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_window_with_retry_does_not_retry_permanent_error(monkeypatch, factor):
    import zstock.data_management.stores.factor_store as fs_mod

    calls = {"n": 0}

    async def _perm(kind, start, end):
        calls["n"] += 1
        raise ValueError("bad sql")

    monkeypatch.setattr(fs_mod, "factor_range", _perm)
    qs = DataQueryService()
    with pytest.raises(ValueError, match="bad sql"):
        await qs._window_with_retry("market", "2024-01-02", "2024-01-02", attempts=3)
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_get_all_fundamentals(market):
    market.pershare_rows_data = [
        {"code": "603201", "ann_date": "2024-03-01", "bps": 4.0},
        {"code": "000060", "ann_date": "2024-01-15", "bps": 2.5},
    ]
    market.holder_rows_data = [
        {"code": "603201", "ann_date": "2023-08-20", "end_date": "2023-06-30", "shareholder": 80.0},
    ]
    qs = DataQueryService()
    pershare = await qs.get_all_fundamental_pershare()
    assert {d["code"] for d in pershare} >= {"603201", "000060"}
    holders = await qs.get_all_fundamental_holder()
    assert holders[0]["code"] == "603201"


@pytest.mark.asyncio
async def test_traded_codes_and_pit_universe(market, monkeypatch):
    market.ohlcv = [
        {"code": "603201", "period": "D", "trade_date": "2024-01-02", "close": 1.0},
        {"code": "000060", "period": "D", "trade_date": "2024-01-02", "close": 1.0},
        {"code": "000060", "period": "D", "trade_date": "2024-01-03", "close": 1.0},
    ]
    market.stock_info_rows = [
        {"code": "603201", "name": "A", "list_date": "2020-01-01"},
        {"code": "000060", "name": "B", "list_date": "2020-01-01", "delist_date": "2024-01-02"},
        {"code": "300001", "name": "C", "list_date": "2020-01-01"},
    ]
    qs = DataQueryService()
    assert set(await qs.get_traded_codes_on("20240102")) == {"000060", "603201"}
    assert set(await qs.get_traded_codes_between("2024-01-02", "2024-01-03")) == {
        "000060",
        "603201",
    }
    docs, src = await qs.get_all_stocks(as_of="2024-01-02")
    assert src == SOURCE_LABEL
    # 000060 当日已退市（delist_date <= as_of）被剔除；300001 当日无行情（PIT 交集）
    assert {d["code"] for d in docs} == {"603201"}

    import zstock.data_management.stores.market_store as ms

    async def _boom(*a, **k):
        raise RuntimeError("db down")

    orig_traded = ms.traded_codes
    monkeypatch.setattr(ms, "traded_codes", _boom)
    assert await qs.get_traded_codes_on("2024-01-02") == []
    assert await qs.get_traded_codes_between("2024-01-02", "2024-01-03") == []
    # traded 查询失败时 fail-closed：不跳过 PIT 交集返回全市场，而是显式报错
    with pytest.raises(ValueError, match="traded_codes 查询失败"):
        await qs.get_all_stocks(as_of="2024-01-02")
    monkeypatch.setattr(ms, "traded_codes", orig_traded)

    # 当日没有任何行情（非交易日 / 日线未同步）同样 fail-closed，不能静默返回全市场
    with pytest.raises(ValueError, match="当日无行情数据"):
        await qs.get_all_stocks(as_of="2024-01-06")


def test_iter_date_windows():
    wins = DataQueryService._iter_date_windows("2024-01-02", "2024-01-10", 5)
    assert wins[0][0] == "2024-01-02"
    assert wins[-1][1] == "2024-01-10"
    assert DataQueryService._iter_date_windows("2024-01-10", "2024-01-02", 5) == []
    assert DataQueryService._iter_date_windows("2024-01-02", "2024-01-02", 0) == [
        ("2024-01-02", "2024-01-02")
    ]
