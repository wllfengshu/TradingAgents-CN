"""web.backend.job_persist：任务/因子测评 Mongo 持久化（全内存桩）。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from bson import ObjectId

from web.backend import job_persist as jp


class _Cur:
    def __init__(self, docs):
        self._docs = [dict(d) for d in docs]

    def sort(self, *a, **k):
        return self

    def skip(self, n):
        self._docs = self._docs[n:]
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    async def to_list(self, n=None):
        rows = self._docs if n is None else self._docs[:n]
        return [dict(d) for d in rows]

    def __aiter__(self):
        async def gen():
            for d in self._docs:
                yield d
        return gen()


class _Col:
    def __init__(self, docs=None):
        self.docs = [dict(d) for d in (docs or [])]
        self.calls = []
        self.to_list_docs = None
        self.raise_update_many = False
        self.raise_replace = False

    async def create_index(self, keys, **kw):
        self.calls.append(("create_index", keys, kw))

    async def insert_one(self, doc):
        self.calls.append(("insert_one", doc))
        self.docs.append(dict(doc))

    async def replace_one(self, flt, doc, upsert=False):
        if self.raise_replace:
            raise RuntimeError("replace fail")
        self.calls.append(("replace_one", flt, doc, upsert))

    async def delete_many(self, flt):
        self.calls.append(("delete_many", flt))

    async def update_one(self, flt, upd):
        self.calls.append(("update_one", flt, upd))

    async def update_many(self, flt, upd):
        if self.raise_update_many:
            raise RuntimeError("update_many fail")
        self.calls.append(("update_many", flt, upd))
        return SimpleNamespace(modified_count=3)

    async def find_one(self, flt):
        self.calls.append(("find_one", flt))
        for d in self.docs:
            if d.get("_id") == flt.get("_id"):
                return d
        return None

    async def find_one_and_update(self, flt, upd, **kw):
        self.calls.append(("find_one_and_update", flt, upd, kw))
        for d in self.docs:
            if d.get("_id") == flt.get("_id"):
                return d
        return None

    def find(self, flt, proj=None):
        self.calls.append(("find", flt, proj))
        docs = self.to_list_docs if self.to_list_docs is not None else self.docs
        return _Cur(docs)


class _DB:
    def __init__(self):
        self.cols = {}
        self.calls = 0

    def __getitem__(self, name):
        self.calls += 1
        return self.cols.setdefault(name, _Col())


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


def test_ensure_job_indexes(monkeypatch):
    db = _DB()
    asyncio.run(jp.ensure_job_indexes(db))
    assert len(db.cols[jp.COL_JOBS].calls) == 3
    assert len(db.cols[jp.COL_FACTOR_EVALS].calls) == 3
    db2 = _DB()
    monkeypatch.setattr(jp, "get_database", lambda: db2)
    asyncio.run(jp.ensure_job_indexes())
    assert db2.cols[jp.COL_JOBS].calls


def test_upsert_job_paths(monkeypatch):
    db = _DB()
    job = SimpleNamespace(
        id="j1", kind="backtest", status="ok", message="done",
        created_at="2026-12-21T00:00:00", started_at="2026-12-21T00:00:01",
        finished_at="2026-12-21T00:01:00",
        logs=[f"l{i}" for i in range(250)], result={"x": float("nan")}, params={"a": 1},
    )
    monkeypatch.setattr(jp, "get_database", lambda: db)
    asyncio.run(jp.upsert_job(job))
    call = db.cols[jp.COL_JOBS].calls[-1]
    assert call[0] == "replace_one" and call[1] == {"_id": "j1"} and call[3] is True
    doc = call[2]
    assert len(doc["logs"]) == 200 and doc["logs"][0] == "l50"
    assert doc["started_at"] == "2026-12-21T00:00:01"
    assert doc["result"] == {"x": None} and doc["params"] == {"a": 1}
    assert doc["updated_at"]

    # 无库跳过
    monkeypatch.setattr(jp, "get_database", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    asyncio.run(jp.upsert_job(job))
    # 写入异常被吞
    db2 = _DB()
    db2.cols[jp.COL_JOBS] = _Col()
    db2.cols[jp.COL_JOBS].raise_replace = True
    monkeypatch.setattr(jp, "get_database", lambda: db2)
    asyncio.run(jp.upsert_job(job))


def test_prune_and_list_jobs(monkeypatch):
    db = _DB()
    col = db.cols[jp.COL_JOBS] = _Col()
    col.to_list_docs = [{"_id": "a"}, {"_id": "b"}, {"_id": "c"}]
    monkeypatch.setattr(jp, "get_database", lambda: db)
    ids = asyncio.run(jp.prune_scheduled_jobs("intraday", 1, scan_limit=10))
    assert ids == ["b", "c"]
    assert col.calls[-1] == ("delete_many", {"_id": {"$in": ["b", "c"]}})
    # 没有可删的
    col.to_list_docs = []
    assert asyncio.run(jp.prune_scheduled_jobs("intraday", 2)) == []

    # list_jobs
    col.to_list_docs = [{
        "_id": "j1", "kind": "x", "status": "ok", "created_at": "t",
        "started_at": "t1", "finished_at": "t2",
        "logs": None, "result": {"a": float("nan")}, "params": None,
    }]
    rows = asyncio.run(jp.list_jobs(limit=5))
    assert rows[0]["id"] == "j1" and rows[0]["logs"] == [] and rows[0]["result"] == {"a": None}
    assert rows[0]["started_at"] == "t1" and rows[0]["finished_at"] == "t2"
    assert rows[0]["params"] == {} and rows[0]["message"] == ""
    monkeypatch.setattr(jp, "get_database", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    assert asyncio.run(jp.list_jobs()) == []


def test_get_job_and_reap_and_mark(monkeypatch):
    db = _DB()
    col = db.cols[jp.COL_JOBS] = _Col([{"_id": "j1", "kind": "k", "status": "ok", "logs": ["a"]}])
    monkeypatch.setattr(jp, "get_database", lambda: db)
    got = asyncio.run(jp.get_job("j1"))
    assert got["id"] == "j1" and got["logs"] == ["a"]
    assert asyncio.run(jp.get_job("missing")) is None
    monkeypatch.setattr(jp, "get_database", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    assert asyncio.run(jp.get_job("j1")) is None

    db2 = _DB()
    col2 = db2.cols[jp.COL_JOBS] = _Col()
    monkeypatch.setattr(jp, "get_database", lambda: db2)
    out = asyncio.run(jp.reap_orphan_jobs(keep_ids={"j1"}))
    assert out == {"ok": True, "updated": 3}
    upd_call = col2.calls[-1]
    assert upd_call[1]["_id"] == {"$nin": ["j1"]}
    assert upd_call[2]["$set"]["status"] == "error"
    # 不传 keep_ids
    out2 = asyncio.run(jp.reap_orphan_jobs())
    assert out2["ok"] is True and "_id" not in col2.calls[-1][1]
    # update_many 异常
    col2.raise_update_many = True
    out3 = asyncio.run(jp.reap_orphan_jobs())
    assert out3["ok"] is False and "update_many fail" in out3["error"]
    monkeypatch.setattr(jp, "get_database", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    out4 = asyncio.run(jp.reap_orphan_jobs())
    assert out4["ok"] is False and "no db" in out4["error"]

    # mark_job_error
    db3 = _DB()
    col3 = db3.cols[jp.COL_JOBS] = _Col([{"_id": "j1", "kind": "k", "status": "error"}])
    monkeypatch.setattr(jp, "get_database", lambda: db3)
    out5 = asyncio.run(jp.mark_job_error("j1", message="手动终止"))
    assert out5["id"] == "j1"
    assert asyncio.run(jp.mark_job_error("missing")) is None
    monkeypatch.setattr(jp, "get_database", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    assert asyncio.run(jp.mark_job_error("j1")) is None


def test_factor_eval_lifecycle(monkeypatch):
    db = _DB()
    evals = db.cols[jp.COL_FACTOR_EVALS] = _Col()
    monkeypatch.setattr(jp, "get_database", lambda: db)
    eid = asyncio.run(jp.begin_factor_eval(
        job_id="j1", start="2024-01-01", end="2024-06-01",
        universe_mode="funnel", period=5, layer="sector", field="f", total=10))
    assert ObjectId.is_valid(eid)
    ins = evals.calls[-1]
    assert ins[0] == "insert_one" and ins[1]["status"] == "running" and ins[1]["total"] == 10

    # update: 非法 id 直接返回；有效 id 写入全部 patch 字段
    asyncio.run(jp.update_factor_eval("bad", rows=[{"a": 1}]))
    asyncio.run(jp.update_factor_eval(
        eid, rows=[{"a": float("nan")}], done=1, total=2, progress="一半",
        status="running", error="minor"))
    upd = evals.calls[-1]
    assert upd[1] == {"_id": ObjectId(eid)}
    patch = upd[2]["$set"]
    assert patch["rows"] == [{"a": None}] and patch["row_count"] == 1
    assert patch["done"] == 1 and patch["total"] == 2 and patch["progress"] == "一半"
    assert patch["status"] == "running" and patch["error"] == "minor"
    # rows 非 list 时 row_count=0
    asyncio.run(jp.update_factor_eval(eid, rows="not-list"))
    assert evals.calls[-1][2]["$set"]["row_count"] == 0

    # save_factor_eval: 带 eval_id 走 update
    ret = asyncio.run(jp.save_factor_eval(
        job_id="j1", start="s", end="e", universe_mode="funnel", period=5,
        layer=None, field=None, rows=[{"x": 1}], eval_id=eid))
    assert ret == eid
    assert evals.calls[-1][0] == "update_one"

    # 新建
    new_id = asyncio.run(jp.save_factor_eval(
        job_id="j2", start="s", end="e", universe_mode="full", period=10,
        layer="market", field="g", rows=[{"x": 2}, {"x": 3}], status="error"))
    assert ObjectId.is_valid(new_id)
    ins2 = evals.calls[-1]
    assert ins2[1]["row_count"] == 2 and ins2[1]["status"] == "error"
    # rows 非 list 的新建分支
    orig_jsonable = jp._jsonable
    jp._jsonable = lambda rows: "raw"
    try:
        new2 = asyncio.run(jp.save_factor_eval(
            job_id="j3", start="s", end="e", universe_mode="full", period=10,
            layer=None, field=None, rows=[{"x": 2}]))
    finally:
        jp._jsonable = orig_jsonable
    assert ObjectId.is_valid(new2)
    assert evals.calls[-1][1]["row_count"] == 0

    # get_factor_eval
    assert asyncio.run(jp.get_factor_eval("bad")) is None
    doc_id = ObjectId()
    evals.docs = [{"_id": doc_id, "job_id": "j1", "rows": [{"a": 1}]}]
    got = asyncio.run(jp.get_factor_eval(str(doc_id)))
    assert got["id"] == str(doc_id) and got["rows"] == [{"a": 1}]
    assert asyncio.run(jp.get_factor_eval(str(ObjectId()))) is None

    # list_factor_evals
    evals.to_list_docs = [
        {"_id": "e1", "job_id": "j1", "rows": [{"i": i} for i in range(8)],
         "created_at": "t", "updated_at": "u", "status": None, "progress": None},
        {"_id": "e2", "job_id": "j2", "rows": "bad", "row_count": 5},
    ]
    rows = asyncio.run(jp.list_factor_evals(limit=10))
    assert len(rows[0]["preview"]) == 5 and rows[0]["status"] == "ok" and rows[0]["progress"] == ""
    assert rows[0]["row_count"] == 8
    assert rows[1]["preview"] == "bad" and rows[1]["row_count"] == 5
    monkeypatch.setattr(jp, "get_database", lambda: (_ for _ in ()).throw(RuntimeError("no db")))
    assert asyncio.run(jp.list_factor_evals()) == []
