"""龙虎榜同步（stockdb get_billboard_list）：按(代码,日期)合并多条上榜原因、
净买额占比计算、拉取失败传播。"""

from __future__ import annotations

import pytest

from test.store_fakes import FakeMarketStore
from zstock.data_management.script import sync_lhb


async def _noop(*_a, **_k):
    return None


def _stub_storage(monkeypatch):
    monkeypatch.setattr(
        "zstock.data_management.db.connection.init_storage", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "zstock.data_management.db.connection.close_storage", lambda *a, **k: None
    )


def test_aggregate_merges_multiple_reasons_same_day():
    """同一股票同一天命中多条"上榜原因"，买入/卖出/净额要累加，不是只留一条。"""
    rows = [
        {"code": "000062", "day": "2026-12-07", "reason": "日涨幅偏离值达7%的证券",
         "buy_value": 521368842.61, "sell_value": 414836868.7, "net_value": 106531973.91},
        {"code": "000062", "day": "2026-12-07", "reason": "连续三个交易日内,涨幅偏离值累计达20%的证券",
         "buy_value": 1143646853.07, "sell_value": 1202459350.46, "net_value": -58812497.39},
        {"code": "600000", "day": "2026-12-07", "reason": "日涨幅偏离值达7%的证券",
         "buy_value": 100.0, "sell_value": 50.0, "net_value": 50.0},
    ]
    docs = sync_lhb._aggregate_by_code_day(rows)
    by_key = {(d["code"], d["trade_date"]): d for d in docs}

    merged = by_key[("000062", "2026-12-07")]
    assert merged["buy_value"] == pytest.approx(521368842.61 + 1143646853.07)
    assert merged["sell_value"] == pytest.approx(414836868.7 + 1202459350.46)
    assert merged["net_value"] == pytest.approx(106531973.91 - 58812497.39)
    assert len(merged["reasons"]) == 2

    other = by_key[("600000", "2026-12-07")]
    assert other["buy_value"] == pytest.approx(100.0)
    assert other["net_buy_ratio"] == pytest.approx(50.0 / 150.0)


def test_aggregate_handles_empty_and_missing_fields():
    assert sync_lhb._aggregate_by_code_day([]) == []
    # 缺 code/day 的记录直接跳过，不产出一条 (None, None) 的脏文档
    assert sync_lhb._aggregate_by_code_day([{"reason": "x"}]) == []


def test_aggregate_zero_total_value_gives_zero_ratio_not_division_error():
    rows = [{"code": "600000", "day": "2026-12-07", "buy_value": 0.0, "sell_value": 0.0, "net_value": 0.0}]
    docs = sync_lhb._aggregate_by_code_day(rows)
    assert docs[0]["net_buy_ratio"] == 0.0


@pytest.mark.asyncio
async def test_sync_lhb_range_raises_when_fetch_fails(monkeypatch):
    def _boom(start, end):
        raise RuntimeError("网络超时")

    _stub_storage(monkeypatch)
    monkeypatch.setattr(sync_lhb, "_fetch_billboard_list", _boom)

    with pytest.raises(RuntimeError, match="龙虎榜拉取失败"):
        await sync_lhb.sync_lhb_range("2026-12-07", "2026-12-07")


@pytest.mark.asyncio
async def test_sync_lhb_range_writes_merged_docs(monkeypatch):
    rows = [
        {"code": "000062", "day": "2026-12-07", "reason": "r1",
         "buy_value": 100.0, "sell_value": 40.0, "net_value": 60.0},
    ]
    written_docs = []

    async def _fake_persist(docs):
        written_docs.extend(docs)
        return len(docs)

    _stub_storage(monkeypatch)
    monkeypatch.setattr(sync_lhb, "_fetch_billboard_list", lambda start, end: rows)
    monkeypatch.setattr(sync_lhb, "_persist_lhb_bulk", _fake_persist)

    result = await sync_lhb.sync_lhb_range("2026-12-07", "2026-12-07")
    assert result == {"written": 1, "total": 1}
    assert written_docs[0]["code"] == "000062"
    assert written_docs[0]["net_buy_ratio"] == pytest.approx(60.0 / 140.0)


@pytest.mark.asyncio
async def test_sync_lhb_range_empty_result_returns_zero(monkeypatch):
    _stub_storage(monkeypatch)
    monkeypatch.setattr(sync_lhb, "_fetch_billboard_list", lambda start, end: [])

    result = await sync_lhb.sync_lhb_range("2026-12-07", "2026-12-07")
    assert result == {"written": 0, "total": 0}


def test_today_and_to_float_edges():
    assert len(sync_lhb._today()) == 10
    assert sync_lhb._to_float("12.5") == 12.5
    assert sync_lhb._to_float("bad") is None
    assert sync_lhb._to_float(None) is None
    assert sync_lhb._to_float(float("nan")) is None


def test_fetch_billboard_list_uses_stockdb_client(monkeypatch):
    seen = {}

    class FakeClient:
        def connect(self):
            seen["connected"] = True

        def get_billboard_list(self, start, end):
            seen["range"] = (start, end)
            return [{"code": "000062", "day": "2026-12-07"}]

    monkeypatch.setattr("zstock.common.utils.stockdb_utils.StockDbClient", FakeClient)
    rows = sync_lhb._fetch_billboard_list("2026-12-01", "2026-12-07")
    assert seen == {"connected": True, "range": ("2026-12-01", "2026-12-07")}
    assert rows[0]["code"] == "000062"


def test_aggregate_fallback_date_and_invalid_numbers():
    rows = [
        {"code": "000062", "trade_date": "2026-12-07", "buy_value": "bad",
         "sell_value": float("nan"), "net_value": 10.0},
        {"code": "600000", "day": "2026-12-07", "buy_value": 20.0, "sell_value": 10.0,
         "net_value": -10.0},
    ]
    docs = sync_lhb._aggregate_by_code_day(rows)
    by_code = {d["code"]: d for d in docs}
    assert by_code["000062"]["net_buy_ratio"] == 0.0
    assert by_code["000062"]["buy_value"] == 0.0
    assert by_code["000062"]["reasons"] == []
    assert by_code["600000"]["net_buy_ratio"] == pytest.approx(-10.0 / 30.0)


@pytest.mark.asyncio
async def test_persist_lhb_bulk_upserts(monkeypatch):
    store = FakeMarketStore().install(monkeypatch)
    assert await sync_lhb._persist_lhb_bulk([]) == 0
    written = await sync_lhb._persist_lhb_bulk([
        {"code": "000062", "trade_date": "2026-12-07", "buy_value": 1.0},
        {"code": "600000", "trade_date": "2026-12-07", "buy_value": 2.0},
    ])
    assert written == 2
    by_code = {d["code"]: d for d in store.lhb_rows_data}
    assert set(by_code) == {"000062", "600000"}
    assert by_code["000062"]["buy_value"] == 1.0
    assert all(d.get("updated_at") is not None for d in store.lhb_rows_data)
    # 同日同码重复写入是 upsert（不新增行）
    assert await sync_lhb._persist_lhb_bulk([
        {"code": "000062", "trade_date": "2026-12-07", "buy_value": 9.0},
    ]) == 1
    assert len(store.lhb_rows_data) == 2
    assert {d["code"]: d for d in store.lhb_rows_data}["000062"]["buy_value"] == 9.0


def test_abort_checkpoint_import_error_ignored(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *a, **kw):
        if name == "zstock.common.job_context":
            raise ImportError("no job context")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    sync_lhb._abort_checkpoint()


def test_parse_args_defaults_and_explicit(monkeypatch):
    from datetime import datetime, timedelta

    monkeypatch.setattr(sync_lhb, "_today", lambda: "2026-12-15")
    args = sync_lhb._parse_args([])
    assert args.end == "2026-12-15"
    assert args.start == (datetime.now() - timedelta(days=15)).strftime("%Y-%m-%d")
    args = sync_lhb._parse_args(["--start", "2026-01-01", "--end", "2026-01-02", "--other", "x"])
    assert (args.start, args.end) == ("2026-01-01", "2026-01-02")


@pytest.mark.asyncio
async def test_main_success_and_close_error_ignored(monkeypatch):
    monkeypatch.setattr("zstock.common.logging_setup.setup_logging", lambda *a, **kw: None)
    seen = []

    async def ok_range(start, end):
        seen.append((start, end))
        return {"written": 1, "total": 1}

    def bad_close():
        raise RuntimeError("db not open")

    monkeypatch.setattr(sync_lhb, "sync_lhb_range", ok_range)
    monkeypatch.setattr(
        "zstock.data_management.db.connection.close_storage", bad_close
    )
    assert await sync_lhb.main(["--start", "2026-12-01", "--end", "2026-12-07"]) == 0
    assert seen == [("2026-12-01", "2026-12-07")]
