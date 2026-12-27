"""audit_db_completeness（PostgreSQL 版）：元数据探查、audit_one 各分支、
quick_completeness_check 与 main_async 的离线单测。

所有 SQL 都走模块级 `_q`，测试用 monkeypatch 替换 `_q`（或直接替换 `_columns` 等
上层函数）来断言生成的 SQL/参数与结果收敛，不连真实数据库。
"""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from zstock.data_management.script import audit_db_completeness as adc


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None),
        (datetime(2026, 7, 1), "2026-07-01"),
        (date(2026, 7, 1), "2026-07-01"),
        ("20260701", "2026-07-01"),
        ("2026-07-01", "2026-07-01"),
        ("  ", None),
        ("", None),
        (12345678, "1234-56-78"),
    ],
)
def test_as_ymd(value, expected):
    assert adc._as_ymd(value) == expected


# ---------------------------------------------------------------- 元数据探查


def test_storage_introspection_queries(monkeypatch):
    calls = []

    def fake_q(sql, params=(), *, timeout_ms=60_000):
        calls.append({"sql": sql, "params": list(params), "timeout_ms": timeout_ms})
        if "information_schema.columns" in sql:
            return [
                {"column_name": "code", "data_type": "character varying"},
                {"column_name": "trade_date", "data_type": "date"},
            ]
        if "indisprimary" in sql:
            return [{"col": "code"}, {"col": "trade_date"}]
        if "indisunique" in sql:
            return [
                {"index_name": "idx_code_date", "col": "code", "ord": 1},
                {"index_name": "idx_code_date", "col": "trade_date", "ord": 2},
                {"index_name": "idx_date", "col": "trade_date", "ord": 1},
            ]
        raise AssertionError(f"unexpected SQL: {sql}")

    monkeypatch.setattr(adc, "_q", fake_q)

    assert adc._columns("ohlcv") == {
        "code": "character varying",
        "trade_date": "date",
    }
    assert adc._primary_key("ohlcv") == ["code", "trade_date"]
    assert adc._unique_indexes("ohlcv") == {
        "idx_code_date": ["code", "trade_date"],
        "idx_date": ["trade_date"],
    }

    assert len(calls) == 3
    assert calls[0]["params"] == ["ohlcv"]
    assert "information_schema.columns" in calls[0]["sql"]
    assert "table_name = %s" in calls[0]["sql"]
    assert calls[1]["params"] == ["ohlcv"]
    assert "i.indisprimary" in calls[1]["sql"]
    assert calls[2]["params"] == ["ohlcv"]
    assert "x.indisunique" in calls[2]["sql"]


def test_unique_index_covers():
    idx = {
        "idx_a": ["code", "trade_date"],
        "idx_b": ["code", "trade_date", "extra"],
        "pk_meta": ["id"],
    }
    assert adc._unique_index_covers(idx, ["code", "trade_date"]) == "idx_a"
    assert adc._unique_index_covers(idx, ["trade_date", "code"]) == "idx_a"
    assert adc._unique_index_covers(idx, ["code", "trade_date", "extra"]) == "idx_b"
    assert adc._unique_index_covers(idx, ["id"]) == "pk_meta"
    assert adc._unique_index_covers(idx, []) is None
    assert adc._unique_index_covers(idx, ["sector_code", "trade_date"]) is None
    assert adc._unique_index_covers({}, ["code"]) is None


def test_load_trade_days_prefers_factor_market_then_ohlcv(monkeypatch):
    calls = []

    def _fake(rows_by_marker):
        def fake_q(sql, params=(), *, timeout_ms=60_000):
            calls.append(sql)
            for marker, rows in rows_by_marker.items():
                if marker in sql:
                    return rows
            return []

        return fake_q

    monkeypatch.setattr(
        adc,
        "_q",
        _fake(
            {
                "FROM factor_market": [
                    {"trade_date": "2026-07-02"},
                    {"trade_date": "20260701"},
                    {"trade_date": None},
                ]
            }
        ),
    )
    assert adc._load_trade_days("2026-06-01", "2026-07-10") == ["2026-07-01", "2026-07-02"]
    assert len(calls) == 1 and "FROM factor_market" in calls[0]

    calls.clear()
    monkeypatch.setattr(adc, "_q", _fake({"FROM ohlcv": [{"trade_date": "2026-06-30"}]}))
    assert adc._load_trade_days("2026-06-01", "2026-07-10") == ["2026-06-30"]
    assert len(calls) == 2
    assert "FROM factor_market" in calls[0]
    assert "FROM ohlcv" in calls[1]
    assert "code = '000001' AND period = 'D'" in calls[1]

    monkeypatch.setattr(adc, "_q", _fake({}))
    assert adc._load_trade_days("2026-06-01", "2026-07-10") == []


def test_date_minmax_and_distinct_dates_in_window(monkeypatch):
    calls = []

    def fake_q(sql, params=(), *, timeout_ms=60_000):
        calls.append({"sql": sql, "params": list(params), "timeout_ms": timeout_ms})
        if "min(" in sql:
            return [{"mn": date(2026, 7, 1), "mx": "2026-07-03"}]
        if "SELECT DISTINCT" in sql:
            return [{"d": "2026-07-02"}, {"d": "20260701"}, {"d": None}]
        raise AssertionError(sql)

    monkeypatch.setattr(adc, "_q", fake_q)

    assert adc._date_minmax("ohlcv", "trade_date") == {
        "date_min": "2026-07-01",
        "date_max": "2026-07-03",
    }
    assert calls[0]["timeout_ms"] == 120_000
    assert "min(trade_date) AS mn, max(trade_date) AS mx FROM ohlcv" in calls[0]["sql"]

    assert adc._distinct_dates_in_window(
        "ohlcv", "trade_date", "2026-07-01", "2026-07-03"
    ) == ["2026-07-01", "2026-07-02"]
    assert calls[1]["timeout_ms"] == 180_000
    assert calls[1]["params"] == ["2026-07-01", "2026-07-03"]
    assert "SELECT DISTINCT trade_date::date AS d FROM ohlcv" in calls[1]["sql"]
    assert ">= %s::date" in calls[1]["sql"] and "< (%s::date + 1)" in calls[1]["sql"]


def test_date_minmax_returns_empty_for_no_rows_or_null_bounds(monkeypatch):
    monkeypatch.setattr(
        adc, "_q", lambda sql, params=(), *, timeout_ms=60_000: []
    )
    assert adc._date_minmax("ohlcv", "trade_date") == {}
    monkeypatch.setattr(
        adc,
        "_q",
        lambda sql, params=(), *, timeout_ms=60_000: [{"mn": None, "mx": None}],
    )
    assert adc._date_minmax("ohlcv", "trade_date") == {}


# ------------------------------------------------------------ quick check


@pytest.mark.asyncio
async def test_quick_completeness_check_branches(monkeypatch):
    calls = []

    def fake_q(sql, params=(), *, timeout_ms=60_000):
        calls.append({"sql": sql, "params": list(params), "timeout_ms": timeout_ms})
        return [{"d": "2026-07-01", "n": 5000}, {"d": "2026-07-02", "n": 50}]

    monkeypatch.setattr(adc, "_q", fake_q)
    monkeypatch.setattr(
        adc, "_load_trade_days", lambda start, end: ["2026-07-01", "2026-07-02"]
    )

    res = await adc.quick_completeness_check("2026-07-02", lookback_days=10, min_docs_per_day=200)
    assert res["ok"] is False
    assert res["thin_days"] == ["2026-07-02"]
    assert res["calendar_coverage_pct"] == 50.0
    assert res["trade_days"] == 2
    assert res["window"] == {"start": "2026-06-22", "end": "2026-07-02"}
    assert res["doc_counts"] == {"2026-07-01": 5000, "2026-07-02": 50}
    assert len(calls) == 1
    assert calls[0]["params"] == ["2026-06-22", "2026-07-02"]
    assert calls[0]["timeout_ms"] == 60_000
    assert "FROM ohlcv" in calls[0]["sql"]
    assert "period = 'D'" in calls[0]["sql"]

    # 阈值降到 10 后两天都够厚，覆盖率 100% ≥ 95% → ok
    res2 = await adc.quick_completeness_check("2026-07-02", min_docs_per_day=10)
    assert res2["ok"] is True
    assert res2["thin_days"] == []
    assert res2["calendar_coverage_pct"] == 100.0

    # 覆盖率够但阈值本身要求更高：50% < 95% → ok=False，thin_days 仍报 07-02
    res_hi = await adc.quick_completeness_check("2026-07-02", min_docs_per_day=100, min_coverage_pct=50.0)
    assert res_hi["ok"] is True
    assert res_hi["thin_days"] == ["2026-07-02"]

    def _no_q(sql, params=(), *, timeout_ms=60_000):
        raise AssertionError("无交易日历时不该再查 ohlcv")

    monkeypatch.setattr(adc, "_q", _no_q)
    monkeypatch.setattr(adc, "_load_trade_days", lambda start, end: [])
    res3 = await adc.quick_completeness_check("2026-07-02")
    assert res3 == {
        "ok": True,
        "reason": "no_trade_calendar_in_window",
        "window": {"start": "2026-06-22", "end": "2026-07-02"},
    }


# ------------------------------------------------------------- audit_one


def _ohlcv_columns():
    return {
        "code": "character varying",
        "trade_date": "date",
        "period": "character varying",
    }


def test_audit_one_system_and_error_paths(monkeypatch):
    def _never(table):
        raise AssertionError("system 表/异常分支不应走到这里")

    monkeypatch.setattr(adc, "_columns", _never)
    assert adc.audit_one("system.indexes", "2026-01-01", "2026-07-01", [], []) == {
        "table": "system.indexes",
        "skipped": True,
        "reason": "system_namespace",
    }
    assert adc.audit_one("schema_migrations", "2026-01-01", "2026-07-01", [], []) == {
        "table": "schema_migrations",
        "skipped": True,
        "reason": "system_namespace",
    }

    def _columns_boom(table):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(adc, "_columns", _columns_boom)
    assert adc.audit_one("broken", "2026-01-01", "2026-07-01", [], []) == {
        "table": "broken",
        "error": "columns: connection refused",
    }

    monkeypatch.setattr(adc, "_columns", lambda table: {})
    assert adc.audit_one("ghost", "2026-01-01", "2026-07-01", [], []) == {
        "table": "ghost",
        "error": "table_not_found",
    }

    from zstock.data_management.stores import system_store

    monkeypatch.setattr(adc, "_columns", lambda table: {"code": "text"})

    def _count_fail(table):
        raise RuntimeError("count failed")

    monkeypatch.setattr(system_store, "table_count_sync", _count_fail)
    assert adc.audit_one("broken", "2026-01-01", "2026-07-01", [], []) == {
        "table": "broken",
        "error": "count: count failed",
    }


def test_audit_one_full_flow_with_unique_index(monkeypatch):
    from zstock.data_management.stores import system_store

    monkeypatch.setattr(adc, "_columns", lambda table: _ohlcv_columns())
    monkeypatch.setattr(system_store, "table_count_sync", lambda table: 1)
    monkeypatch.setattr(
        adc,
        "_date_minmax",
        lambda table, date_field: {"date_min": "2026-07-01", "date_max": "2026-07-01"},
    )
    monkeypatch.setattr(
        adc,
        "_distinct_dates_in_window",
        lambda table, date_field, start, end: ["2026-07-01"],
    )
    monkeypatch.setattr(
        adc,
        "_unique_indexes",
        lambda table: {"ohlcv_pkey": ["code", "trade_date", "period"]},
    )
    gap_calls = []

    def _gaps(table, code_field, date_field, codes, trade_days, start, end):
        gap_calls.append(
            (table, code_field, date_field, list(codes), list(trade_days), start, end)
        )
        return {
            "checked": True,
            "sampled_codes": len(codes),
            "codes_with_gaps": 0,
            "perfect": list(codes),
            "worst": [],
        }

    monkeypatch.setattr(adc, "_code_gaps", _gaps)
    null_sql = []

    def fake_q(sql, params=(), *, timeout_ms=60_000):
        null_sql.append((sql, timeout_ms))
        return [{"n": 0}]

    monkeypatch.setattr(adc, "_q", fake_q)

    res = adc.audit_one("ohlcv", "2026-07-01", "2026-07-01", ["2026-07-01"], ["600000"])
    assert res["table"] == "ohlcv"
    assert res["count"] == 1
    assert res["count_mode"] == "exact"
    assert res["large"] is False
    assert res["sample_fields"] == ["code", "trade_date", "period"]
    assert res["key_fields"] == ["code", "trade_date", "period"]
    assert res["date_field"] == "trade_date"

    # 小表查空值：文本列同时匹配 NULL 与空串，日期列只匹配 NULL
    assert res["null_key_docs"] == {"code": 0, "trade_date": 0, "period": 0}
    assert len(null_sql) == 3
    conds = {sql.split("WHERE ", 1)[1]: timeout for sql, timeout in null_sql}
    assert set(conds) == {"code IS NULL OR code = ''", "trade_date IS NULL", "period IS NULL OR period = ''"}
    assert all(timeout == 30_000 for timeout in conds.values())

    assert res["date_min"] == "2026-07-01"
    assert res["date_max"] == "2026-07-01"
    assert res["distinct_dates_in_window"] == 1
    assert res["calendar_coverage_pct"] == 100.0
    assert res["calendar_missing_days"] == 0
    assert res["calendar_missing_sample"] == []
    assert res["calendar_extra_days"] == 0

    assert res["unique_indexes"] == {"ohlcv_pkey": ["code", "trade_date", "period"]}
    dup = res["duplicates"]
    assert dup["checked"] is True
    assert dup["scope"] == "unique_index"
    assert dup["unique_index"] == "ohlcv_pkey"
    assert dup["key"] == ["code", "trade_date", "period"]
    assert dup["dup_groups"] == 0 and dup["extra_docs"] == 0
    assert "唯一索引" in dup["note"]

    assert gap_calls == [
        ("ohlcv", "code", "trade_date", ["600000"], ["2026-07-01"], "2026-07-01", "2026-07-01")
    ]
    assert res["code_coverage"]["codes_with_gaps"] == 0
    assert res["code_coverage"]["perfect"] == ["600000"]
    assert isinstance(res["elapsed_sec"], float) and res["elapsed_sec"] >= 0.0


def test_audit_one_large_table_and_index_error(monkeypatch):
    from zstock.data_management.stores import system_store

    monkeypatch.setattr(adc, "_columns", lambda table: {"trade_date": "date", "code": "text"})
    monkeypatch.setattr(adc, "_primary_key", lambda table: ["pk_id"])
    monkeypatch.setattr(system_store, "table_count_sync", lambda table: adc.LARGE_N + 1)
    monkeypatch.setattr(
        adc,
        "_date_minmax",
        lambda table, date_field: {"date_min": "2026-07-01", "date_max": "2026-07-01"},
    )
    monkeypatch.setattr(
        adc,
        "_distinct_dates_in_window",
        lambda table, date_field, start, end: ["2026-07-01"],
    )

    def _idx_boom(table):
        raise RuntimeError("index catalog down")

    monkeypatch.setattr(adc, "_unique_indexes", _idx_boom)
    calls = []

    def fake_q(sql, params=(), *, timeout_ms=60_000):
        calls.append({"sql": sql, "params": list(params), "timeout_ms": timeout_ms})
        if "AS dup_groups" in sql:
            return [{"dup_groups": 0, "extra_rows": 0}]
        return []

    monkeypatch.setattr(adc, "_q", fake_q)

    res = adc.audit_one("unknown_large", "2026-01-01", "2026-07-01", ["2026-07-01"], ["600000"])
    assert res["table"] == "unknown_large"
    assert res["large"] is True
    assert res["count"] == adc.LARGE_N + 1
    assert res["key_fields"] == ["pk_id"]
    # 大表不查空值
    assert "null_key_docs" not in res
    # 唯一索引读取失败只记录，不中断
    assert res["indexes_error"] == "index catalog down"
    assert res["unique_indexes"] == {}
    # 无唯一索引覆盖 → 走真实 _dup_in_window，大表按 180 日窗口扫
    assert res["duplicates"]["checked"] is True
    assert res["duplicates"]["scope"] == "window_tail_180d"
    assert res["duplicates"]["window"]["end"] == "2026-07-01"
    assert res["duplicates"]["dup_groups"] == 0
    assert "code_coverage" not in res
    assert len(calls) == 2
    assert all("WHERE trade_date >= %s::date" in c["sql"] for c in calls)
    assert all(c["timeout_ms"] == 300_000 for c in calls)


def test_audit_one_unknown_table_without_key_skips_duplicate_scan(monkeypatch):
    from zstock.data_management.stores import system_store

    monkeypatch.setattr(adc, "_columns", lambda table: {"id": "bigint", "payload": "jsonb"})

    def _pk_boom(table):
        raise RuntimeError("no pk")

    monkeypatch.setattr(adc, "_primary_key", _pk_boom)
    monkeypatch.setattr(adc, "_unique_indexes", lambda table: {})
    monkeypatch.setattr(system_store, "table_count_sync", lambda table: 5)

    def _no_q(sql, params=(), *, timeout_ms=60_000):
        raise AssertionError(f"不该发起查询: {sql}")

    monkeypatch.setattr(adc, "_q", _no_q)

    res = adc.audit_one("mystery", "2026-01-01", "2026-07-01", ["2026-07-01"], [])
    assert res["key_fields"] == []
    assert res["date_field"] is None
    assert res["large"] is False
    assert "null_key_docs" not in res
    assert "distinct_dates_in_window" not in res
    assert res["duplicates"] == {"checked": False, "reason": "no_key"}


def test_audit_one_collects_soft_errors_and_code_coverage(monkeypatch):
    from zstock.data_management.stores import system_store

    monkeypatch.setattr(
        adc, "_columns", lambda table: {"code": "text", "trade_date": "date", "period": "text"}
    )
    monkeypatch.setattr(system_store, "table_count_sync", lambda table: 10)

    def _bad_range(table, date_field):
        raise ValueError("bad date range")

    def _bad_cal(table, date_field, start, end):
        raise RuntimeError("calendar query failed")

    def _bad_gaps(*args):
        raise RuntimeError("gap query failed")

    monkeypatch.setattr(adc, "_date_minmax", _bad_range)
    monkeypatch.setattr(adc, "_distinct_dates_in_window", _bad_cal)
    monkeypatch.setattr(
        adc,
        "_unique_indexes",
        lambda table: {"capital_flow_pkey": ["code", "trade_date", "period"]},
    )
    monkeypatch.setattr(adc, "_code_gaps", _bad_gaps)

    def fake_q(sql, params=(), *, timeout_ms=60_000):
        return [{"n": 1}]

    monkeypatch.setattr(adc, "_q", fake_q)

    res = adc.audit_one("capital_flow", "2026-01-01", "2026-07-01", ["2026-07-01"], ["600000"])
    assert res["null_key_docs"] == {"code": 1, "trade_date": 1, "period": 1}
    assert res["date_minmax_error"] == "ValueError: bad date range"
    assert res["calendar_error"] == "RuntimeError: calendar query failed"
    assert "distinct_dates_in_window" not in res
    assert "calendar_coverage_pct" not in res
    assert res["duplicates"]["scope"] == "unique_index"
    assert res["duplicates"]["unique_index"] == "capital_flow_pkey"
    assert res["code_coverage_error"] == "RuntimeError: gap query failed"
    assert "code_coverage" not in res


# -------------------------------------------------------------- main_async


def _fake_audit_report(table):
    if table == "factor_market":
        return {
            "table": table,
            "count": 5000,
            "large": False,
            "key_fields": ["trade_date", "index_code"],
            "date_min": "2026-07-01",
            "date_max": "2026-07-01",
            "calendar_coverage_pct": 100.0,
            "calendar_missing_days": 0,
            "duplicates": {"dup_groups": 0, "extra_docs": 0},
            "elapsed_sec": 0.1,
        }
    if table == "ohlcv":
        return {
            "table": table,
            "count": 100000,
            "large": False,
            "key_fields": ["code", "trade_date", "period"],
            "date_min": "2026-06-01",
            "date_max": "2026-07-01",
            "calendar_coverage_pct": 50.0,
            "calendar_missing_days": 2,
            "duplicates": {"dup_groups": 1, "extra_docs": 1},
            "code_coverage": {"codes_with_gaps": 2},
            "elapsed_sec": 1.2,
        }
    if table == "broken":
        return {"table": table, "error": "table_not_found"}
    raise RuntimeError("kaboom")


@pytest.mark.asyncio
async def test_main_async_writes_reports_and_issues(tmp_path, monkeypatch):
    import zstock.common.logging_setup as logging_setup
    from zstock.data_management.db import connection
    from zstock.data_management.stores import system_store

    lifecycle = []
    monkeypatch.setattr(logging_setup, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(
        connection, "init_storage", lambda *a, **k: lifecycle.append("init")
    )
    monkeypatch.setattr(
        connection, "close_storage", lambda *a, **k: lifecycle.append("close")
    )
    monkeypatch.setattr(
        system_store,
        "table_names_sync",
        lambda: ["factor_market", "ohlcv", "broken", "explodes"],
    )
    monkeypatch.setattr(adc, "_load_trade_days", lambda start, end: ["2026-07-01"])
    sql_calls = []

    def fake_q(sql, params=(), *, timeout_ms=60_000):
        sql_calls.append(sql)
        if "current_database()" in sql:
            return [{"db": "zstock_ut"}]
        raise AssertionError(f"unexpected SQL: {sql}")

    monkeypatch.setattr(adc, "_q", fake_q)
    seen = []

    def fake_audit(table, start, end, trade_days, probe_codes):
        seen.append((table, start, end, list(trade_days), list(probe_codes)))
        return _fake_audit_report(table)

    monkeypatch.setattr(adc, "audit_one", fake_audit)

    out = tmp_path / "audit.json"
    rc = await adc.main_async(
        ["--start", "2026-07-01", "--end", "2026-07-02", "--out", str(out)]
    )
    assert rc == 0
    assert lifecycle == ["init", "close"]
    assert sql_calls == ["SELECT current_database() AS db"]
    assert [s[0] for s in seen] == ["factor_market", "ohlcv", "broken", "explodes"]
    assert all(
        s[1] == "2026-07-01" and s[2] == "2026-07-02" and s[3] == ["2026-07-01"]
        for s in seen
    )
    probe = seen[0][4]
    assert probe == seen[1][4]
    assert len(probe) == len(set(probe))
    assert {"000001", "600000"} <= set(probe)

    summary = json.loads(out.read_text(encoding="utf-8"))
    assert summary["database"] == "zstock_ut"
    assert summary["window"] == {"start": "2026-07-01", "end": "2026-07-02"}
    assert summary["n_tables"] == 4
    assert summary["tables"] == ["factor_market", "ohlcv", "broken", "explodes"]
    assert summary["trade_days_calendar"] == 1
    assert summary["trade_calendar_source"] == "factor_market.trade_date"
    assert summary["large_threshold"] == adc.LARGE_N
    assert len(summary["reports"]) == 4
    # audit_one 抛异常时不中断整份审计，只记一条 error 报告
    assert summary["reports"][3] == {"table": "explodes", "error": "RuntimeError: kaboom"}
    assert "audited_at" in summary

    compact_path = tmp_path / "audit_compact.json"
    issues_path = tmp_path / "audit_issues.json"
    assert compact_path.is_file() and issues_path.is_file()
    compact = json.loads(compact_path.read_text(encoding="utf-8"))
    assert [r["table"] for r in compact] == ["factor_market", "ohlcv", "broken", "explodes"]
    assert compact[0] == {
        "table": "factor_market",
        "count": 5000,
        "large": False,
        "key": ["trade_date", "index_code"],
        "date_min": "2026-07-01",
        "date_max": "2026-07-01",
        "cal_cov_pct": 100.0,
        "cal_missing_days": 0,
        "dup_groups": 0,
        "extra_docs": 0,
        "codes_with_gaps": None,
        "error": None,
    }
    assert compact[1]["dup_groups"] == 1 and compact[1]["extra_docs"] == 1
    assert compact[1]["codes_with_gaps"] == 2
    assert compact[1]["cal_cov_pct"] == 50.0 and compact[1]["cal_missing_days"] == 2
    assert compact[2] == {
        "table": "broken",
        "count": None,
        "large": None,
        "key": None,
        "date_min": None,
        "date_max": None,
        "cal_cov_pct": None,
        "cal_missing_days": None,
        "dup_groups": None,
        "extra_docs": None,
        "codes_with_gaps": None,
        "error": "table_not_found",
    }
    assert compact[3]["error"] == "RuntimeError: kaboom"

    issues = json.loads(issues_path.read_text(encoding="utf-8"))
    assert issues == [
        {
            "table": "ohlcv",
            "problems": ["dup_groups=1", "missing_days=2 cov=50.0%", "probe_codes_with_gaps=2"],
        },
        {"table": "broken", "problems": ["table_not_found"]},
        {"table": "explodes", "problems": ["RuntimeError: kaboom"]},
    ]
