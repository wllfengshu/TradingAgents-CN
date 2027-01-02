"""recon_store / job_store / shadow_store / db.session 的隔离单测。

全部用 monkeypatch 替换驱动调用，不连真实库；覆盖写入参数拼装、读回形态、
非法入参、异常分支与 async 包装。
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from zstock.data_management.db import session as db_session
from zstock.data_management.db.errors import DataIntegrityError, StorageError
from zstock.data_management.stores import job_store as js
from zstock.data_management.stores import recon_store as rs
from zstock.data_management.stores import shadow_store as sh


# ===========================================================================
# recon_store
# ===========================================================================
def test_recon_store_helpers():
    assert rs._jsonb({"a": "中文", "d": Decimal("1.5")}) == '{"a":"中文","d":"1.5"}'
    assert rs._out(None) is None
    assert rs._out({"payload": None}) == {"id": ""}
    assert rs._out({"payload": '{"trade_date":"2026-01-02","x":1}'}) == {
        "trade_date": "2026-01-02",
        "x": 1,
        "id": "2026-01-02",
    }
    assert rs._out({"payload": {"trade_date": "2026-01-03"}}) == {
        "trade_date": "2026-01-03",
        "id": "2026-01-03",
    }


def test_recon_store_sync_crud(monkeypatch):
    calls = []

    def fake_execute(sql, params):
        calls.append((sql, params))
        return 1

    monkeypatch.setattr(rs, "execute", fake_execute)
    day = rs.save_reconciliation_sync(
        {"trade_date": "2026-01-02T10:00:00", "status": "ok", "generated_at": "t", "id": "x", "_id": "y"}
    )
    assert day == "2026-01-02"
    sql, params = calls[0]
    assert "INSERT INTO daily_reconciliation" in sql
    assert params[0] == "2026-01-02"
    assert params[1] == "ok" and params[2] == "t"
    body = json.loads(params[3])
    assert "id" not in body and "_id" not in body
    assert body["trade_date"] == "2026-01-02"

    # 缺 status/generated_at 也能写
    rs.save_reconciliation_sync({"trade_date": "2026-01-03"})
    assert calls[1][1][1] is None and calls[1][1][2] is None

    seen = {}

    def fake_all(sql, params=None):
        seen["sql"] = sql
        seen["params"] = params
        return [{"payload": {"trade_date": "2026-01-02"}}, {"payload": None}]

    monkeypatch.setattr(rs, "fetch_all", fake_all)
    listed = rs.list_reconciliations_sync(limit=0)
    assert listed == [{"trade_date": "2026-01-02", "id": "2026-01-02"}, {"id": ""}]
    assert seen["params"] == (1,)

    monkeypatch.setattr(rs, "fetch_one", lambda sql, params=None: {"payload": {"trade_date": "2026-01-02"}})
    assert rs.get_reconciliation_sync("") is None
    assert rs.get_reconciliation_sync("2026-01-02") == {
        "trade_date": "2026-01-02",
        "id": "2026-01-02",
    }
    monkeypatch.setattr(rs, "fetch_one", lambda sql, params=None: None)
    assert rs.get_reconciliation_sync("2026-01-02") is None

    assert rs.all_reconciliations_sync() == [{"trade_date": "2026-01-02", "id": "2026-01-02"}, {"id": ""}]


@pytest.mark.asyncio
async def test_recon_store_async_wrappers(monkeypatch):
    async def fake_run_sync(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(rs, "run_sync", fake_run_sync)
    monkeypatch.setattr(rs, "save_reconciliation_sync", lambda doc: "2026-01-02")
    monkeypatch.setattr(rs, "list_reconciliations_sync", lambda limit=30: [limit])
    monkeypatch.setattr(rs, "get_reconciliation_sync", lambda d: d)
    monkeypatch.setattr(rs, "all_reconciliations_sync", lambda: ["all"])

    assert await rs.save_reconciliation({}) == "2026-01-02"
    assert await rs.list_reconciliations(5) == [5]
    assert await rs.get_reconciliation("d") == "d"
    assert await rs.all_reconciliations() == ["all"]


# ===========================================================================
# shadow_store
# ===========================================================================
def test_shadow_store_normalize_and_payload():
    assert sh._normalize_day(None) is None
    assert sh._normalize_day("") is None
    assert sh._normalize_day("20260102") == "2026-01-02"
    assert sh._normalize_day("2026-01-02T14:00:00") == "2026-01-02"
    assert sh._normalize_day("bad-day") is None
    assert sh._normalize_day("2026-13-40") is None

    assert sh._jsonb({"a": 1}) == '{"a":1}'
    assert sh._payload(None) == {}
    assert sh._payload({"payload": {"a": 1}}) == {"a": 1}
    assert sh._payload({"payload": '{"a": 2}'}) == {"a": 2}
    assert sh._payload({"payload": [1, 2]}) == {}
    assert sh._payload({"payload": None}) == {}


def test_shadow_store_snapshots_sync(monkeypatch):
    calls = []

    def fake_execute(sql, params):
        calls.append((sql, params))
        return 1

    monkeypatch.setattr(sh, "execute", fake_execute)

    with pytest.raises(DataIntegrityError):
        sh.save_snapshot_sync({})
    with pytest.raises(DataIntegrityError):
        sh.save_snapshot_sync({"trade_date": "not-a-day"})

    sh.save_snapshot_sync(
        {
            "_id": "x",
            "trade_date": "20260102",
            "signal_trade_date": "20260101",
            "market_grade": "green",
            "book_state": "attack",
            "regime": "risk_on",
            "volatility_regime": "low",
            "holdings": [{"code": "600000"}],
            "extra": "kept",
        }
    )
    sql, params = calls[0]
    assert "INSERT INTO shadow_snapshots" in sql
    assert params[:6] == ("2026-01-02", "2026-01-01", "green", "attack", "risk_on", "low")
    assert json.loads(params[6]) == [{"code": "600000"}]
    body = json.loads(params[7])
    assert "_id" not in body and body["trade_date"] == "2026-01-02" and body["extra"] == "kept"

    # holdings 为空时写 NULL；缺 signal_trade_date 写 NULL
    sh.save_snapshot_sync({"trade_date": "2026-01-05"})
    assert calls[1][1][1] is None and calls[1][1][6] is None

    monkeypatch.setattr(sh, "fetch_one", lambda sql, params=None: {"payload": {"trade_date": "2026-01-02"}})
    assert sh.load_snapshot_sync("bad") is None
    assert sh.load_snapshot_sync("2026-01-02") == {"trade_date": "2026-01-02"}
    monkeypatch.setattr(sh, "fetch_one", lambda sql, params=None: None)
    assert sh.load_snapshot_sync("20260102") is None

    monkeypatch.setattr(
        sh,
        "fetch_all",
        lambda sql, params=None: [{"payload": {"d": 1}}, {"payload": '{"d": 2}'}],
    )
    assert sh.list_snapshots_sync() == [{"d": 1}, {"d": 2}]

    rows = []

    def fake_fetch_one(sql, params=None):
        rows.append((sql, params))
        return {"payload": {"d": 3}} if params else {"payload": {"d": 4}}

    monkeypatch.setattr(sh, "fetch_one", fake_fetch_one)
    assert sh.latest_snapshot_sync(before="2026-01-02") == {"d": 3}
    assert rows[0][1] == ("2026-01-02",)
    assert sh.latest_snapshot_sync() == {"d": 4}
    assert rows[1][1] is None
    # before 非法时按无 before 处理
    assert sh.latest_snapshot_sync(before="bad") == {"d": 4}
    assert rows[2][1] is None
    assert sh.previous_snapshot_sync("2026-01-02") == {"d": 3}


def test_shadow_store_receipts_sync(monkeypatch):
    calls = []

    def fake_execute(sql, params):
        calls.append((sql, params))
        return 3

    monkeypatch.setattr(sh, "execute", fake_execute)

    with pytest.raises(DataIntegrityError):
        sh.save_receipt_sync({"snapshot_date": ""})

    assert sh._int_or_none(None) is None
    assert sh._int_or_none("") is None
    assert sh._int_or_none("12") == 12
    assert sh._int_or_none(12) == 12
    assert sh._int_or_none("x") is None

    sh.save_receipt_sync(
        {
            "_id": "x",
            "snapshot_date": "2026-01-02T10:00:00",
            "execution_date": "20260103",
            "executed_at": None,
            "status": "ok",
            "orders_submitted": "5",
            "by_code": {"600000": 1},
        }
    )
    sql, params = calls[0]
    assert "INSERT INTO shadow_receipts" in sql
    assert params[0] == "2026-01-02"
    assert params[1] == "2026-01-03"
    assert params[2] is None and params[3] == "ok" and params[4] == 5
    assert json.loads(params[5]) == {"600000": 1}
    assert "_id" not in json.loads(params[6])

    sh.save_receipt_sync(
        {"snapshot_date": "2026-01-04", "executed_at": "2026-01-04 10:00:00", "orders_submitted": "bad"}
    )
    assert calls[1][1][2] == "2026-01-04 10:00:00"
    assert calls[1][1][4] is None
    assert calls[1][1][5] is None

    monkeypatch.setattr(sh, "fetch_one", lambda sql, params=None: {"payload": {"snapshot_date": "2026-01-02"}})
    assert sh.load_receipt_sync("") is None
    assert sh.load_receipt_sync("2026-01-02") == {"snapshot_date": "2026-01-02"}
    monkeypatch.setattr(sh, "fetch_one", lambda sql, params=None: None)
    assert sh.load_receipt_sync("2026-01-02") is None

    monkeypatch.setattr(sh, "fetch_all", lambda sql, params=None: [{"payload": {"snapshot_date": "d1"}}])
    assert sh.list_receipts_sync() == [{"snapshot_date": "d1"}]

    assert sh.delete_receipts_sync("bad") == 0
    assert sh.delete_receipts_sync("2026-01-02") == 3
    assert "DELETE FROM shadow_receipts" in calls[-1][0]
    assert calls[-1][1] == ("2026-01-02", "2026-01-02", "2026-01-02")

    with pytest.raises(DataIntegrityError):
        sh.patch_receipt_sync("bad", {"status": "ok"})
    sh.patch_receipt_sync("2026-01-02", {"_id": "x", "snapshot_date": "other", "execution_date": "2026-01-03", "status": "ok"})
    sql, params = calls[-1]
    assert "ON CONFLICT (snapshot_date) DO UPDATE" in sql
    assert params[0] == "2026-01-02" and params[2] == "2026-01-03"
    patch_body = json.loads(params[1])
    assert "_id" not in patch_body and patch_body["snapshot_date"] == "2026-01-02"


@pytest.mark.asyncio
async def test_shadow_store_async_wrappers(monkeypatch):
    async def fake_run_sync(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(sh, "run_sync", fake_run_sync)
    monkeypatch.setattr(sh, "save_snapshot_sync", lambda p: None)
    monkeypatch.setattr(sh, "load_snapshot_sync", lambda d: d)
    monkeypatch.setattr(sh, "list_snapshots_sync", lambda: ["s"])
    monkeypatch.setattr(sh, "latest_snapshot_sync", lambda before=None: before)
    monkeypatch.setattr(sh, "previous_snapshot_sync", lambda d: d)
    monkeypatch.setattr(sh, "save_receipt_sync", lambda p: None)
    monkeypatch.setattr(sh, "load_receipt_sync", lambda d: d)
    monkeypatch.setattr(sh, "list_receipts_sync", lambda: ["r"])
    monkeypatch.setattr(sh, "delete_receipts_sync", lambda d: 2)
    monkeypatch.setattr(sh, "patch_receipt_sync", lambda d, f: None)

    assert await sh.save_snapshot({}) is None
    assert await sh.load_snapshot("d") == "d"
    assert await sh.list_snapshots() == ["s"]
    assert await sh.latest_snapshot("before") == "before"
    assert await sh.previous_snapshot("d") == "d"
    assert await sh.save_receipt({}) is None
    assert await sh.load_receipt("d") == "d"
    assert await sh.list_receipts() == ["r"]
    assert await sh.delete_receipts("d") == 2
    assert await sh.patch_receipt("d", {}) is None


# ===========================================================================
# job_store
# ===========================================================================
def test_job_store_helpers():
    assert js._jsonb({"a": 1}) == '{"a":1}'
    assert js._ts(None) is None
    assert js._ts("") is None
    naive = datetime(2026, 1, 2, 3, 4)
    assert js._ts(naive).tzinfo == timezone.utc
    aware = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
    assert js._ts(aware) is aware
    assert js._ts("2026-01-02T03:04:05Z") == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert js._ts("2026-01-02T03:04:05").tzinfo == timezone.utc
    assert js._ts("garbage") is None

    assert js._payload(None) is None
    assert js._payload({}) is None  # 空 dict 是 falsy
    assert js._payload({"payload": {"a": 1}}) == {"a": 1}
    assert js._payload({"payload": '{"a": 2}'}) == {"a": 2}
    assert js._payload({"payload": None}) == {}

    assert js._job_out(None) is None
    out = js._job_out(
        {
            "id": 7,
            "payload": {
                "kind": "nightly",
                "status": "ok",
                "message": "done",
                "created_at": "t0",
                "logs": ["l"],
                "params": {"a": 1},
                "extra": "dropped",
            },
        }
    )
    assert out == {
        "id": "7",
        "kind": "nightly",
        "status": "ok",
        "message": "done",
        "created_at": "t0",
        "started_at": None,
        "finished_at": None,
        "logs": ["l"],
        "result": None,
        "params": {"a": 1},
    }
    # 缺省值
    assert js._job_out({"id": "x", "payload": "{}"}) == {
        "id": "x",
        "kind": None,
        "status": None,
        "message": "",
        "created_at": "",
        "started_at": None,
        "finished_at": None,
        "logs": [],
        "result": None,
        "params": {},
    }

    assert js._payload({"payload": "{}"}) == {}
    assert js._eval_out(None) is None
    assert js._eval_out({"id": 9, "payload": {"layer": "sector"}}) == {"layer": "sector", "id": "9"}
    assert js._eval_id("12") == 12
    assert js._eval_id("bad") is None
    assert js._eval_id(None) is None


def test_job_store_sync_operations(monkeypatch):
    calls = []

    def fake_execute(sql, params):
        calls.append((sql, params))
        return 4

    monkeypatch.setattr(js, "execute", fake_execute)

    js.upsert_job_sync(
        {
            "id": 1,
            "kind": "nightly",
            "status": "running",
            "message": "m",
            "created_at": "2026-01-02T00:00:00Z",
            "updated_at": "2026-01-02T00:01:00Z",
            "started_at": "2026-01-02T00:00:10Z",
            "logs": ["a"],
            "params": {"trigger": "scheduled"},
            "result": None,
            "unknown": "drop",
        }
    )
    sql, params = calls[0]
    assert "INSERT INTO jobs" in sql
    assert params[0] == "1" and params[1] == "nightly" and params[2] == "running" and params[3] == "m"
    assert json.loads(params[4]) == {"trigger": "scheduled"}
    assert params[5] == "null"
    assert json.loads(params[6]) == ["a"]
    assert params[7] and params[8] and params[9] is None
    body = json.loads(params[10])
    assert "unknown" not in body and body["id"] == 1

    # 缺 logs/params 时补默认值
    js.upsert_job_sync({"id": "2"})
    assert json.loads(calls[1][1][4]) == {} and json.loads(calls[1][1][6]) == []

    fetch_args = []

    def fake_prune_fetch(sql, params=None):
        fetch_args.append(params)
        return [{"id": 3}]

    monkeypatch.setattr(js, "fetch_all", fake_prune_fetch)
    assert js.prune_scheduled_jobs_sync("k", -1) == ["3"]
    assert "DELETE FROM jobs" in calls[-1][0]
    assert calls[-1][1] == (["3"],)
    assert fetch_args[-1] == ("k", 0, 500)

    monkeypatch.setattr(js, "fetch_all", lambda sql, params=None: [])
    assert js.prune_scheduled_jobs_sync("k", 2) == []
    assert len(calls) == 3  # 无行时不发 DELETE

    job_row = {"id": "j1", "payload": {"kind": "k", "status": "ok"}}
    monkeypatch.setattr(js, "fetch_all", lambda sql, params=None: [job_row])
    assert js.list_jobs_sync(5)[0]["id"] == "j1"
    monkeypatch.setattr(js, "fetch_one", lambda sql, params=None: job_row)
    assert js.get_job_sync("j1")["id"] == "j1"

    assert js.reap_orphan_jobs_sync(None, "崩了", "t") == 4
    assert len(calls[-1][1]) == 6 and "NOT (id = ANY" not in calls[-1][0]
    assert js.reap_orphan_jobs_sync(["a", "b"], "崩了", "t") == 4
    assert calls[-1][1][6] == ["a", "b"] and "NOT (id = ANY(%s))" in calls[-1][0]

    returning = []

    def fake_returning(sql, params):
        returning.append((sql, params))
        return {"id": "j1", "payload": {"status": "error"}}

    monkeypatch.setattr(js, "execute_returning", fake_returning)
    assert js.mark_job_error_sync("j1", "崩了", "t")["status"] == "error"
    assert "status IN ('queued', 'running')" in returning[0][0]
    assert returning[0][1][-1] == "j1"
    monkeypatch.setattr(js, "execute_returning", lambda *a: None)
    assert js.mark_job_error_sync("j1", "崩了", "t") is None


def test_job_store_factor_evals_sync(monkeypatch):
    calls = []

    def fake_returning(sql, params):
        calls.append((sql, params))
        return {"id": 11}

    monkeypatch.setattr(js, "execute_returning", fake_returning)
    assert js.insert_factor_eval_sync({"_id": "x", "job_id": "j", "layer": "l", "field": "f", "created_at": "2026-01-02T00:00:00Z"}) == "11"
    sql, params = calls[0]
    assert "INSERT INTO factor_evals" in sql
    assert params[:3] == ("j", "l", "f") and params[3] is not None
    assert "_id" not in json.loads(params[4])

    executed = []
    monkeypatch.setattr(js, "execute", lambda sql, params: executed.append((sql, params)) or 1)
    js.update_factor_eval_sync("bad", {"a": 1})
    assert executed == []
    js.update_factor_eval_sync("12", {"a": 1})
    assert executed[0][1] == ('{"a":1}', 12)

    monkeypatch.setattr(js, "fetch_one", lambda sql, params=None: {"id": 12, "payload": {"a": 1}})
    assert js.get_factor_eval_sync("bad") is None
    assert js.get_factor_eval_sync("12") == {"a": 1, "id": "12"}
    monkeypatch.setattr(js, "fetch_one", lambda sql, params=None: None)
    assert js.get_factor_eval_sync("12") is None

    monkeypatch.setattr(js, "fetch_all", lambda sql, params=None: [{"id": 1, "payload": {"a": 1}}, {"id": 2}])
    assert js.list_factor_evals_sync(5) == [{"a": 1, "id": "1"}, {"id": "2"}]


@pytest.mark.asyncio
async def test_job_store_async_wrappers(monkeypatch):
    async def fake_run_sync(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(js, "run_sync", fake_run_sync)
    monkeypatch.setattr(js, "upsert_job_sync", lambda doc: None)
    monkeypatch.setattr(js, "prune_scheduled_jobs_sync", lambda kind, keep, *, scan_limit=500: [kind, keep, scan_limit])
    monkeypatch.setattr(js, "list_jobs_sync", lambda limit=50: [limit])
    monkeypatch.setattr(js, "get_job_sync", lambda j: j)
    monkeypatch.setattr(js, "reap_orphan_jobs_sync", lambda k, m, n: 1)
    monkeypatch.setattr(js, "mark_job_error_sync", lambda j, m, n: {"id": j})
    monkeypatch.setattr(js, "insert_factor_eval_sync", lambda doc: "9")
    monkeypatch.setattr(js, "update_factor_eval_sync", lambda eid, patch: None)
    monkeypatch.setattr(js, "get_factor_eval_sync", lambda e: e)
    monkeypatch.setattr(js, "list_factor_evals_sync", lambda limit=30: [limit])

    assert await js.upsert_job({}) is None
    assert await js.prune_scheduled_jobs("k", 2, scan_limit=7) == ["k", 2, 7]
    assert await js.list_jobs(3) == [3]
    assert await js.get_job("j") == "j"
    assert await js.reap_orphan_jobs([], "m", "t") == 1
    assert await js.mark_job_error("j", "m", "t") == {"id": "j"}
    assert await js.insert_factor_eval({}) == "9"
    assert await js.update_factor_eval("1", {}) is None
    assert await js.get_factor_eval("1") == "1"
    assert await js.list_factor_evals(4) == [4]


# ===========================================================================
# db.session.transaction
# ===========================================================================
class _Conn:
    def __init__(self, events):
        self.events = events

    @contextmanager
    def transaction(self):
        self.events.append("enter")
        try:
            yield
        except Exception:
            self.events.append("rollback")
            raise
        else:
            self.events.append("commit")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_transaction_commits_and_translates_errors(monkeypatch):
    events = []

    @contextmanager
    def fake_connection():
        yield _Conn(events)

    monkeypatch.setattr(db_session, "connection", fake_connection)
    with db_session.transaction() as conn:
        events.append("body")
        assert conn is not None
    assert events == ["enter", "body", "commit"]

    events.clear()

    @contextmanager
    def failing_connection():
        raise RuntimeError("boom")
        yield  # pragma: no cover

    monkeypatch.setattr(db_session, "connection", failing_connection)
    with pytest.raises(StorageError, match="RuntimeError: boom"):
        with db_session.transaction():
            pass
