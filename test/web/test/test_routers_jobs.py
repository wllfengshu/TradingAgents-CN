"""web.backend.routers.jobs UT：日志挑选/裁剪 helper + 调度与任务路由全分支。"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from web.backend import job_persist
from web.backend.routers import jobs


class _Sched:
    def __init__(self, *, claim=True, last_status="ok", execute_raises=None):
        self.claim_ok = claim
        self.last_status = last_status
        self.last_message = "done"
        self.last_run = "2026-12-21 20:00:00"
        self.last_log_file = "logs/x.log"
        self.log_name = "trading_intraday"
        self.cn_name = "盘中任务"
        self.hour = 9
        self.minute = 15
        self.claim_calls = 0
        self.release_calls = 0
        self.execute_raises = execute_raises
        self.claimed_fail = False
        self.time_set = None
        self.enabled_set = None
        self.claims = []

    def claim(self):
        self.claim_calls += 1
        self.claims.append("claim")
        return self.claim_ok

    def release_claim(self):
        self.release_calls += 1

    def status(self):
        return {"status": "Ready", "enabled": True}

    async def _execute(self, claimed=False):
        if self.execute_raises:
            raise self.execute_raises
        if self.claimed_fail:
            self.last_status = "error"
            self.last_message = "boom"

    def set_time(self, h, m):
        self.time_set = (h, m)

    def set_enabled(self, en):
        self.enabled_set = en
        return {"enabled": en}


def _patch_run(monkeypatch, sched):
    calls = []

    async def _fake_run(kind, factory, message="", **kw):
        job = SimpleNamespace(id="j1", status="running", logs=[])
        calls.append((kind, kw))
        try:
            res = await factory(job)
            calls.append(("result", res))
        except Exception as e:
            calls.append(("error", e))
        finally:
            if kw.get("on_finally"):
                kw["on_finally"](job)
        return job

    monkeypatch.setattr(jobs.job_store, "run", _fake_run)
    monkeypatch.setattr(jobs.job_store, "log", lambda jid, line: None)
    return calls


def test_log_helpers(monkeypatch, tmp_path):
    assert jobs._mtime(tmp_path / "missing") == 0.0
    assert jobs._is_run_banner("==== 夜跑 启动 2026-12-21 pid=1 ====")
    assert not jobs._is_run_banner("normal line")
    assert not jobs._is_run_banner("x 启动 pid=1") and not jobs._is_run_banner("x === 启动 pid=1")
    assert jobs._last_run_lines(["a", "==== x 启动 d pid=1 ====", "b"]) == [
        "==== x 启动 d pid=1 ====", "b"]
    assert jobs._last_run_lines(["a", "b"]) == ["a", "b"]

    # _read_tail: web_backend 按 hint 过滤；任务日志取最近一次运行
    web = tmp_path / "web_backend" / "2026-12-21.log"
    web.parent.mkdir(parents=True)
    web.write_text("noise line\nnightly_pipeline start\npremarket_review run\nerror noise\n", encoding="utf-8")
    assert jobs._read_tail(web, 10) == ["nightly_pipeline start", "premarket_review run"]
    task = tmp_path / "2026-12-21.log"
    task.write_text("old\n==== 夜跑 启动 d pid=1 ====\nnew1\nnew2\n", encoding="utf-8")
    assert jobs._read_tail(task, 1) == ["new2"]
    assert jobs._read_tail(task, 10) == ["==== 夜跑 启动 d pid=1 ====", "new1", "new2"]

    # _newest 去重
    p1 = tmp_path / "a.log"
    p1.write_text("x", encoding="utf-8")
    p2 = tmp_path / "b.log"
    p2.write_text("x", encoding="utf-8")
    assert len(jobs._newest([p1, p1, p2])) == 2

    class _BadResolve(Path):
        def resolve(self, *a, **k):
            raise RuntimeError("bad resolve")

    bad = _BadResolve(tmp_path / "bad.log")
    assert jobs._newest([bad]) == [bad]


def test_nightly_log_picking_and_reports(monkeypatch, tmp_path):
    logs = tmp_path / "logs"
    (logs / "nightly_2000").mkdir(parents=True)
    (logs / "nightly_2000" / "2026-12-21.log").write_text("pipeline", encoding="utf-8")
    (logs / "nightly_scheduler").mkdir(parents=True)
    (logs / "nightly_scheduler" / "sched.log").write_text("sched", encoding="utf-8")
    (logs / "web_backend").mkdir(parents=True)
    (logs / "web_backend" / "2026-12-21.log").write_text("web", encoding="utf-8")
    # 固定 mtime：web 调度器 nightly_2000 是最近一次运行，优先于回退来源
    import os
    import time
    now = time.time()
    os.utime(logs / "nightly_2000" / "2026-12-21.log", (now - 10, now - 10))
    os.utime(logs / "nightly_scheduler" / "sched.log", (now - 50, now - 50))
    os.utime(logs / "web_backend" / "2026-12-21.log", (now - 100, now - 100))
    monkeypatch.setattr(jobs, "NIGHTLY_LOG_DIRS", [logs, tmp_path / "missing"])

    p = jobs._pick_nightly_log_path()
    assert p and p.parent.name == "nightly_2000"
    lines = jobs._tail_logs(10)
    assert lines[0] == "── 2026-12-21.log ──" and "pipeline" in lines

    # 无 nightly_2000 时回退 nightly_pipeline / nightly_scheduler，再回退 web_backend
    (logs / "nightly_2000" / "2026-12-21.log").unlink()
    assert jobs._pick_nightly_log_path().parent.name == "nightly_scheduler"
    (logs / "nightly_scheduler" / "sched.log").unlink()
    assert jobs._pick_nightly_log_path().parent.name == "web_backend"
    (logs / "web_backend" / "2026-12-21.log").unlink()
    assert jobs._pick_nightly_log_path() is None
    assert jobs._tail_logs() == []

    # _tail_logs 读取异常
    monkeypatch.setattr(jobs, "_pick_nightly_log_path", lambda: tmp_path / "x.log")
    monkeypatch.setattr(jobs, "_read_tail", lambda p, n: (_ for _ in ()).throw(RuntimeError("io fail")))
    assert "读取 x.log 失败" in jobs._tail_logs()[0]

    # _latest_nightly_report
    sub = logs / "nightly_pipeline"
    sub.mkdir(exist_ok=True)
    (sub / "2026-12-20.log").write_text("short\nreport", encoding="utf-8")
    rep = jobs._latest_nightly_report()
    assert "2026-12-20.log" in rep and "report" in rep
    long_lines = [f"line{i}" for i in range(20)] + ["每晚流水线结束 汇总", "x"]
    long_lines[0] = "每晚流水线结束 汇总"
    (sub / "2026-12-20.log").write_text("\n".join(long_lines), encoding="utf-8")
    rep2 = jobs._latest_nightly_report(max_lines=5)
    assert "…" in rep2 and "line1" in rep2 and "汇总" in rep2
    # 无摘要关键字时取尾部 40 行
    (sub / "2026-12-20.log").write_text("\n".join(f"l{i}" for i in range(60)), encoding="utf-8")
    rep3 = jobs._latest_nightly_report(max_lines=5)
    assert "…" in rep3 and "l59" in rep3
    # 读取异常：同名文件替换为目录
    (sub / "2026-12-20.log").unlink()
    (sub / "2026-12-20.log").mkdir()
    assert "读取 2026-12-20.log 失败" in jobs._latest_nightly_report()
    (sub / "2026-12-20.log").rmdir()
    for f in sub.glob("*.log"):
        f.unlink()
    assert jobs._latest_nightly_report() == ""


def test_premarket_log_picking(monkeypatch, tmp_path):
    root = tmp_path / "proj"
    monkeypatch.setattr(jobs, "PROJECT_ROOT", root)
    assert jobs._pick_premarket_log_path() is None
    (root / "logs").mkdir(parents=True)
    web_dir = root / "logs" / "web_backend"
    web_dir.mkdir(parents=True)
    (web_dir / "2026-12-21.log").write_text("premarket_review x", encoding="utf-8")
    assert jobs._pick_premarket_log_path().parent.name == "web_backend"
    assert "premarket_review x" in jobs._tail_premarket_logs()[1]
    sched_dir = root / "logs" / "premarket_scheduler"
    sched_dir.mkdir(parents=True)
    (sched_dir / "sched.log").write_text("sched", encoding="utf-8")
    assert jobs._pick_premarket_log_path().parent.name == "premarket_scheduler"
    review = root / "logs" / "premarket_0800"
    review.mkdir()
    (review / "2026-12-21.log").write_text("rev", encoding="utf-8")
    assert jobs._pick_premarket_log_path().parent.name == "premarket_0800"

    monkeypatch.setattr(jobs, "_pick_premarket_log_path", lambda: None)
    assert jobs._tail_premarket_logs() == []
    monkeypatch.setattr(jobs, "_pick_premarket_log_path", lambda: tmp_path / "p.log")
    monkeypatch.setattr(jobs, "_read_tail", lambda p, n: (_ for _ in ()).throw(RuntimeError("bad")))
    assert "读取 p.log 失败" in jobs._tail_premarket_logs()[0]

    # _latest_premarket_report
    assert jobs._latest_premarket_report() == ""
    out_dir = root / "output" / "premarket"
    out_dir.mkdir(parents=True)
    assert jobs._latest_premarket_report() == ""
    (out_dir / "a.md").write_text("r1", encoding="utf-8")
    (out_dir / "b.md").write_text("r2", encoding="utf-8")
    assert jobs._latest_premarket_report() == "r2"
    (out_dir / "b.md").unlink()
    (out_dir / "b.md").mkdir()
    assert "读取 b.md 失败" in jobs._latest_premarket_report()

    # _latest_task_report 回退
    from web.backend.job_scripts import _base
    monkeypatch.setattr(_base, "latest_task_report", lambda key: "")
    assert jobs._latest_task_report("intraday") == ""
    monkeypatch.setattr(jobs, "_latest_premarket_report", lambda: "P")
    monkeypatch.setattr(jobs, "_latest_nightly_report", lambda: "N")
    assert jobs._latest_task_report("premarket") == "P"
    assert jobs._latest_task_report("nightly") == "N"


def test_job_to_dict_and_list_jobs(monkeypatch):
    job = SimpleNamespace(
        id="j1", kind="k", status="ok", message="m", created_at="2026-12-21",
        finished_at=None, logs=[f"{i}" for i in range(2100)], result={"x": float("nan")},
    )
    d = jobs._job_to_dict(job)
    assert d["id"] == "j1" and len(d["logs"]) == 2000 and d["logs"][0] == "100"
    assert d["result"]["x"] is None and d["params"] == {} and d["abort_requested"] is False
    assert d["started_at"] is None

    mem_job = SimpleNamespace(
        id="j1", kind="k", status="ok", message="m", created_at="2026-12-21",
        finished_at=None, logs=[], result=None, params={}, abort_requested=True,
    )
    monkeypatch.setattr(jobs.job_store, "list", lambda limit=500: [mem_job])
    marked = []

    async def _ensure():
        return None

    async def _list_jobs(limit=100):
        return [
            {"id": "j1", "kind": "k", "status": "ok", "created_at": "2026-12-21",
             "finished_at": "2026-12-21T01:00:00", "result": {"r": 1}},
            {"id": "ghost", "kind": "k", "status": "running", "created_at": "2026-12-21",
             "finished_at": None, "message": ""},
            {"id": "ghost2", "kind": "k", "status": "queued", "created_at": "2026-12-20",
             "finished_at": "t0", "message": "old"},
            {"id": "err", "kind": "k", "status": "error", "created_at": "2026-12-19",
             "finished_at": "t1"},
        ]

    async def _mark(jid, message=""):
        marked.append((jid, message))
        return {}

    monkeypatch.setattr(job_persist, "ensure_job_indexes", _ensure)
    monkeypatch.setattr(job_persist, "list_jobs", _list_jobs)
    monkeypatch.setattr(job_persist, "mark_job_error", _mark)
    out = asyncio.run(jobs.list_jobs(limit=10))
    by_id = {r["id"]: r for r in out["items"]}
    assert by_id["j1"]["finished_at"] == "2026-12-21T01:00:00"
    assert by_id["j1"]["result"] == {"r": 1}
    assert by_id["ghost"]["status"] == "error" and marked[0][0] == "ghost"
    assert by_id["ghost2"]["message"] == "old" and by_id["ghost2"]["status"] == "error"
    assert out["items"][0]["id"] == "j1"

    # mark 失败吞掉 + 查询异常吞掉
    async def _mark_fail(jid, message=""):
        raise RuntimeError("mark fail")

    monkeypatch.setattr(job_persist, "mark_job_error", _mark_fail)
    async def _list_ghost(limit=100):
        return [{"id": "g3", "status": "running", "created_at": "t"}]
    monkeypatch.setattr(job_persist, "list_jobs", _list_ghost)
    assert asyncio.run(jobs.list_jobs(limit=10))["items"]

    async def _boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(job_persist, "list_jobs", _boom)
    assert asyncio.run(jobs.list_jobs())["items"]


def test_abort_reap_evals_and_get_job(monkeypatch):
    async def _upsert(job):
        return None

    monkeypatch.setattr(job_persist, "upsert_job", _upsert)
    live = SimpleNamespace(id="j1", kind="k", status="running", message="m",
                           created_at="t", finished_at=None, logs=[], result=None)
    monkeypatch.setattr(jobs.job_store, "request_abort", lambda jid: live if jid == "j1" else None)
    out = asyncio.run(jobs.abort_job("j1"))
    assert out["id"] == "j1"
    monkeypatch.setattr(jobs.job_store, "request_abort", lambda jid: None)

    async def _mark(jid, message=""):
        return {"id": jid, "status": "error"} if jid == "j2" else None

    monkeypatch.setattr(job_persist, "mark_job_error", _mark)

    async def _get_job(jid):
        if jid == "j3":
            return {"id": "j3", "status": "ok"}
        return None

    monkeypatch.setattr(job_persist, "get_job", _get_job)
    assert asyncio.run(jobs.abort_job("j2"))["status"] == "error"
    # 已结束的历史任务：仓储层不改状态，路由返回 409 而不是静默成功
    with pytest.raises(HTTPException) as ei3:
        asyncio.run(jobs.abort_job("j3"))
    assert ei3.value.status_code == 409
    with pytest.raises(HTTPException) as ei:
        asyncio.run(jobs.abort_job("missing"))
    assert ei.value.status_code == 404

    monkeypatch.setattr(jobs.job_store, "list", lambda limit=500: [live])
    async def _reap(**kw):
        return {"ok": True, "keep": sorted(kw.get("keep_ids") or [])}
    monkeypatch.setattr(job_persist, "reap_orphan_jobs", _reap)
    assert asyncio.run(jobs.reap_orphan_jobs())["keep"] == ["j1"]

    async def _ensure():
        return None

    async def _evals(limit=30):
        return [{"id": "e1"}]
    monkeypatch.setattr(job_persist, "ensure_job_indexes", _ensure)
    monkeypatch.setattr(job_persist, "list_factor_evals", _evals)
    assert asyncio.run(jobs.list_factor_evals())["items"] == [{"id": "e1"}]
    async def _evals_boom(limit=30):
        raise RuntimeError("eval down")
    monkeypatch.setattr(job_persist, "list_factor_evals", _evals_boom)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(jobs.list_factor_evals())
    assert ei.value.status_code == 503

    async def _get_eval(eid):
        return {"id": eid} if eid == "ok" else None
    monkeypatch.setattr(job_persist, "get_factor_eval", _get_eval)
    assert asyncio.run(jobs.get_factor_eval("ok"))["id"] == "ok"
    with pytest.raises(HTTPException) as ei:
        asyncio.run(jobs.get_factor_eval("no"))
    assert ei.value.status_code == 404

    # get_job
    monkeypatch.setattr(jobs.job_store, "get", lambda jid: live if jid == "j1" else None)
    assert asyncio.run(jobs.get_job("j1"))["id"] == "j1"
    async def _get_doc(jid):
        return {"id": jid, "x": 1} if jid == "j2" else None
    monkeypatch.setattr(job_persist, "get_job", _get_doc)
    assert asyncio.run(jobs.get_job("j2"))["id"] == "j2"
    with pytest.raises(HTTPException) as ei:
        asyncio.run(jobs.get_job("nope"))
    assert ei.value.status_code == 404


def test_nightly_routes(monkeypatch, tmp_path):
    sched = _Sched()
    sched.claimed_fail = False
    monkeypatch.setattr(jobs, "_scheduler", lambda: sched)
    monkeypatch.setattr(jobs, "_tail_logs", lambda n=100: ["log"])
    monkeypatch.setattr(jobs, "_latest_task_report", lambda key: "report")
    monkeypatch.setattr(jobs, "_pick_nightly_log_path", lambda: tmp_path / "n.log")

    st = asyncio.run(jobs.nightly_status())
    assert st["logs"] == ["log"] and st["latest_report"] == "report"
    assert st["log_file"].endswith("n.log")

    assert asyncio.run(jobs.nightly_action(jobs.SchedulerAction(action="query")))["status"] == "Ready"

    # run 成功
    calls = _patch_run(monkeypatch, sched)
    out = asyncio.run(jobs.nightly_action(jobs.SchedulerAction(action="run")))
    assert out["accepted"] is True and out["job_id"] == "j1"
    assert calls[-1][1]["last_status"] == "ok"
    assert sched.release_calls >= 1

    # run 失败 last_status != ok
    sched.last_status = "error"
    sched.last_message = "夜跑炸了"
    calls2 = _patch_run(monkeypatch, sched)
    asyncio.run(jobs.nightly_action(jobs.SchedulerAction(action="run")))
    assert any(isinstance(x[1], RuntimeError) and "夜跑炸了" in str(x[1]) for x in calls2 if x[0] == "error")

    # claim 失败
    sched2 = _Sched(claim=False)
    monkeypatch.setattr(jobs, "_scheduler", lambda: sched2)
    out3 = asyncio.run(jobs.nightly_action(jobs.SchedulerAction(action="run")))
    assert out3["accepted"] is False and out3["message"] == "夜跑已在执行中"

    # job_store.run 本身抛错 → release_claim 并抛出
    sched3 = _Sched()
    monkeypatch.setattr(jobs, "_scheduler", lambda: sched3)
    async def _run_boom(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(jobs.job_store, "run", _run_boom)
    with pytest.raises(RuntimeError, match="store down"):
        asyncio.run(jobs.nightly_action(jobs.SchedulerAction(action="run")))
    assert sched3.release_calls == 1

    # enable with time / invalid time / no time / disable / unknown
    assert asyncio.run(jobs.nightly_action(jobs.SchedulerAction(action="enable", time="21:30")))["enabled"] is True
    assert sched3.time_set == (21, 30)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(jobs.nightly_action(jobs.SchedulerAction(action="enable", time="25:99")))
    assert ei.value.status_code == 400
    asyncio.run(jobs.nightly_action(jobs.SchedulerAction(action="enable")))
    assert asyncio.run(jobs.nightly_action(jobs.SchedulerAction(action="disable")))["enabled"] is False
    with pytest.raises(HTTPException) as ei:
        asyncio.run(jobs.nightly_action(jobs.SchedulerAction(action="bogus")))
    assert ei.value.status_code == 400


def test_premarket_routes(monkeypatch, tmp_path):
    sched = _Sched()
    sched.claimed_fail = False
    monkeypatch.setattr(jobs, "_premarket_scheduler", lambda: sched)
    monkeypatch.setattr(jobs, "_tail_premarket_logs", lambda n=100: ["plog"])
    monkeypatch.setattr(jobs, "_latest_task_report", lambda key: "prep")
    monkeypatch.setattr(jobs, "_pick_premarket_log_path", lambda: tmp_path / "p.log")

    st = asyncio.run(jobs.premarket_status())
    assert st["logs"] == ["plog"] and st["latest_report"] == "prep"
    assert st["log_file"].endswith("p.log")
    assert asyncio.run(jobs.premarket_action(jobs.SchedulerAction(action="query")))["status"] == "Ready"

    calls = _patch_run(monkeypatch, sched)
    out = asyncio.run(jobs.premarket_action(jobs.SchedulerAction(action="run")))
    assert out["accepted"] is True and calls[-1][1]["last_status"] == "ok"

    sched.last_status = "error"
    sched.last_message = "盘前炸了"
    calls2 = _patch_run(monkeypatch, sched)
    asyncio.run(jobs.premarket_action(jobs.SchedulerAction(action="run")))
    assert any(isinstance(x[1], RuntimeError) and "盘前炸了" in str(x[1]) for x in calls2 if x[0] == "error")

    sched2 = _Sched(claim=False)
    monkeypatch.setattr(jobs, "_premarket_scheduler", lambda: sched2)
    out2 = asyncio.run(jobs.premarket_action(jobs.SchedulerAction(action="run")))
    assert out2["accepted"] is False and out2["message"] == "盘前体检已在执行中"

    sched3 = _Sched()
    monkeypatch.setattr(jobs, "_premarket_scheduler", lambda: sched3)
    async def _run_boom(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(jobs.job_store, "run", _run_boom)
    with pytest.raises(RuntimeError):
        asyncio.run(jobs.premarket_action(jobs.SchedulerAction(action="run")))
    assert sched3.release_calls == 1

    assert asyncio.run(jobs.premarket_action(jobs.SchedulerAction(action="enable", time="07:45")))["enabled"] is True
    assert sched3.time_set == (7, 45)
    with pytest.raises(HTTPException):
        asyncio.run(jobs.premarket_action(jobs.SchedulerAction(action="enable", time="25:99")))
    asyncio.run(jobs.premarket_action(jobs.SchedulerAction(action="enable")))
    asyncio.run(jobs.premarket_action(jobs.SchedulerAction(action="disable")))
    with pytest.raises(HTTPException):
        asyncio.run(jobs.premarket_action(jobs.SchedulerAction(action="x")))


def test_trading_routes_and_tail_logs(monkeypatch, tmp_path):
    import zstock.common.logging_setup as logging_setup

    log_root = tmp_path / "logs"
    (log_root / "trading_intraday").mkdir(parents=True)
    f1 = log_root / "trading_intraday" / "2026-12-21.log"
    f1.write_text("old\n==== 盘中 启动 d pid=1 ====\nnew\n", encoding="utf-8")
    monkeypatch.setattr(logging_setup, "logs_dir", lambda: log_root)

    assert jobs._tail_trading_logs("trading_intraday", 10) == [
        "==== 盘中 启动 d pid=1 ====", "new"]
    assert jobs._tail_trading_logs("none") == []
    assert jobs._pick_trading_log_file("trading_intraday").endswith("2026-12-21.log")
    assert jobs._pick_trading_log_file("none") is None
    # 读取异常
    bad = log_root / "bad"
    bad.mkdir()
    (bad / "2026-12-21.log").mkdir()
    assert jobs._tail_trading_logs("bad") == []

    status_route, action_route = jobs._make_trading_routes("intraday")
    sched = _Sched()
    sched.claimed_fail = False
    monkeypatch.setattr(jobs, "_trading_scheduler", lambda key: sched)
    monkeypatch.setattr(jobs, "_latest_task_report", lambda key: "trep")

    st = asyncio.run(status_route())
    assert st["key"] == "intraday" and st["latest_report"] == "trep"
    assert st["log_file"] == "logs/x.log"
    sched.last_log_file = None
    st2 = asyncio.run(status_route())
    assert st2["log_file"].endswith("2026-12-21.log")

    assert asyncio.run(action_route(jobs.SchedulerAction(action="query")))["key"] == "intraday"

    calls = _patch_run(monkeypatch, sched)
    out = asyncio.run(action_route(jobs.SchedulerAction(action="run")))
    assert out["accepted"] is True and calls[-1][1]["last_status"] == "ok"

    sched.last_status = "error"
    sched.last_message = "盘中炸了"
    calls2 = _patch_run(monkeypatch, sched)
    asyncio.run(action_route(jobs.SchedulerAction(action="run")))
    assert any(isinstance(x[1], RuntimeError) and "盘中炸了" in str(x[1]) for x in calls2 if x[0] == "error")

    sched2 = _Sched(claim=False)
    monkeypatch.setattr(jobs, "_trading_scheduler", lambda key: sched2)
    out2 = asyncio.run(action_route(jobs.SchedulerAction(action="run")))
    assert out2["accepted"] is False and "盘中任务已在执行中" in out2["message"]

    sched3 = _Sched()
    monkeypatch.setattr(jobs, "_trading_scheduler", lambda key: sched3)
    async def _run_boom(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(jobs.job_store, "run", _run_boom)
    with pytest.raises(RuntimeError):
        asyncio.run(action_route(jobs.SchedulerAction(action="run")))
    assert sched3.release_calls == 1

    assert asyncio.run(action_route(jobs.SchedulerAction(action="enable", time="10:05")))["enabled"] is True
    assert sched3.time_set == (10, 5)
    with pytest.raises(HTTPException):
        asyncio.run(action_route(jobs.SchedulerAction(action="enable", time="25:99")))
    asyncio.run(action_route(jobs.SchedulerAction(action="enable")))
    asyncio.run(action_route(jobs.SchedulerAction(action="disable")))
    with pytest.raises(HTTPException):
        asyncio.run(action_route(jobs.SchedulerAction(action="bad")))
