"""capital_flow 四列历史回填脚本的离线 UT（不连接真实 PostgreSQL）。"""
from __future__ import annotations

import contextlib

import pytest

from zstock.data_management.script import backfill_capital_flow_ratios as bf


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((str(sql), params))
        if str(sql).lstrip().upper().startswith("SELECT"):
            self._row = self.conn.count_row
        else:
            self.conn.rowcount = self.conn.update_rowcount

    @property
    def rowcount(self):
        return self.conn.rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return self.conn.partition_rows


class _FakeConn:
    def __init__(self, count_row=(0,), update_rowcount=0, partition_rows=None):
        self.executed = []
        self.count_row = count_row
        self.update_rowcount = update_rowcount
        self.partition_rows = partition_rows or []
        self.rowcount = 0
        self.commits = 0

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1


def _fake_connection(conn):
    @contextlib.contextmanager
    def _cm():
        yield conn

    return _cm


def test_formula_parity_with_sync_capital_flow(monkeypatch):
    """回填公式与 sync_capital_flow._frames_to_df 的派生口径一致。"""
    import pandas as pd

    from zstock.data_management.script import sync_capital_flow as scf

    assert bf.WAN_TO_YUAN == scf.WAN_TO_YUAN == 10000.0
    frame = pd.DataFrame({
        "trade_date": ["2024-01-02"],
        "main_net": [100.0],
        "xl_net": [-50.0],
    })
    df = scf._frames_to_df({"000001": frame}, {("000001", "2024-01-02"): 1000.0})
    row = df.iloc[0]
    assert row["main_net_ratio"] == pytest.approx(100.0 * 10000.0 / 1000.0)
    assert row["main_net_pct"] == pytest.approx(100.0 * 10000.0 / 1000.0 * 100.0)
    assert row["xl_net_ratio"] == pytest.approx(-50.0 * 10000.0 / 1000.0)
    assert row["xl_net_pct"] == pytest.approx(-50.0 * 10000.0 / 1000.0 * 100.0)


def test_validate_partition_rejects_injection_and_accepts_valid():
    assert bf._validate_partition("capital_flow_202401") == "capital_flow_202401"
    assert bf._validate_partition("capital_flow_default") == "capital_flow_default"
    for bad in ("capital_flow_202401; DROP TABLE x", "capital_flow", "capital_flow_2024", "", None):
        with pytest.raises(ValueError):
            bf._validate_partition(bad)


def test_date_clause_builds_inclusive_filter():
    assert bf._date_clause(None, None) == ("", ())
    assert bf._date_clause("2024-01-01", "2024-01-31") == (
        " AND trade_date >= %s::date AND trade_date <= %s::date",
        ("2024-01-01", "2024-01-31"),
    )
    assert bf._date_clause("2024-01-01", None) == (" AND trade_date >= %s::date", ("2024-01-01",))


def test_count_pending_reads_scalar_and_uses_quoted_identifier():
    conn = _FakeConn(count_row=(7,))
    assert bf.count_pending(conn, "capital_flow_202401") == 7
    sql, params = conn.executed[0]
    assert '"capital_flow_202401"' in sql
    assert "turnover > 0" in sql and "main_net_ratio IS NULL" in sql
    assert params == ()


def test_count_pending_handles_dict_row_and_date_params():
    conn = _FakeConn(count_row={"n": 3})
    assert bf.count_pending(conn, "capital_flow_202401", start="2024-01-01", end="2024-01-05") == 3
    sql, params = conn.executed[0]
    assert "trade_date >= %s::date" in sql and "trade_date <= %s::date" in sql
    assert params == ("2024-01-01", "2024-01-05")


def test_backfill_partition_dry_run_does_not_update():
    conn = _FakeConn(count_row=(5,), update_rowcount=5)
    out = bf.backfill_partition(conn, "capital_flow_202401", dry_run=True)
    assert out == {"partition": "capital_flow_202401", "updated": 0, "pending": 5, "dry_run": True}
    assert all(str(sql).lstrip().upper().startswith("SELECT") for sql, _ in conn.executed)


def test_backfill_partition_skips_when_nothing_pending():
    conn = _FakeConn(count_row=(0,), update_rowcount=9)
    out = bf.backfill_partition(conn, "capital_flow_202401")
    assert out["updated"] == 0 and out["pending"] == 0
    assert len(conn.executed) == 1  # 只有 count，没有 UPDATE


def test_backfill_partition_updates_with_wan_to_yuan_formula_and_date_params():
    conn = _FakeConn(count_row=(4,), update_rowcount=4)
    out = bf.backfill_partition(conn, "capital_flow_202401", start="2024-01-01", end="2024-01-31")
    assert out == {"partition": "capital_flow_202401", "updated": 4, "pending": 4, "dry_run": False}
    sql, params = conn.executed[-1]
    # 口径对齐 sync_capital_flow._frames_to_df：万元 * 10000 / turnover，pct = ratio * 100
    assert "main_net * %s / turnover" in sql
    assert "main_net * %s / turnover * 100.0" in sql
    assert "xl_net * %s / turnover" in sql
    assert "xl_net * %s / turnover * 100.0" in sql
    assert '"capital_flow_202401"' in sql
    assert params == (10000.0, 10000.0, 10000.0, 10000.0, "2024-01-01", "2024-01-31")


def test_run_backfill_commits_per_updated_partition(monkeypatch):
    conn = _FakeConn(count_row=(2,), update_rowcount=2)
    monkeypatch.setattr(bf.db_conn, "connection", _fake_connection(conn))
    monkeypatch.setattr(bf, "list_partitions", lambda: ["capital_flow_202401", "capital_flow_202402"])

    summary = bf.run_backfill()
    assert summary["partitions"] == 2
    assert summary["pending"] == 4 and summary["updated"] == 4
    assert summary["dry_run"] is False
    assert conn.commits == 2


def test_run_backfill_dry_run_no_commit_and_no_update(monkeypatch):
    conn = _FakeConn(count_row=(2,), update_rowcount=2)
    monkeypatch.setattr(bf.db_conn, "connection", _fake_connection(conn))
    monkeypatch.setattr(bf, "list_partitions", lambda: ["capital_flow_202401"])

    summary = bf.run_backfill(dry_run=True)
    assert summary["pending"] == 2 and summary["updated"] == 0
    assert conn.commits == 0
    assert len(conn.executed) == 1


def test_list_partitions_parses_names_and_validates(monkeypatch):
    conn = _FakeConn(partition_rows=[{"name": "capital_flow_202401"}, {"name": "capital_flow_default"}])
    assert bf.list_partitions(conn) == ["capital_flow_202401", "capital_flow_default"]

    bad = _FakeConn(partition_rows=[{"name": "evil; drop table x"}])
    with pytest.raises(ValueError):
        bf.list_partitions(bad)


def test_verify_backfill_normalizes_summary(monkeypatch):
    monkeypatch.setattr(
        bf.db_conn,
        "fetch_one",
        lambda sql: {"total": 100, "filled": 80, "pending": 12, "all_null": 20, "zero_turnover": 8, "extra": None},
    )
    out = bf.verify_backfill()
    assert out == {"total": 100, "filled": 80, "pending": 12, "all_null": 20, "zero_turnover": 8}


def test_main_verify_only_initializes_and_closes(monkeypatch):
    lifecycle = []
    monkeypatch.setattr("zstock.common.logging_setup.setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(bf.db_conn, "init_storage", lambda: lifecycle.append("init"))
    monkeypatch.setattr(bf.db_conn, "close_storage", lambda: lifecycle.append("close"))
    monkeypatch.setattr(bf, "verify_backfill", lambda: lifecycle.append("verify") or {})
    assert bf.main(["--verify-only"]) == 0
    assert lifecycle == ["init", "verify", "close"]


def test_main_runs_backfill_then_verify_and_handles_errors(monkeypatch):
    lifecycle = []
    monkeypatch.setattr("zstock.common.logging_setup.setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(bf.db_conn, "init_storage", lambda: lifecycle.append("init"))
    monkeypatch.setattr(bf.db_conn, "close_storage", lambda: lifecycle.append("close"))
    monkeypatch.setattr(
        bf, "run_backfill",
        lambda dry_run=False, start=None, end=None: lifecycle.append(("run", dry_run, start, end))
        or {"pending": 1, "updated": 1},
    )
    monkeypatch.setattr(bf, "verify_backfill", lambda: lifecycle.append("verify") or {})
    assert bf.main(["--dry-run", "--start", "2024-01-01"]) == 0
    assert lifecycle == ["init", ("run", True, "2024-01-01", None), "close"]

    lifecycle.clear()
    assert bf.main([]) == 0
    assert lifecycle == ["init", ("run", False, None, None), "verify", "close"]

    lifecycle.clear()

    def _boom(**kwargs):
        raise RuntimeError("backend down")

    monkeypatch.setattr(bf, "run_backfill", _boom)
    assert bf.main([]) == 1
    assert lifecycle == ["init", "close"]
