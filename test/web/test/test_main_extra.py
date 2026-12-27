"""main.lifespan / job_store 剩余分支 UT。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from web.backend import job_persist
from web.backend.job_store import Job, JobStore, job_store


@pytest.mark.asyncio
async def test_job_store_basic_and_abort_helpers():
    s = JobStore()
    j = s.create("k", message="m", params={"a": 1})
    assert s.get(j.id) is j and s.get("nope") is None
    j2 = s.create("k2", message="m2")
    j.created_at = "2026-01-01"
    j2.created_at = "2026-01-02"
    assert [x.id for x in s.list(limit=1)] == [j2.id]
    s.log("missing", "x")
    s.log(j.id, "line")
    assert j.logs == ["line"]

    assert s.request_abort("missing") is None
    done = s.create("done")
    done.status = "ok"
    assert s.request_abort(done.id) is done and done.abort_requested is False
    assert s.request_abort(j.id) is j and j.abort_requested is True and j.message == "终止中，等待当前批次结束"
    assert s.request_abort(j.id) is j and j.logs.count("用户请求终止") == 1
    assert s.is_aborted(j.id) is True and s.is_aborted("nope") is False
    with pytest.raises(RuntimeError, match="已手动终止"):
        s.raise_if_aborted(j.id)
    s.raise_if_aborted(j2.id)
    s.raise_if_aborted(None)


@pytest.mark.asyncio
async def test_job_store_run_abort_and_finally_paths(monkeypatch):
    s = JobStore()

    async def _persist(job):
        return None

    monkeypatch.setattr(s, "_persist", _persist)

    # 执行体运行中置 abort → 收口 error
    async def _coro_abort(job):
        job.abort_requested = True
        return {"status": "ok"}

    out = await s.run("k", _coro_abort, wait=True)
    assert out.status == "error" and out.message == "已手动终止"

    # 执行体抛"已手动终止"异常
    async def _coro_raise(job):
        raise RuntimeError("已手动终止")

    out2 = await s.run("k", _coro_raise, wait=True)
    assert out2.status == "error" and out2.message == "已手动终止"

    # on_finally 同步异常 / 异步异常 / 异步正常
    def _bad_sync(job):
        raise RuntimeError("cleanup sync fail")

    out3 = await s.run("k", lambda j: asyncio.sleep(0, result={"status": "ok"}),
                       wait=True, on_finally=_bad_sync)
    assert out3.status == "ok"

    async def _bad_async(job):
        raise RuntimeError("cleanup async fail")

    async def _good_async(job):
        return "ok"

    out4 = await s.run("k", lambda j: asyncio.sleep(0, result={"status": "ok"}),
                       wait=True, on_finally=_bad_async)
    out5 = await s.run("k", lambda j: asyncio.sleep(0, result={"status": "ok"}),
                       wait=True, on_finally=_good_async)
    assert out4.status == "ok" and out5.status == "ok"

    # 非 wait 模式（create_task）
    gate = asyncio.Event()

    async def _blocked(job):
        gate.set()
        await asyncio.sleep(0)
        return {"status": "ok"}

    out6 = await s.run("k", _blocked)
    await gate.wait()
    await asyncio.sleep(0.05)
    assert out6.finished_at


@pytest.mark.asyncio
async def test_job_store_prune_persist_and_isolated_edges(monkeypatch):
    s = JobStore()

    async def _prune(kind, keep):
        return ["dead1"]
    monkeypatch.setattr(job_persist, "prune_scheduled_jobs", _prune)
    s._jobs["dead1"] = Job(id="dead1", kind="intraday")
    await s._prune_scheduled("intraday")
    assert "dead1" not in s._jobs

    async def _prune_fail(kind, keep):
        raise RuntimeError("prune fail")
    monkeypatch.setattr(job_persist, "prune_scheduled_jobs", _prune_fail)
    await s._prune_scheduled("intraday")

    async def _upsert_fail(job):
        raise RuntimeError("persist fail")
    monkeypatch.setattr(job_persist, "upsert_job", _upsert_fail)
    await s._persist(Job(id="x", kind="k"))

    # _acquire_isolated_slot: 已终止直接抛
    aborted = Job(id="a", kind="k", abort_requested=True)
    with pytest.raises(RuntimeError, match="已手动终止"):
        s._acquire_isolated_slot(aborted)

    # _run_isolated: 拿到名额后已终止 → 抛且释放名额
    aborted2 = Job(id="a2", kind="k", abort_requested=True)
    with pytest.raises(RuntimeError, match="已手动终止"):
        await asyncio.to_thread(s._run_isolated, aborted2, lambda job: None)


def test_lifespan_branches(monkeypatch):
    import sys
    import types
    from zstock.common import logging_setup

    monkeypatch.setattr(logging_setup, "setup_logging", lambda *a, **k: None)
    if "web.backend.main" in sys.modules:
        import importlib
        main_mod = importlib.reload(sys.modules["web.backend.main"])
    else:
        import web.backend.main as main_mod

    assert asyncio.run(main_mod.health()) == {"ok": True, "service": "zstock-web"}

    from zstock.common.utils import db_utils as db_module
    from zstock.data_management import strategy_store
    import web.backend.job_scripts as js

    async def _init_db():
        return None

    async def _close_db():
        return None

    monkeypatch.setattr(db_module, "init_zstock_database", _init_db)
    monkeypatch.setattr(db_module, "close_zstock_database", _close_db)

    async def _ensure(db=None):
        return None

    monkeypatch.setattr(strategy_store, "ensure_strategy_indexes", _ensure)
    monkeypatch.setattr(job_persist, "ensure_job_indexes", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(job_persist, "reap_orphan_jobs", lambda *a, **k: asyncio.sleep(0, result={"updated": 2}))

    started = {"start": 0, "stop": 0}

    class _Sched:
        def start(self):
            started["start"] += 1

        def status(self):
            return {"status": "Ready"}

        async def stop(self):
            started["stop"] += 1

    monkeypatch.setattr(js, "ALL_SCHEDULERS", {"nightly": _Sched(), "premarket": _Sched()},
                        raising=False)
    # 启动预热交易日历会访问 akshare：单测替换为无网络桩，并验证确实被调用
    from web.backend.job_scripts import _base as js_base

    warm_calls = []

    async def _fake_warm(*, force=False):
        warm_calls.append(force)

    monkeypatch.setattr(js_base, "warm_trading_calendar", _fake_warm)
    orig_getattr = js.__getattr__

    async def _run():
        async with main_mod.lifespan(main_mod.app):
            pass

    asyncio.run(_run())
    assert started == {"start": 2, "stop": 2}
    assert warm_calls == [True]

    # 异常分支：init 失败 + 调度启动失败 + stop/close 失败都吞掉
    async def _bad_init():
        raise RuntimeError("pg down")

    async def _bad_close():
        raise RuntimeError("close fail")

    monkeypatch.setattr(db_module, "init_zstock_database", _bad_init)
    monkeypatch.setattr(db_module, "close_zstock_database", _bad_close)

    class _BadSched:
        def start(self):
            raise RuntimeError("start fail")

        async def stop(self):
            raise RuntimeError("stop fail")

    monkeypatch.setattr(js, "ALL_SCHEDULERS", {"bad": _BadSched()}, raising=False)
    asyncio.run(_run())
