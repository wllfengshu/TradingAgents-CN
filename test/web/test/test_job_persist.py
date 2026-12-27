"""web.backend.job_persist：任务 / 因子测评 PostgreSQL 持久化（仓储层内存替身）。

2026-12-27 起底层为 ``stores.job_store``（jobs / factor_evals 表），
测试用 ``FakeJobStore`` 在仓储函数层整体替换，不连库。
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from test.store_fakes import FakeJobStore
from web.backend import job_persist as jp


@pytest.fixture
def fake(monkeypatch) -> FakeJobStore:
    store = FakeJobStore()
    store.install(monkeypatch)
    return store


def test_jsonable_variants():
    assert jp._jsonable(None) is None
    assert jp._jsonable("s") == "s" and jp._jsonable(3) == 3 and jp._jsonable(True) is True
    assert jp._jsonable(1.5) == 1.5
    assert jp._jsonable(float("nan")) is None and jp._jsonable(float("inf")) is None
    assert jp._jsonable({"a": [1, (2, float("nan"))]}) == {"a": [1, [2, None]]}
    assert jp._jsonable({1: "x"}) == {"1": "x"}

    class _Iso:
        def isoformat(self):
            return "2026-12-21T00:00:00"

    class _BadIso:
        def isoformat(self):
            raise RuntimeError("bad")

        def __float__(self):
            raise ValueError("no float")

        def __str__(self):
            return "BADOBJ"

    assert jp._jsonable(_Iso()) == "2026-12-21T00:00:00"
    assert jp._jsonable(_BadIso()) == "BADOBJ"

    class _Num:
        def __float__(self):
            return 2.0

    assert jp._jsonable(_Num()) == 2.0

    try:
        import numpy as np
    except Exception:
        return
    assert jp._jsonable(np.int64(5)) == 5
    assert jp._jsonable(np.array([1.0, 2.0])) == [1.0, 2.0]
    assert jp._jsonable(np.float64("inf")) is None


def test_ensure_job_indexes():
    """索引由 schema SQL 建好：ensure_job_indexes 是兼容空实现，可带参也可不带。"""
    assert asyncio.run(jp.ensure_job_indexes()) is None
    assert asyncio.run(jp.ensure_job_indexes(db=object())) is None


def test_upsert_job_paths(fake, monkeypatch):
    job = SimpleNamespace(
        id="j1", kind="backtest", status="ok", message="done",
        created_at="2026-12-21T00:00:00", started_at="2026-12-21T00:00:01",
        finished_at="2026-12-21T00:01:00",
        logs=[f"l{i}" for i in range(250)], result={"x": float("nan")}, params={"a": 1},
    )
    asyncio.run(jp.upsert_job(job))
    doc = fake.jobs["j1"]
    assert len(doc["logs"]) == 250 and doc["logs"][0] == "l0"
    assert doc["started_at"] == "2026-12-21T00:00:01"
    assert doc["result"] == {"x": None} and doc["params"] == {"a": 1}
    assert doc["updated_at"]

    # 超过上限（与 API 响应一致的 JOB_LOGS_MAX）才截断，保留最新的
    big = SimpleNamespace(
        id="j2", kind="backtest", status="ok", message="done",
        created_at="2026-12-21T00:00:00", started_at=None, finished_at=None,
        logs=[f"x{i}" for i in range(jp.JOB_LOGS_MAX + 50)], result=None, params=None,
    )
    asyncio.run(jp.upsert_job(big))
    big_doc = fake.jobs["j2"]
    assert len(big_doc["logs"]) == jp.JOB_LOGS_MAX
    assert big_doc["logs"][0] == "x50"

    # 无库（写库抛异常）被吞，不向上抛
    async def _boom(*a, **k):
        raise RuntimeError("no db")

    monkeypatch.setattr(jp.job_store, "upsert_job", _boom)
    asyncio.run(jp.upsert_job(job))


def test_prune_and_list_jobs(fake, monkeypatch):
    for jid, created in (("a", "2026-12-20T01:00:00"), ("b", "2026-12-20T02:00:00"), ("c", "2026-12-20T03:00:00")):
        fake.upsert_job_sync({
            "id": jid, "kind": "intraday", "status": "ok", "created_at": created,
            "params": {"trigger": "scheduled"},
        })
    ids = asyncio.run(jp.prune_scheduled_jobs("intraday", 1, scan_limit=10))
    assert sorted(ids) == ["a", "b"]
    assert sorted(fake.jobs) == ["c"]
    # 没有可删的
    assert asyncio.run(jp.prune_scheduled_jobs("intraday", 2)) == []
    # 其它 kind 不受影响
    fake.upsert_job_sync({"id": "m", "kind": "manual", "status": "ok", "created_at": "2026-12-20T04:00:00"})
    assert asyncio.run(jp.prune_scheduled_jobs("intraday", 0)) == ["c"]
    assert "m" in fake.jobs

    # list_jobs：nan/None 归一化
    fake.upsert_job_sync({
        "id": "j1", "kind": "x", "status": "ok", "created_at": "2026-12-21T00:00:00",
        "started_at": "t1", "finished_at": "t2",
        "logs": None, "result": {"a": float("nan")}, "params": None, "message": None,
    })
    rows = asyncio.run(jp.list_jobs(limit=5))
    row = next(r for r in rows if r["id"] == "j1")
    assert row["logs"] == [] and row["result"] == {"a": None}
    assert row["started_at"] == "t1" and row["finished_at"] == "t2"
    assert row["params"] == {} and row["message"] == ""

    async def _boom(*a, **k):
        raise RuntimeError("no db")

    monkeypatch.setattr(jp.job_store, "list_jobs", _boom)
    assert asyncio.run(jp.list_jobs()) == []


def test_get_job_and_reap_and_mark(fake, monkeypatch):
    fake.upsert_job_sync({"id": "j1", "kind": "k", "status": "ok", "logs": ["a"]})
    got = asyncio.run(jp.get_job("j1"))
    assert got["id"] == "j1" and got["logs"] == ["a"]
    assert asyncio.run(jp.get_job("missing")) is None

    async def _boom(*a, **k):
        raise RuntimeError("no db")

    monkeypatch.setattr(jp.job_store, "get_job", _boom)
    assert asyncio.run(jp.get_job("j1")) is None
    monkeypatch.undo()

    # reap_orphan_jobs：queued/running 且不在 keep_ids 的收成 error
    fake2 = FakeJobStore()
    fake2.install(monkeypatch)
    for jid, status in (("a", "running"), ("b", "queued"), ("c", "running"), ("d", "ok")):
        fake2.upsert_job_sync({"id": jid, "kind": "k", "status": status})
    out = asyncio.run(jp.reap_orphan_jobs(keep_ids={"a"}))
    assert out == {"ok": True, "updated": 2}
    assert fake2.jobs["b"]["status"] == "error" and fake2.jobs["c"]["status"] == "error"
    assert fake2.jobs["a"]["status"] == "running" and fake2.jobs["d"]["status"] == "ok"
    fake2.upsert_job_sync({"id": "e", "kind": "k", "status": "queued"})
    # 不传 keep_ids：所有挂起任务都收尾
    out2 = asyncio.run(jp.reap_orphan_jobs())
    assert out2["ok"] is True and out2["updated"] == 2
    assert fake2.jobs["a"]["status"] == "error" and fake2.jobs["e"]["status"] == "error"

    # 底层异常被捕获
    async def _reap_boom(*a, **k):
        raise RuntimeError("update_many fail")

    monkeypatch.setattr(jp.job_store, "reap_orphan_jobs", _reap_boom)
    out3 = asyncio.run(jp.reap_orphan_jobs())
    assert out3["ok"] is False and "update_many fail" in out3["error"]
    monkeypatch.undo()

    fake3 = FakeJobStore()
    fake3.install(monkeypatch)
    fake3.upsert_job_sync({"id": "j1", "kind": "k", "status": "running"})
    out5 = asyncio.run(jp.mark_job_error("j1", message="手动终止"))
    assert out5["id"] == "j1" and out5["status"] == "error"
    assert fake3.jobs["j1"]["status"] == "error"
    assert asyncio.run(jp.mark_job_error("missing")) is None

    async def _mark_boom(*a, **k):
        raise RuntimeError("no db")

    monkeypatch.setattr(jp.job_store, "mark_job_error", _mark_boom)
    assert asyncio.run(jp.mark_job_error("j1")) is None


def test_factor_eval_lifecycle(fake, monkeypatch):
    eid = asyncio.run(jp.begin_factor_eval(
        job_id="j1", start="2024-01-01", end="2024-06-01",
        universe_mode="funnel", period=5, layer="sector", field="f", total=10))
    assert isinstance(eid, str) and eid
    doc = fake.evals[eid]
    assert doc["status"] == "running" and doc["total"] == 10 and doc["job_id"] == "j1"

    # update：非法/不存在的 id 直接忽略；有效 id 合并全部 patch 字段
    asyncio.run(jp.update_factor_eval("bad", rows=[{"a": 1}]))
    assert "bad" not in fake.evals
    asyncio.run(jp.update_factor_eval(
        eid, rows=[{"a": float("nan")}], done=1, total=2, progress="一半",
        status="running", error="minor"))
    patch = fake.evals[eid]
    assert patch["rows"] == [{"a": None}] and patch["row_count"] == 1
    assert patch["done"] == 1 and patch["total"] == 2 and patch["progress"] == "一半"
    assert patch["status"] == "running" and patch["error"] == "minor"
    assert patch["updated_at"]
    # rows 非 list 时 row_count=0
    asyncio.run(jp.update_factor_eval(eid, rows="not-list"))
    assert fake.evals[eid]["row_count"] == 0

    # save_factor_eval: 带 eval_id 走 update
    ret = asyncio.run(jp.save_factor_eval(
        job_id="j1", start="s", end="e", universe_mode="funnel", period=5,
        layer=None, field=None, rows=[{"x": 1}], eval_id=eid))
    assert ret == eid
    assert fake.evals[eid]["rows"] == [{"x": 1}] and fake.evals[eid]["progress"] == "完成"
    assert len(fake.evals) == 1

    # 新建
    new_id = asyncio.run(jp.save_factor_eval(
        job_id="j2", start="s", end="e", universe_mode="full", period=10,
        layer="market", field="g", rows=[{"x": 2}, {"x": 3}], status="error"))
    assert new_id and new_id != eid
    ins2 = fake.evals[new_id]
    assert ins2["row_count"] == 2 and ins2["status"] == "error" and ins2["progress"] == "完成"
    # rows 非 list 的新建分支
    orig_jsonable = jp._jsonable
    jp._jsonable = lambda rows: "raw"
    try:
        new2 = asyncio.run(jp.save_factor_eval(
            job_id="j3", start="s", end="e", universe_mode="full", period=10,
            layer=None, field=None, rows=[{"x": 2}]))
    finally:
        jp._jsonable = orig_jsonable
    assert new2 and fake.evals[new2]["row_count"] == 0

    # get_factor_eval
    assert asyncio.run(jp.get_factor_eval("bad")) is None
    fake.evals["e-custom"] = {"id": "e-custom", "job_id": "j1", "rows": [{"a": 1}]}
    got = asyncio.run(jp.get_factor_eval("e-custom"))
    assert got["id"] == "e-custom" and got["rows"] == [{"a": 1}]

    # list_factor_evals
    fake.evals = {
        "1": {"id": "1", "job_id": "j1", "rows": [{"i": i} for i in range(8)],
              "created_at": "2026-12-21T02:00:00", "updated_at": "u", "status": None, "progress": None},
        "2": {"id": "2", "job_id": "j2", "rows": "bad", "row_count": 5, "created_at": "2026-12-21T01:00:00"},
    }
    fake._next_eval_id = 3
    rows = asyncio.run(jp.list_factor_evals(limit=10))
    assert len(rows[0]["preview"]) == 5 and rows[0]["status"] == "ok" and rows[0]["progress"] == ""
    assert rows[0]["row_count"] == 8
    assert rows[1]["preview"] == "bad" and rows[1]["row_count"] == 5

    async def _boom(*a, **k):
        raise RuntimeError("no db")

    monkeypatch.setattr(jp.job_store, "list_factor_evals", _boom)
    assert asyncio.run(jp.list_factor_evals()) == []
