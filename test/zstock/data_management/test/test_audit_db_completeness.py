"""audit_db_completeness.py（PostgreSQL 版）的窗口化重复检查与按代码缺口探测。

- _dup_in_window：无自然键 / 大表且无日期字段时直接跳过，不发任何 SQL；
  有日期字段的大表只扫近 180 日历日窗口，并把窗口写进结果；
- _code_gaps：用一条 SQL 取抽样代码在窗口内出现过的日期，再在内存里算缺口；
- 所有查询错误都收敛为 checked=False + reason，不让整份审计中断。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from zstock.data_management.script import audit_db_completeness as adc


def _boom_q(sql, params=(), *, timeout_ms=60_000):
    raise AssertionError(f"不该发起查询: {sql}")


def _recording_q(calls, stats, samples):
    def _q(sql, params=(), *, timeout_ms=60_000):
        calls.append({"sql": sql, "params": list(params), "timeout_ms": timeout_ms})
        if "AS dup_groups" in sql:
            return [dict(stats)]
        return [dict(r) for r in samples]

    return _q


def test_dup_in_window_skips_large_table_without_date_field(monkeypatch):
    monkeypatch.setattr(adc, "_q", _boom_q)
    result = adc._dup_in_window(
        "big_table",
        key_fields=["task_id"],
        date_field=None,
        start="2026-01-01",
        end="2026-12-09",
        large=True,
    )
    assert result == {
        "checked": False,
        "reason": "large_without_date_field_skip_full_scan",
        "key": ["task_id"],
    }


def test_dup_in_window_no_key_skips_query(monkeypatch):
    monkeypatch.setattr(adc, "_q", _boom_q)
    result = adc._dup_in_window(
        "small_table", [], "trade_date", "2026-01-01", "2026-07-01", large=False
    )
    assert result == {"checked": False, "reason": "no_key"}


def test_dup_in_window_large_uses_tail_180d_window(monkeypatch):
    calls = []
    monkeypatch.setattr(
        adc,
        "_q",
        _recording_q(
            calls,
            {"dup_groups": 2, "extra_rows": 3},
            [{"code": "600000", "n": 3}, {"code": "000001", "n": 2}],
        ),
    )
    tail = (datetime(2026, 7, 1) - timedelta(days=180)).strftime("%Y-%m-%d")
    result = adc._dup_in_window(
        "ohlcv", ["code"], "trade_date", "2025-01-01", "2026-07-01", large=True
    )
    assert result["checked"] is True
    assert result["scope"] == "window_tail_180d"
    assert result["window"] == {"start": tail, "end": "2026-07-01"}
    assert "180" in result["note"]
    assert result["key"] == ["code"]
    assert result["dup_groups"] == 2
    assert result["extra_docs"] == 3
    assert result["samples"] == [
        {"key": {"code": "600000"}, "n": 3},
        {"key": {"code": "000001"}, "n": 2},
    ]
    assert result["elapsed_sec"] >= 0.0

    assert len(calls) == 2
    stats_call, sample_call = calls
    assert "WHERE trade_date >= %s::date AND trade_date < (%s::date + 1)" in stats_call["sql"]
    assert "GROUP BY code HAVING count(*) > 1" in stats_call["sql"]
    assert stats_call["params"] == [tail, "2026-07-01"]
    assert stats_call["timeout_ms"] == 300_000
    assert sample_call["params"] == [tail, "2026-07-01", 15]
    assert "ORDER BY n DESC LIMIT %s" in sample_call["sql"]


def test_dup_in_window_window_start_clamped_to_audit_start(monkeypatch):
    calls = []
    monkeypatch.setattr(
        adc, "_q", _recording_q(calls, {"dup_groups": 0, "extra_rows": 0}, [])
    )
    result = adc._dup_in_window(
        "ohlcv", ["code"], "trade_date", "2026-06-25", "2026-07-01", large=True
    )
    assert result["window"] == {"start": "2026-06-25", "end": "2026-07-01"}
    assert calls[0]["params"] == ["2026-06-25", "2026-07-01"]
    assert result["samples"] == []


def test_dup_in_window_full_scope_has_no_where_and_caps_samples(monkeypatch):
    calls = []
    samples = [{"code": f"{i:06d}", "n": i} for i in range(1, 13)]
    monkeypatch.setattr(
        adc, "_q", _recording_q(calls, {"dup_groups": 12, "extra_rows": 78}, samples)
    )
    result = adc._dup_in_window(
        "dim_table",
        ["code"],
        "trade_date",
        "2026-01-01",
        "2026-07-01",
        large=False,
        sample_limit=99,
    )
    assert result["checked"] is True
    assert result["scope"] == "full"
    assert "window" not in result
    assert "note" not in result
    assert result["dup_groups"] == 12
    assert result["extra_docs"] == 78
    # 只保留前 10 条样本
    assert len(result["samples"]) == 10
    assert result["samples"][0] == {"key": {"code": "000001"}, "n": 1}
    assert result["samples"][-1] == {"key": {"code": "000010"}, "n": 10}
    assert calls[0]["params"] == []
    assert "WHERE" not in calls[0]["sql"]
    assert calls[1]["params"] == [99]


def test_dup_in_window_wraps_query_error(monkeypatch):
    def _boom(sql, params=(), *, timeout_ms=60_000):
        raise RuntimeError("statement timeout")

    monkeypatch.setattr(adc, "_q", _boom)
    result = adc._dup_in_window(
        "ohlcv", ["code", "trade_date"], "trade_date", "2026-01-01", "2026-07-01", large=False
    )
    assert result == {
        "checked": False,
        "reason": "RuntimeError: statement timeout",
        "key": ["code", "trade_date"],
    }


def test_code_gaps_queries_with_any_and_computes_coverage(monkeypatch):
    calls = []

    def fake_q(sql, params=(), *, timeout_ms=60_000):
        calls.append({"sql": sql, "params": list(params), "timeout_ms": timeout_ms})
        return [
            {"c": "600000", "d": "2026-12-01"},
            {"c": "000001", "d": date(2026, 12, 1)},
            {"c": "000001", "d": "2026-12-02"},
            {"c": "999999", "d": "2026-12-03"},  # 不在抽样集合内，忽略
        ]

    monkeypatch.setattr(adc, "_q", fake_q)
    result = adc._code_gaps(
        "ohlcv",
        "code",
        "trade_date",
        ["600000", "000001"],
        ["2026-12-01", "2026-12-02", "2026-12-03"],
        "2026-12-01",
        "2026-12-03",
    )
    assert result["checked"] is True
    assert result["sampled_codes"] == 2
    assert result["trade_days"] == 3
    assert result["codes_with_gaps"] == 2
    assert result["perfect"] == []
    # 缺得最多的排前面
    assert result["worst"][0] == {
        "code": "600000",
        "have": 1,
        "expect": 3,
        "missing_n": 2,
        "missing_head": ["2026-12-02", "2026-12-03"],
        "missing_tail": ["2026-12-02", "2026-12-03"],
        "coverage_pct": 33.33,
    }
    assert result["worst"][1] == {
        "code": "000001",
        "have": 2,
        "expect": 3,
        "missing_n": 1,
        "missing_head": ["2026-12-03"],
        "missing_tail": ["2026-12-03"],
        "coverage_pct": 66.67,
    }

    assert len(calls) == 1
    sql = calls[0]["sql"]
    assert "SELECT DISTINCT code AS c, trade_date::date AS d FROM ohlcv" in sql
    assert "WHERE code = ANY(%s)" in sql
    assert "trade_date >= %s::date AND trade_date < (%s::date + 1)" in sql
    assert calls[0]["params"] == [["600000", "000001"], "2026-12-01", "2026-12-03"]
    assert calls[0]["timeout_ms"] == 120_000


def test_code_gaps_marks_complete_code_as_perfect(monkeypatch):
    def fake_q(sql, params=(), *, timeout_ms=60_000):
        return [
            {"c": "600000", "d": "2026-12-01"},
            {"c": "600000", "d": "2026-12-02"},
        ]

    monkeypatch.setattr(adc, "_q", fake_q)
    result = adc._code_gaps(
        "ohlcv",
        "code",
        "trade_date",
        ["600000"],
        ["2026-12-01", "2026-12-02"],
        "2026-12-01",
        "2026-12-02",
    )
    assert result["checked"] is True
    assert result["codes_with_gaps"] == 0
    assert result["perfect"] == ["600000"]
    row = result["worst"][0]
    assert row["have"] == 2 and row["expect"] == 2 and row["missing_n"] == 0
    assert row["missing_head"] == [] and row["missing_tail"] == []
    assert row["coverage_pct"] == 100.0


def test_code_gaps_wraps_query_error(monkeypatch):
    def _boom(sql, params=(), *, timeout_ms=60_000):
        raise RuntimeError("canceling statement due to statement timeout")

    monkeypatch.setattr(adc, "_q", _boom)
    result = adc._code_gaps(
        "ohlcv",
        "code",
        "trade_date",
        ["600000", "000001"],
        ["2026-12-01"],
        "2026-12-01",
        "2026-12-01",
    )
    assert result == {
        "checked": False,
        "reason": "RuntimeError: canceling statement due to statement timeout",
        "sampled_codes": 2,
    }
