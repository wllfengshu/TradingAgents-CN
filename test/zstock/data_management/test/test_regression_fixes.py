"""2026-12-27 审查缺陷回归（真实 PG 测试库 zstock_ut，由 test/conftest.py 锁定）。

覆盖：
1. order_store._day_cond：created_at 为 +08/UTC 混合文本时按上海自然日归属（不再跨日重复命中）；
2. bulk.upsert_rows/insert_rows/copy_rows：非法标识符拒绝 + 正常读写路径；
3. capital_flow 4 个派生占比列持久化（NaN/Inf → NULL）；
4. stock_info list_date/delist_date 列可用；
5. migrate_runner.applied_versions 不再吞异常。
"""
from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

from zstock.data_management.db import bulk, migrate_runner
from zstock.data_management.db.connection import execute, fetch_all
from zstock.data_management.db.errors import DuplicateRecordError
from zstock.data_management.stores import market_store, order_store, system_store

_DAY_ORDERS = [
    "UT-20261227-A",  # 12-27 20:30 +08 → 上海 12-27（旧实现会同时命中 12-28）
    "UT-20261227-B",  # 12-27 15:59:59 +08 → 上海 12-27
    "UT-20261228-C",  # 12-28 00:05 +08 → 上海 12-28
    "UT-20261228-D",  # 12-27 20:30 UTC → 上海 12-28 04:30
    "UT-20261227-E",  # 12-27 16:00:00 +08 边界 → 上海 12-27
]


def _clean_orders() -> None:
    execute("DELETE FROM orders WHERE order_id = ANY(%s::text[])", (_DAY_ORDERS,))


def _put_order(order_id: str, created_at: str) -> None:
    payload = {"order_id": order_id, "created_at": created_at}
    execute(
        "INSERT INTO orders (order_id, payload) VALUES (%s, %s::jsonb) "
        "ON CONFLICT (order_id) DO UPDATE SET payload = EXCLUDED.payload",
        (order_id, json.dumps(payload)),
    )


def test_orders_on_day_uses_shanghai_calendar_not_text_window():
    _clean_orders()
    try:
        for oid, ts in (
            (_DAY_ORDERS[0], "2026-12-27T20:30:00.651376+08:00"),
            (_DAY_ORDERS[1], "2026-12-27T15:59:59+08:00"),
            (_DAY_ORDERS[2], "2026-12-28T00:05:00+08:00"),
            (_DAY_ORDERS[3], "2026-12-27T20:30:00+00:00"),
            (_DAY_ORDERS[4], "2026-12-27T16:00:00+08:00"),
        ):
            _put_order(oid, ts)

        def _ids(day: str):
            rows = order_store.orders_on_day_sync(day)
            return {r["order_id"] for r in rows if r.get("order_id") in _DAY_ORDERS}

        day27 = _ids("2026-12-27")
        day28 = _ids("2026-12-28")
        assert day27 == {_DAY_ORDERS[0], _DAY_ORDERS[1], _DAY_ORDERS[4]}
        assert day28 == {_DAY_ORDERS[2], _DAY_ORDERS[3]}
        assert not (day27 & day28)
        # count / delete / list_orders 同口径
        assert order_store.count_orders_on_day_sync("2026-12-27") == len(
            order_store.orders_on_day_sync("2026-12-27")
        )
        listed = order_store.list_orders_sync(trade_date="2026-12-27", limit=1000)
        listed_ids = {r.get("order_id") for r in listed}
        assert {_DAY_ORDERS[0], _DAY_ORDERS[1], _DAY_ORDERS[4]} <= listed_ids
        assert not ({_DAY_ORDERS[2], _DAY_ORDERS[3]} & listed_ids)
    finally:
        _clean_orders()


def test_bulk_rejects_invalid_identifiers():
    with pytest.raises(ValueError):
        bulk.upsert_rows("orders; DROP TABLE orders", ["order_id"], [("x",)], conflict_columns=["order_id"])
    with pytest.raises(ValueError):
        bulk.insert_rows("orders", ["bad col"], [("x",)])
    with pytest.raises(ValueError):
        bulk.upsert_rows("orders", ["order_id"], [("x",)], conflict_columns=["order_id--"])
    with pytest.raises(ValueError):
        bulk.copy_rows("orders", ["order_id", "1bad"], [("x", "y")])
    with pytest.raises(ValueError):
        system_store._safe_table_for_literal("1bad")


def test_bulk_upsert_insert_copy_roundtrip():
    tbl = "_ut_bulk_probe"
    execute(f"DROP TABLE IF EXISTS {tbl}")
    execute(f"CREATE TABLE {tbl} (id int PRIMARY KEY, v text)")
    try:
        assert bulk.upsert_rows(tbl, ["id", "v"], [(1, "a"), (2, "b")], conflict_columns=["id"]) == 2
        assert bulk.upsert_rows(tbl, ["id", "v"], [(2, "c")], conflict_columns=["id"]) == 1
        assert bulk.insert_rows(tbl, ["id", "v"], [(3, "d")]) == 1
        with pytest.raises(DuplicateRecordError):
            bulk.insert_rows(tbl, ["id", "v"], [(3, "x")])
        assert bulk.copy_rows(tbl, ["id", "v"], [(4, "e")]) == 1
        rows = fetch_all(f"SELECT id, v FROM {tbl} ORDER BY id")
        assert [(r["id"], r["v"]) for r in rows] == [(1, "a"), (2, "c"), (3, "d"), (4, "e")]
    finally:
        execute(f"DROP TABLE IF EXISTS {tbl}")


def test_capital_flow_derived_columns_persisted():
    cols = set(system_store.table_columns_sync("capital_flow"))
    assert {"main_net_ratio", "main_net_pct", "xl_net_ratio", "xl_net_pct"} <= cols
    rec = {
        "code": "999991",
        "trade_date": "2026-12-27",
        "period": "D",
        "name": "回归测试",
        "main_net": 100.0,
        "turnover": 1000.0,
        "main_net_ratio": 0.1,
        "main_net_pct": 10.0,
        "xl_net_ratio": float("nan"),
        "xl_net_pct": float("inf"),
        "updated_at": "2026-12-27T12:00:00+08:00",
    }
    execute(
        "DELETE FROM capital_flow WHERE code = %s AND trade_date = %s::date AND period = %s",
        ("999991", "2026-12-27", "D"),
    )
    try:
        market_store.upsert_capital_flow_records_sync([rec])
        row = market_store.capital_flow_one_sync("999991", "2026-12-27", "D")
        assert row is not None
        assert row["main_net_ratio"] == pytest.approx(0.1)
        assert row["main_net_pct"] == pytest.approx(10.0)
        assert row["xl_net_ratio"] is None
        assert row["xl_net_pct"] is None
        assert row["name"] == "回归测试"
    finally:
        execute(
            "DELETE FROM capital_flow WHERE code = %s AND trade_date = %s::date AND period = %s",
            ("999991", "2026-12-27", "D"),
        )


def test_stock_info_date_columns_available():
    cols = system_store.table_columns_sync("stock_info")
    assert "list_date" in cols and "delist_date" in cols
    execute("DELETE FROM stock_info WHERE code = %s", ("999992",))
    try:
        execute(
            "INSERT INTO stock_info (code, name, is_mainboard, is_st, list_date, delist_date) "
            "VALUES (%s, %s, true, false, %s::date, NULL)",
            ("999992", "回归测试", "2020-01-02"),
        )
        got = market_store.stock_info_sync("999992")
        assert got["list_date"] == "2020-01-02"
        assert got["delist_date"] is None
        codes = {d["code"] for d in market_store.all_stocks_sync()}
        assert "999992" in codes
    finally:
        execute("DELETE FROM stock_info WHERE code = %s", ("999992",))


def test_applied_versions_and_schema_status_no_swallow():
    versions = migrate_runner.applied_versions()
    assert "004_capital_flow_derived_and_stock_info_dates.sql" in versions
    assert migrate_runner.apply_schema() == []
    status = {r["version"]: r["applied"] for r in migrate_runner.schema_status()}
    assert status["004_capital_flow_derived_and_stock_info_dates.sql"] is True


def test_applied_versions_propagates_connection_failure(monkeypatch):
    @contextmanager
    def _boom():
        raise ConnectionError("pg down")
        yield  # pragma: no cover

    monkeypatch.setattr(migrate_runner, "connection", _boom)
    with pytest.raises(ConnectionError):
        migrate_runner.applied_versions()
