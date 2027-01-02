"""影子账存储兼容层 UT（PostgreSQL 后端）。

``zstock.data_management.shadow_store`` 是同步兼容薄层：参数校验 + 异常兜底，
真正读写委托给 ``stores.shadow_store``（表 ``shadow_snapshots`` /
``shadow_receipts``）。这里在**仓储函数**层注入内存 ``FakeShadowStore``
（``install(monkeypatch)`` 替换 ``stores.shadow_store`` 的全部函数），验证每个
对外接口的正常路径、边界与异常收敛，不连真实库、不碰策略逻辑。
"""
from __future__ import annotations

from typing import Any, Dict

import pytest

from test.shadow_store_fake import FakeShadowStore
from zstock.data_management import shadow_store as ss


class _BoomStore(FakeShadowStore):
    """每个 ``*_sync`` 仓储读写都抛错，模拟数据库不可用。"""

    def __getattribute__(self, name: str) -> Any:
        if name.endswith("_sync"):
            def _boom(*_a, **_k):
                raise RuntimeError("pg down")

            return _boom
        return object.__getattribute__(self, name)


@pytest.fixture
def store(monkeypatch) -> FakeShadowStore:
    return FakeShadowStore().install(monkeypatch)


# ---- 快照写入 / 读取 --------------------------------------------------------
def test_save_snapshot_upsert_and_load(store):
    assert ss.save_snapshot(
        {"trade_date": "2026-12-10", "holdings": [{"code": "511090"}]}
    ) is True
    assert "2026-12-10" in store.snapshots

    # 同一交易日 upsert 覆盖，不产生第二份
    assert ss.save_snapshot({"trade_date": "2026-12-10", "holdings": []}) is True
    assert store.snapshots["2026-12-10"]["holdings"] == []
    assert len(store.snapshots) == 1

    loaded = ss.load_snapshot("2026-12-10")
    assert "_id" not in loaded
    assert loaded["trade_date"] == "2026-12-10"

    # db 为过渡兼容参数，传任意值都被忽略
    assert ss.load_snapshot("2026-12-10", db=object())["trade_date"] == "2026-12-10"


def test_save_snapshot_rejects_missing_day_and_truncates_timestamp(store):
    assert ss.save_snapshot({"holdings": []}) is False
    assert ss.save_snapshot({"trade_date": "   "}) is False
    assert store.snapshots == {}

    # 带时分的时间戳按前 10 位交易日入库
    assert ss.save_snapshot({"trade_date": "2026-12-10T09:30:00"}) is True
    assert "2026-12-10" in store.snapshots


def test_load_snapshot_empty_or_missing(store):
    assert ss.load_snapshot("") == {}
    assert ss.load_snapshot(None) == {}
    assert ss.load_snapshot("2026-01-01") == {}


# ---- 快照列表 / 最新 / 上一份 -----------------------------------------------
def test_list_snapshots_sorted_ascending(store):
    for day in ("2026-12-15", "2026-12-10", "2026-12-12"):
        ss.save_snapshot({"trade_date": day})
    out = ss.list_snapshots()
    assert [s["trade_date"] for s in out] == ["2026-12-10", "2026-12-12", "2026-12-15"]
    assert all("_id" not in s for s in out)


def test_latest_snapshot_with_before_and_previous(store):
    for day in ("2026-12-10", "2026-12-12", "2026-12-15"):
        ss.save_snapshot({"trade_date": day})
    assert ss.latest_snapshot()["trade_date"] == "2026-12-15"
    assert ss.latest_snapshot(before="2026-12-15")["trade_date"] == "2026-12-12"
    # before 严格早于：最早的快照之前没有上一份
    assert ss.latest_snapshot(before="2026-12-10") == {}
    assert ss.previous_snapshot("2026-12-15")["trade_date"] == "2026-12-12"


# ---- 调仓回执 ---------------------------------------------------------------
def test_receipts_upsert_load_list(store):
    assert ss.save_receipt({"snapshot_date": "2026-12-15", "status": "success"}) is True
    assert ss.save_receipt({"snapshot_date": "   "}) is False
    assert ss.save_receipt({"snapshot_date": "2026-12-14", "status": "pending"}) is True
    assert ss.load_receipt("2026-12-15")["status"] == "success"
    assert ss.load_receipt("") == {}
    assert [r["snapshot_date"] for r in ss.list_receipts()] == ["2026-12-14", "2026-12-15"]

    # 同日回执覆盖
    ss.save_receipt({"snapshot_date": "2026-12-15", "status": "failed"})
    assert ss.load_receipt("2026-12-15")["status"] == "failed"
    assert "_id" not in ss.load_receipt("2026-12-15")


def test_receipt_delete_and_patch(store):
    ss.save_receipt({"snapshot_date": "2026-12-15", "status": "success", "by_code": {"600000": 1}})
    ss.save_receipt({"snapshot_date": "2026-12-16", "execution_date": "2026-12-16"})

    # patch 只合并顶层键，不动已有 by_code/status
    assert ss.patch_receipt("2026-12-15", {"postmarket_at": "18:00", "status": "x"}) is True
    doc = ss.load_receipt("2026-12-15")
    assert doc["postmarket_at"] == "18:00" and doc["status"] == "x"
    assert doc["by_code"] == {"600000": 1}
    assert ss.patch_receipt("", {"x": 1}) is False

    # delete 按 snapshot_date / execution_date 命中
    assert ss.delete_receipts("2026-12-16") == 1
    assert "2026-12-16" not in store.receipts
    assert ss.delete_receipts("2026-12-15") == 1
    assert store.receipts == {}


# ---- 异常收敛：任一存储异常都不能打断调用方 --------------------------------
def test_storage_errors_are_contained(monkeypatch):
    _BoomStore().install(monkeypatch)
    assert ss.save_snapshot({"trade_date": "2026-12-10"}) is False
    try:
        ss.load_snapshot("2026-12-10")
        raise AssertionError("读库失败不应返回空快照")
    except ss.SnapshotReadError:
        pass
    try:
        ss.list_snapshots()
        raise AssertionError("读库失败不应返回空列表")
    except ss.SnapshotReadError:
        pass
    try:
        ss.latest_snapshot()
        raise AssertionError("读库失败不应返回空快照")
    except ss.SnapshotReadError:
        pass
    try:
        ss.previous_snapshot("2026-12-10")
        raise AssertionError("读库失败不应返回空快照")
    except ss.SnapshotReadError:
        pass
    assert ss.save_receipt({"snapshot_date": "2026-12-10"}) is False
    assert ss.load_receipt("2026-12-10") == {}
    assert ss.list_receipts() == []
    assert ss.delete_receipts("2026-12-10") == 0
    assert ss.patch_receipt("2026-12-10", {"status": "x"}) is False


def test_store_returns_none_is_normalized(monkeypatch):
    """仓储对不存在返回 None，薄层统一收敛成 {} / []。"""
    fake = FakeShadowStore()
    fake.install(monkeypatch)
    assert ss.load_snapshot("2026-01-02") == {}
    assert ss.latest_snapshot() == {}
    assert ss.load_receipt("2026-01-02") == {}
