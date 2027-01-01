"""DataQueryService（PostgreSQL 门面）：注入 FakeMarketStore/FakeFactorStore，
夹具数据来自真实导出的文档形态。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from test.store_fakes import FakeFactorStore, FakeMarketStore
from zstock.data_management.query_service import SOURCE_LABEL, DataQueryService

FIXTURE_DIR = (
    Path(__file__).resolve().parents[4]
    / "test"
    / "zstock"
    / "factor_management"
    / "test"
    / "fixtures"
)


@pytest.fixture
def market(monkeypatch) -> FakeMarketStore:
    return FakeMarketStore().install(monkeypatch)


@pytest.fixture
def factor(monkeypatch) -> FakeFactorStore:
    return FakeFactorStore().install(monkeypatch)


@pytest.mark.asyncio
async def test_get_ohlcv_399300(hs300_rows, market):
    market.ohlcv = [dict(r) for r in hs300_rows]
    qs = DataQueryService()
    df, src = await qs.get_ohlcv("399300", "2023-10-01", "2024-03-15")
    assert src == "postgresql"
    assert SOURCE_LABEL == "postgresql"
    assert len(df) == len(hs300_rows)
    assert "close" in df.columns
    with pytest.raises(ValueError):
        await qs.get_ohlcv("399300", "2010-01-01", "2010-01-05")


@pytest.mark.asyncio
async def test_get_ohlcv_batch_real_names(stock_ohlcv_docs, market):
    market.ohlcv = [dict(d) for d in stock_ohlcv_docs]
    qs = DataQueryService()
    batch = await qs.get_ohlcv_batch(["603201", "000060"], "2024-01-02", "2024-01-16")
    assert "603201" in batch
    assert "000060" in batch
    assert not batch["603201"].empty
    empty = await qs.get_ohlcv_batch([], "2024-01-02", "2024-01-16")
    assert empty == {}


@pytest.mark.asyncio
async def test_get_ohlcv_minute_period_includes_end_date_bars(market):
    """get_ohlcv 对分钟周期查询，结束日当天的分钟线必须真的被查出来
    （回归前：$lte 裸日期会让它们全部消失，无数据抛 ValueError）。"""
    market.ohlcv = [
        {"code": "600000", "period": "5m", "trade_date": "2026-09-16 09:35:00", "close": 10.1},
        {"code": "600000", "period": "5m", "trade_date": "2026-09-16 14:55:00", "close": 10.3},
        {"code": "600000", "period": "5m", "trade_date": "2026-09-17 09:35:00", "close": 10.5},
    ]
    qs = DataQueryService()
    df, _ = await qs.get_ohlcv("600000", "2026-09-16", "2026-09-16", period="5m")
    assert len(df) == 2
    assert set(df["trade_date"]) == {"2026-09-16 09:35:00", "2026-09-16 14:55:00"}


@pytest.mark.asyncio
async def test_get_ohlcv_batch_minute_period_includes_end_date_bars(market):
    market.ohlcv = [
        {"code": "600000", "period": "1m", "trade_date": "2026-09-16 09:31:00", "close": 10.1},
        {"code": "600000", "period": "1m", "trade_date": "2026-09-16 14:59:00", "close": 10.3},
        {"code": "600000", "period": "1m", "trade_date": "2026-09-17 09:31:00", "close": 10.5},
    ]
    qs = DataQueryService()
    batch = await qs.get_ohlcv_batch(["600000"], "2026-09-16", "2026-09-16", period="1m")
    assert len(batch["600000"]) == 2


@pytest.mark.asyncio
async def test_stock_info_and_universe(stock_info_sample, market):
    docs = [dict(d) for d in (stock_info_sample.get("sample") or [])]
    market.stock_info_rows = docs
    qs = DataQueryService()
    code = docs[0]["code"]
    info, src = await qs.get_stock_info(code)
    assert info["code"] == code
    assert src == SOURCE_LABEL
    all_docs, src2 = await qs.get_all_stocks()
    assert len(all_docs) == len(docs)
    assert src2 == SOURCE_LABEL
    with pytest.raises(ValueError):
        await qs.get_stock_info("999999")


@pytest.mark.asyncio
async def test_sector_list_and_members(sector_list_sample, market):
    docs = [dict(d) for d in (sector_list_sample.get("sample") or [])]
    for d in docs:
        d.setdefault("source", "xtquant")
        d.setdefault("stocks", ["603201"])
    market.sectors = docs
    qs = DataQueryService()
    sectors, src = await qs.get_sector_list("SW2")
    assert src == SOURCE_LABEL
    assert sectors
    all_sectors, _ = await qs.get_sector_list(None)
    assert len(all_sectors) >= len(sectors)
    code = docs[0]["sector_code"]
    members, _ = await qs.get_sector_stocks(code)
    assert members == sorted(docs[0]["stocks"])
    batch = await qs.get_sector_stocks_batch([code])
    assert batch[code] == sorted(docs[0]["stocks"])
    assert await qs.get_sector_stocks_batch([]) == {}


@pytest.mark.asyncio
async def test_factor_market_from_dump(factor):
    path = FIXTURE_DIR / "factor_raw_20240102.json"
    if not path.is_file():
        pytest.skip("缺少因子原始值")
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    factor.market = {"2024-01-02": raw["market"]}
    qs = DataQueryService()
    doc = await qs.get_factor_market("2024-01-02")
    assert doc["index_code"] == "399300"
    assert doc["trade_date"] == "2024-01-02"


@pytest.mark.asyncio
async def test_factor_layers_and_empty_lhb(factor, market):
    factor.factor_sectors = [{"trade_date": "2024-01-02", "sector_code": "SW2出版"}]
    factor.factor_dragons = [
        {"trade_date": "2024-01-02", "code": "601921", "sector_code": "SW2出版"}
    ]
    factor.factor_forces = [
        {"trade_date": "2024-01-02", "code": "601921", "fcoop1_main_net_ratio": 0.1}
    ]
    market.lhb_rows_data = []
    market.capital_flow_rows_data = []
    qs = DataQueryService()
    secs = await qs.get_factor_sectors("2024-01-02")
    assert secs[0]["sector_code"] == "SW2出版"
    dragons = await qs.get_factor_dragons("2024-01-02", sector_codes=["SW2出版"])
    assert dragons[0]["code"] == "601921"
    forces = await qs.get_factor_forces("2024-01-02")
    assert forces[0]["code"] == "601921"
    assert forces[0]["fcoop1_main_net_ratio"] == 0.1
    assert await qs.get_lhb("603201", "2024-01-02") is None
    assert await qs.get_lhb_recent("603201", "2024-01-02", days=0) == []
    with pytest.raises(ValueError):
        await qs.get_capital_flow("603201", "2024-01-02")


@pytest.mark.asyncio
async def test_capital_flow_and_lhb_from_live_dump(market):
    live = FIXTURE_DIR / "live_calc_20240102.json"
    if not live.is_file():
        pytest.skip("缺少资金流夹具")
    with open(live, encoding="utf-8") as f:
        payload = json.load(f)
    flow_docs = []
    for _code, docs in (payload.get("flow") or {}).items():
        flow_docs.extend(dict(d) for d in docs)
    if not flow_docs:
        pytest.skip("资金流夹具为空")
    market.capital_flow_rows_data = flow_docs
    market.ohlcv = [
        {"code": "399300", "trade_date": day, "period": "D", "close": 1.0}
        for day in (
            "2023-12-19", "2023-12-20", "2023-12-21", "2023-12-22", "2023-12-25",
            "2023-12-26", "2023-12-27", "2023-12-28", "2023-12-29", "2024-01-02",
        )
    ]
    market.lhb_rows_data = [
        {"code": "603201", "trade_date": "2024-01-02", "source": "xtquant"},
        {"code": "603201", "trade_date": "2023-12-01", "source": "xtquant"},
    ]
    qs = DataQueryService()
    doc, src = await qs.get_capital_flow("603201", "2024-01-02")
    assert src == SOURCE_LABEL
    assert doc["code"] == "603201"
    recent = await qs.get_capital_flow_recent_days(["603201", "000060"], "2024-01-02", days=5)
    assert "603201" in recent
    ranged = await qs.get_capital_flow_range(["603201"], "2023-12-01", "2024-01-02")
    assert "603201" in ranged
    assert await qs.get_capital_flow_range([], "2024-01-01", "2024-01-02") == {}
    lhb = await qs.get_lhb("603201", "2024-01-02")
    assert lhb["code"] == "603201"
    recent_lhb = await qs.get_lhb_recent("603201", "2024-01-02", days=10)
    assert [row["trade_date"] for row in recent_lhb] == ["2024-01-02"]
    batch = await qs.batch_get_lhb(["603201", "000060"], "2024-01-02")
    assert batch["603201"] is not None
    assert batch["000060"] is None
    assert await qs.batch_get_lhb([], "2024-01-02") == {}
    batch_r = await qs.batch_get_lhb_recent(["603201"], "2024-01-02", days=5)
    assert batch_r["603201"]
    assert await qs.batch_get_lhb_recent(["603201"], "2024-01-02", days=0) == {}


@pytest.mark.asyncio
async def test_get_factor_dragons_filter(factor):
    factor.factor_dragons = [
        {"trade_date": "2024-01-02", "code": "603201", "sector_code": "SW2汽车零部件"},
        {"trade_date": "2024-01-02", "code": "000060", "sector_code": "SW2工业金属"},
    ]
    qs = DataQueryService()
    docs = await qs.get_factor_dragons("2024-01-02", sector_codes=["SW2汽车零部件"])
    assert [d["code"] for d in docs] == ["603201"]
    all_docs = await qs.get_factor_dragons("2024-01-02")
    assert {d["code"] for d in all_docs} == {"603201", "000060"}


@pytest.mark.asyncio
async def test_ohlcv_batch_windows_and_empty(stock_ohlcv_docs, market):
    market.ohlcv = [dict(d) for d in stock_ohlcv_docs]
    qs = DataQueryService()
    inverted = await qs.get_ohlcv_batch(["603201"], "2024-06-01", "2024-01-01")
    assert inverted == {}
    weekly = await qs.get_ohlcv_batch(["603201"], "2024-01-02", "2024-01-16", period="weekly")
    assert weekly == {}
    batch = await qs.get_ohlcv_batch(
        ["603201", "000060"],
        "2024-01-02",
        "2024-06-14",
        batch_size=1,
        date_chunk_days=30,
        query_concurrency=0,
    )
    assert "603201" in batch
    assert "000060" in batch


@pytest.mark.asyncio
async def test_ohlcv_frame_and_batch_query_error(hs300_rows, market, monkeypatch):
    market.ohlcv = [dict(r) for r in hs300_rows]
    row = next(r for r in hs300_rows if r["trade_date"] == "2024-01-02")
    qs = DataQueryService()
    df, _ = await qs.get_ohlcv("399300", "2024-01-02", "2024-01-02")
    assert float(df.iloc[0]["close"]) == float(row["close"])

    import zstock.data_management.stores.market_store as ms

    async def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(ms, "ohlcv_batch_chunk", _boom)
    with pytest.raises(ValueError, match="get_ohlcv_batch"):
        await qs.get_ohlcv_batch(["603201"], "2024-01-02", "2024-01-02")


@pytest.mark.asyncio
async def test_empty_universe_raises_value_error(market):
    market.stock_info_rows = []
    qs = DataQueryService()
    with pytest.raises(ValueError, match="get_all_stocks"):
        await qs.get_all_stocks()


@pytest.mark.asyncio
async def test_capital_flow_edge_and_errors(market, monkeypatch):
    live = FIXTURE_DIR / "live_calc_20240102.json"
    if not live.is_file():
        pytest.skip("缺少资金流夹具")
    with open(live, encoding="utf-8") as f:
        payload = json.load(f)
    docs = [dict(d) for d in payload["flow"]["000060"]]
    market.capital_flow_rows_data = docs
    qs = DataQueryService()
    doc, _ = await qs.get_capital_flow("000060", "20240102")
    assert doc["code"] == "000060"
    assert await qs.get_capital_flow_recent_days([], "2024-01-02") == {}
    assert await qs.get_capital_flow_recent_days(["000060"], "2024-01-02", days=0) == {}
    with pytest.raises(ValueError, match="非法 end_date"):
        await qs.get_capital_flow_recent_days(["000060"], "bad-date", days=5)
    recent = await qs.get_capital_flow_recent_days(["000060"], "2024-01-02", days=3)
    assert len(recent["000060"]) == 3
    dates = [d["trade_date"] for d in recent["000060"]]
    assert dates == sorted(dates)
    assert await qs.get_capital_flow_range(["000060"], "2024-06-01", "2024-01-01") == {}
    ranged = await qs.get_capital_flow_range(
        ["000060"],
        "2023-12-01",
        "2024-01-02",
        query_concurrency=0,
        date_chunk_days=10,
    )
    assert ranged["000060"]
    assert [d["trade_date"] for d in ranged["000060"]] == sorted(
        d["trade_date"] for d in ranged["000060"]
    )

    import zstock.data_management.stores.market_store as ms

    async def _boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(ms, "capital_flow_one", _boom)
    with pytest.raises(ValueError, match="get_capital_flow"):
        await qs.get_capital_flow("000060", "2024-01-02")
    monkeypatch.setattr(ms, "capital_flow_rows", _boom)
    with pytest.raises(RuntimeError):
        await qs.get_capital_flow_recent_days(["000060"], "2024-01-02")
    with pytest.raises(RuntimeError):
        await qs.get_capital_flow_range(["000060"], "2024-01-01", "2024-01-02")


@pytest.mark.asyncio
async def test_storage_errors_are_translated(market, monkeypatch):
    import zstock.data_management.stores.market_store as ms

    async def _boom(*a, **k):
        raise RuntimeError("db down")

    for fn in (
        "stock_info",
        "all_stocks",
        "capital_flow_one",
        "sector_list",
        "sector_members",
        "sector_members_batch",
    ):
        monkeypatch.setattr(ms, fn, _boom)
    qs = DataQueryService()
    # get_stock_info 不包装底层异常，直接向上抛
    with pytest.raises(RuntimeError, match="db down"):
        await qs.get_stock_info("603201")
    with pytest.raises(ValueError, match="get_all_stocks"):
        await qs.get_all_stocks()
    with pytest.raises(ValueError, match="get_capital_flow"):
        await qs.get_capital_flow("000060", "2024-01-02")
    with pytest.raises(ValueError, match="get_sector_list"):
        await qs.get_sector_list("SW2")
    with pytest.raises(ValueError, match="get_sector_stocks"):
        await qs.get_sector_stocks("SW2出版")
    with pytest.raises(ValueError, match="get_sector_stocks_batch"):
        await qs.get_sector_stocks_batch(["SW2出版"])

    # 龙虎榜：查询异常按无数据口径吞掉，不向上抛
    monkeypatch.setattr(ms, "lhb_one", _boom)
    monkeypatch.setattr(ms, "lhb_rows", _boom)
    assert await qs.get_lhb("603201", "2024-01-02") is None
    assert await qs.get_lhb_recent("603201", "2024-01-02") == []
    assert await qs.get_lhb_recent("603201", "not-a-date") == []
    batch = await qs.batch_get_lhb(["603201"], "2024-01-02")
    assert batch["603201"] is None
    recent = await qs.batch_get_lhb_recent(["603201"], "2024-01-02")
    assert recent["603201"] == []
    empty_date = await qs.batch_get_lhb_recent(["603201"], "not-a-date")
    assert empty_date["603201"] == []


@pytest.mark.asyncio
async def test_empty_store_result_semantics(market):
    qs = DataQueryService()
    sectors, src = await qs.get_sector_list(None)
    assert sectors == []
    assert src == SOURCE_LABEL
    with pytest.raises(ValueError, match="get_sector_stocks"):
        await qs.get_sector_stocks("SW2出版")
    assert await qs.get_sector_stocks_batch(["SW2出版"]) == {}


def test_get_data_query_service_singleton(monkeypatch):
    import zstock.data_management.query_service as qs_mod

    monkeypatch.setattr(qs_mod.DataQueryService, "_instance", None)
    a = qs_mod.get_data_query_service()
    b = qs_mod.get_data_query_service()
    assert a is b
    assert isinstance(a, DataQueryService)


@pytest.mark.asyncio
async def test_get_fundamental_asof_uses_announce_date(market):
    market.pershare_rows_data = [
        {"code": "603201", "ann_date": "2024-03-01", "bps": 4.0},
        {"code": "603201", "ann_date": "2024-06-01", "bps": 5.0},
        {"code": "603201", "ann_date": "2023-08-01", "bps": 0},
        {"code": "000060", "ann_date": "2024-01-15", "bps": 2.5},
    ]
    market.holder_rows_data = [
        {"code": "603201", "ann_date": "2023-04-01", "end_date": "2023-03-31", "shareholder": 100.0},
        {"code": "603201", "ann_date": "2023-08-20", "end_date": "2023-06-30", "shareholder": 80.0},
        {"code": "603201", "ann_date": "2024-04-20", "end_date": "2024-03-31", "shareholder": 120.0},
    ]
    qs = DataQueryService()
    early = await qs.get_fundamental_asof("2024-01-02")
    assert "bps" not in early["603201"]
    assert early["603201"]["holder_change"] == pytest.approx((80.0 - 100.0) / 100.0)
    assert "000060" not in early
    mid = await qs.get_fundamental_asof("2024-03-15")
    assert mid["603201"]["bps"] == 4.0
    assert mid["603201"]["holder_change"] == pytest.approx((80.0 - 100.0) / 100.0)
    later = await qs.get_fundamental_asof("20240601")
    assert later["603201"]["bps"] == 5.0
    assert later["603201"]["holder_change"] == pytest.approx((120.0 - 80.0) / 80.0)
    assert later["000060"]["bps"] == 2.5
