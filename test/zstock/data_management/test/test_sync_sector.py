"""sync_sector：stockdb 板块快照同步到 PostgreSQL（source=stockdb）的离线单测。

覆盖归一化、去重、replace_sector_source 只替换 stockdb 源（绝不动 xtquant 文档）、
异常路径与 CLI main。
"""

from __future__ import annotations

import argparse
from types import SimpleNamespace

import pytest

from test.store_fakes import FakeMarketStore
from zstock.data_management.script import sync_sector as ss


def _stub_storage(monkeypatch):
    monkeypatch.setattr(
        "zstock.data_management.db.connection.init_storage", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "zstock.data_management.db.connection.close_storage", lambda *a, **k: None
    )


def _rows():
    return [
        {
            "code": "SW2电力",
            "name": "电力",
            "type": "SW2",
            "group": "申万二级",
            "category": "申万二级",
            "key": "板块:申万二级_电力:801740.SL",
            "symbols": ["600011", "600011.SH", "", "000061"],
        },
        {
            "code": "SW2电力",
            "name": "电力",
            "category": "申万二级",
            "symbols": ["600012"],
        },
        {"code": "", "name": "空代码", "symbols": ["600000"]},
        {"code": "SW2证券", "name": "", "symbols": ["600030"]},
        {
            "code": "SW2证券",
            "name": "证券",
            "category": "申万二级",
            "symbols": ["600030"],
        },
    ]


def test_normalize_docs_dedups_and_normalizes_symbols():
    docs = ss._normalize_docs(_rows())
    assert len(docs) == 2
    first = docs[0]
    assert first["sector_code"] == "SW2电力"
    assert first["source"] == "stockdb"
    assert first["stocks"] == ["600011", "000061"]
    assert first["raw_key"] == "板块:申万二级_电力:801740.SL"
    assert first["updated_at"] == first["stocks_updated_at"]
    assert docs[1]["sector_code"] == "SW2证券"
    assert docs[1]["stocks"] == ["600030"]


@pytest.mark.asyncio
async def test_sync_sector_from_stockdb_upserts_only_stockdb_and_prunes_stale(monkeypatch):
    _stub_storage(monkeypatch)
    store = FakeMarketStore().install(monkeypatch)
    store.sectors = [
        {"sector_code": "SW2电力", "source": "xtquant", "stocks": ["OLD"]},
        {"sector_code": "STALE_CODE", "source": "stockdb", "stocks": ["X"]},
    ]
    monkeypatch.setattr(ss, "_fetch_sector_rows", lambda: _rows())
    monkeypatch.setattr(ss, "_abort_checkpoint", lambda: None)

    summary = await ss.sync_sector_from_stockdb()
    assert summary["source"] == "stockdb"
    assert summary["total"] == 2
    assert summary["written"] == 2
    assert summary["deleted_stale"] == 1
    assert summary["stocks"] == 3
    assert summary["categories"] == {"申万二级": 2}

    docs = store.sectors
    assert len(docs) == 3  # 1 xtquant + 2 stockdb
    assert any(d["source"] == "xtquant" and d["stocks"] == ["OLD"] for d in docs)
    assert not any(d["sector_code"] == "STALE_CODE" for d in docs)
    power = next(d for d in docs if d["sector_code"] == "SW2电力" and d["source"] == "stockdb")
    assert set(power["stocks"]) == {"600011", "000061"}
    sec = next(d for d in docs if d["sector_code"] == "SW2证券" and d["source"] == "stockdb")
    assert sec["stocks"] == ["600030"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rows,message", [([], "板块表为空"), ([{"code": "", "name": ""}], "没有有效的 code/name")])
async def test_sync_sector_from_stockdb_rejects_empty_source(monkeypatch, rows, message):
    _stub_storage(monkeypatch)
    store = FakeMarketStore().install(monkeypatch)
    monkeypatch.setattr(ss, "_fetch_sector_rows", lambda: rows)
    monkeypatch.setattr(ss, "_abort_checkpoint", lambda: None)

    with pytest.raises(RuntimeError, match=message):
        await ss.sync_sector_from_stockdb()
    assert store.sectors == []


@pytest.mark.asyncio
async def test_main_closes_connections_even_on_failure(monkeypatch):
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(ss, "_parse_args", lambda argv=None: SimpleNamespace())
    closed = []

    def _close():
        closed.append(True)

    monkeypatch.setattr(
        "zstock.data_management.db.connection.close_storage", _close
    )

    async def _boom():
        raise RuntimeError("sync failed")

    monkeypatch.setattr(ss, "sync_sector_from_stockdb", _boom)
    with pytest.raises(RuntimeError, match="sync failed"):
        await ss.main([])
    assert closed == [True]

    async def _ok():
        return {"total": 1}

    monkeypatch.setattr(ss, "sync_sector_from_stockdb", _ok)
    assert await ss.main([]) == 0
    assert len(closed) == 2


@pytest.mark.asyncio
async def test_main_swallows_close_error(monkeypatch):
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(ss, "_parse_args", lambda argv=None: SimpleNamespace())

    def _close_boom():
        raise RuntimeError("close failed")

    monkeypatch.setattr(
        "zstock.data_management.db.connection.close_storage", _close_boom
    )

    async def _ok():
        return {"total": 1}

    monkeypatch.setattr(ss, "sync_sector_from_stockdb", _ok)
    assert await ss.main([]) == 0


def test_parse_args_ignores_unknown_flags():
    assert isinstance(ss._parse_args(["--unknown", "1"]), argparse.Namespace)


def test_fetch_sector_rows_uses_shared_client(monkeypatch):
    import zstock.common.utils.stockdb_utils as su

    seen = {}

    class FakeClient:
        def connect(self):
            seen["connect"] = True

        def get_sector_rows(self):
            return _rows()

    monkeypatch.setattr(su, "StockDbClient", FakeClient)
    assert ss._fetch_sector_rows() == _rows()
    assert seen == {"connect": True}
