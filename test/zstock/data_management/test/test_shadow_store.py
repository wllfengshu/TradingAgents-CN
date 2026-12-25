"""影子账 MongoDB 存储层独立 UT（2026-12-19 迁库核心）。

shadow_store 是影子账从磁盘 JSON 迁到 MongoDB 后的统一读写层，被 collectors /
live_target / shadow router / performance / orders 等 7 处消费。这里用内存
FakeShadowDB 注入 _db_override，直接验证每个对外接口的正常路径、边界与异常
收敛，不依赖真实 Mongo、不碰策略逻辑。
"""
from __future__ import annotations

import pytest

from test.shadow_store_fake import FakeShadowDB
from zstock.data_management import shadow_store as ss


@pytest.fixture
def db(monkeypatch):
    d = FakeShadowDB()
    monkeypatch.setattr(ss, "_db_override", d)
    return d


# ---- 快照写入 / 读取 --------------------------------------------------------
def test_save_snapshot_upsert_and_load_strips_id(db):
    assert ss.save_snapshot({"trade_date": "2026-12-10", "holdings": [{"code": "511090"}]}, db=db) is True
    col = db[ss.COL_SNAPSHOTS]
    assert "2026-12-10" in col.docs
    assert col.docs["2026-12-10"]["_id"] == "2026-12-10"

    # 同一交易日 upsert 覆盖，不产生第二份
    assert ss.save_snapshot({"trade_date": "2026-12-10", "holdings": []}, db=db) is True
    assert col.docs["2026-12-10"]["holdings"] == []
    assert len(col.docs) == 1

    loaded = ss.load_snapshot("2026-12-10", db=db)
    assert "_id" not in loaded
    assert loaded["trade_date"] == "2026-12-10"


def test_save_snapshot_rejects_missing_day_and_truncates_timestamp(db):
    assert ss.save_snapshot({"holdings": []}, db=db) is False
    assert ss.save_snapshot({"trade_date": "   "}, db=db) is False
    assert db[ss.COL_SNAPSHOTS].docs == {}

    # 带时分的时间戳按前 10 位交易日入库
    assert ss.save_snapshot({"trade_date": "2026-12-10T09:30:00"}, db=db) is True
    assert "2026-12-10" in db[ss.COL_SNAPSHOTS].docs


def test_load_snapshot_empty_or_missing(db):
    assert ss.load_snapshot("", db=db) == {}
    assert ss.load_snapshot(None, db=db) == {}
    assert ss.load_snapshot("2026-01-01", db=db) == {}


# ---- 快照列表 / 最新 / 上一份 -----------------------------------------------
def test_list_snapshots_sorted_ascending_and_stripped(db):
    for day in ("2026-12-15", "2026-12-10", "2026-12-12"):
        ss.save_snapshot({"trade_date": day}, db=db)
    out = ss.list_snapshots(db=db)
    assert [s["trade_date"] for s in out] == ["2026-12-10", "2026-12-12", "2026-12-15"]
    assert all("_id" not in s for s in out)


def test_latest_snapshot_with_before_and_previous(db):
    for day in ("2026-12-10", "2026-12-12", "2026-12-15"):
        ss.save_snapshot({"trade_date": day}, db=db)
    assert ss.latest_snapshot(db=db)["trade_date"] == "2026-12-15"
    assert ss.latest_snapshot(before="2026-12-15", db=db)["trade_date"] == "2026-12-12"
    # before 严格早于：最早的快照之前没有上一份
    assert ss.latest_snapshot(before="2026-12-10", db=db) == {}
    assert ss.previous_snapshot("2026-12-15", db=db)["trade_date"] == "2026-12-12"


# ---- 调仓回执 ---------------------------------------------------------------
def test_receipts_upsert_load_list(db):
    assert ss.save_receipt({"snapshot_date": "2026-12-15", "status": "success"}, db=db) is True
    assert ss.save_receipt({"snapshot_date": "   "}, db=db) is False
    assert ss.save_receipt({"snapshot_date": "2026-12-14", "status": "pending"}, db=db) is True
    assert ss.load_receipt("2026-12-15", db=db)["status"] == "success"
    assert ss.load_receipt("", db=db) == {}
    assert [r["snapshot_date"] for r in ss.list_receipts(db=db)] == ["2026-12-14", "2026-12-15"]

    # 同日回执覆盖
    ss.save_receipt({"snapshot_date": "2026-12-15", "status": "failed"}, db=db)
    assert ss.load_receipt("2026-12-15", db=db)["status"] == "failed"
    assert "_id" not in ss.load_receipt("2026-12-15", db=db)


# ---- 异常收敛：任一存储异常都不能打断调用方 --------------------------------
def test_storage_errors_are_contained(monkeypatch):
    class BoomDB:
        def __getitem__(self, name):
            raise RuntimeError("mongo down")

    boom = BoomDB()
    assert ss.save_snapshot({"trade_date": "2026-12-10"}, db=boom) is False
    assert ss.load_snapshot("2026-12-10", db=boom) == {}
    assert ss.list_snapshots(db=boom) == []
    assert ss.latest_snapshot(db=boom) == {}
    assert ss.save_receipt({"snapshot_date": "2026-12-10"}, db=boom) is False
    assert ss.load_receipt("2026-12-10", db=boom) == {}
    assert ss.list_receipts(db=boom) == []


def test_get_db_prefers_override(monkeypatch):
    d = FakeShadowDB()
    monkeypatch.setattr(ss, "_db_override", d)
    assert ss._get_db() is d


def test_strip_id_handles_none_and_empty():
    assert ss._strip_id(None) == {}
    assert ss._strip_id({}) == {}
    assert ss._strip_id({"_id": "x", "trade_date": "2026-12-10"}) == {"trade_date": "2026-12-10"}
