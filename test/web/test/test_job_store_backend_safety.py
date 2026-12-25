"""web.backend 交易安全相关：job_store 终止收口、manual_task 失败语义、午盘 pending 状态。"""
from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from test.web.test.test_job_scripts import FakeExecutor


@pytest.mark.asyncio
async def test_job_store_abort_while_queued_closes_error_and_runs_finally(monkeypatch):
    from web.backend.job_store import JobStore

    store = JobStore()
    called = {"finally": 0}

    async def _persist(job):
        return None

    monkeypatch.setattr(store, "_persist", _persist)
    monkeypatch.setattr(store, "_prune_scheduled", lambda *a, **k: None)

    orig_create = JobStore.create

    def create_aborted(self, *args, **kwargs):
        job = orig_create(self, *args, **kwargs)
        job.abort_requested = True
        return job

    monkeypatch.setattr(JobStore, "create", create_aborted)

    async def _coro(job):
        raise AssertionError("abort 后不应进入 coro")

    out = await store.run(
        "t2",
        _coro,
        wait=True,
        on_finally=lambda _j: called.__setitem__("finally", called["finally"] + 1),
    )
    assert out.status == "error"
    assert out.message == "已手动终止"
    assert out.finished_at
    assert called["finally"] == 1


@pytest.mark.asyncio
async def test_job_store_status_error_dict_marks_error(monkeypatch):
    from web.backend.job_store import JobStore

    store = JobStore()

    async def _persist(job):
        return None

    monkeypatch.setattr(store, "_persist", _persist)
    monkeypatch.setattr(store, "_prune_scheduled", lambda *a, **k: None)

    async def _coro(job):
        return {"status": "error", "error": "管道失败"}

    job = await store.run("t", _coro, wait=True)
    assert job.status == "error" and "管道失败" in job.message


@pytest.mark.asyncio
async def test_job_store_result_ok_false_marks_error(monkeypatch):
    from web.backend.job_store import JobStore

    store = JobStore()

    async def _persist(job):
        return None

    monkeypatch.setattr(store, "_persist", _persist)
    monkeypatch.setattr(store, "_prune_scheduled", lambda *a, **k: None)

    async def _coro(job):
        return {"ok": False, "error": "业务拒绝"}

    job = await store.run("t", _coro, wait=True)
    assert job.status == "error"
    assert "业务拒绝" in job.message


@pytest.mark.asyncio
async def test_run_manual_task_marks_error_when_executor_status_error(monkeypatch):
    from web.backend import manual_task_runs as m

    monkeypatch.setattr(
        m,
        "_run_intraday",
        lambda now: {"status": "error", "error": "集合竞价失败"},
    )
    out = await m.run_manual_task("task_intraday", "2026-12-18")
    assert out["ok"] is False
    assert out["status"] == "error"
    assert "集合竞价" in out["error"]


@pytest.mark.asyncio
async def test_noon_pending_state_confirm_then_resubmit(tmp_path, monkeypatch):
    from web.backend.job_scripts import noon_resubmit as nr
    from web.backend.job_scripts import _base as job_base

    today = datetime.now().strftime("%Y-%m-%d")
    monkeypatch.setattr(job_base, "OUTPUT_ROOT", tmp_path)

    state_path = tmp_path / "noon" / f"resubmit_pending_{today}.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        '[{"order_id": "P1", "code": "600000", "side": "buy", "volume": 80}]',
        encoding="utf-8",
    )
    orders = [
        {
            "order_id": "P1",
            "code": "600000",
            "direction": "buy",
            "volume": 100,
            "filled_volume": 20,
            "status": "cancelled",
            "submitted_at": f"{today}T01:00:00+00:00",
        }
    ]
    ex = FakeExecutor(orders=orders, prices={"600000": 10.0})
    out = await nr.run_noon_resubmit_async(ex, write_report=False, poll_reports=False)
    assert out["status"] == "ok"
    assert out["resubmitted"] == 1
    assert ex.submitted and ex.submitted[0].volume == 80
    assert nr._load_pending_state(today) == []


@pytest.mark.asyncio
async def test_noon_cancel_unconfirmed_leaves_partial_and_pending(tmp_path, monkeypatch):
    from web.backend.job_scripts import noon_resubmit as nr
    from web.backend.job_scripts import _base as job_base

    today = datetime.now().strftime("%Y-%m-%d")
    monkeypatch.setattr(job_base, "OUTPUT_ROOT", tmp_path)

    def _row(oid):
        return {
            "order_id": oid,
            "code": "600000",
            "direction": "buy",
            "volume": 100,
            "filled_volume": 0,
            "status": "pending",
            "submitted_at": f"{today}T01:00:00+00:00",
        }

    ex = FakeExecutor(
        orders=[_row("U1")],
        prices={"600000": 10.0},
        cancel_ok=True,
        cancel_confirm=False,
    )
    out = await nr.run_noon_resubmit_async(ex, write_report=False, poll_reports=False)
    assert out["status"] == "partial"
    assert out["cancel_unconfirmed"] == 1
    assert out["resubmitted"] == 0
    assert nr._load_pending_state(today)


@pytest.mark.asyncio
async def test_tail_empty_account_dict_is_error():
    from web.backend.job_scripts import tail_hedge as th
    from web.backend.job_scripts._base import parse_available_cash

    ex = FakeExecutor(orders=[], prices={"511090": 110.0})
    ex.account = {}
    out = await th.run_tail_hedge_async(ex, write_report=False, poll_reports=False)
    assert out["status"] == "error" and "账户" in (out.get("error") or "")
    cash, err = parse_available_cash({})
    assert cash is None and err


def test_noon_pending_state_io_guards(tmp_path, monkeypatch):
    from web.backend.job_scripts import noon_resubmit as nr
    from web.backend.job_scripts import _base as job_base

    monkeypatch.setattr(job_base, "OUTPUT_ROOT", tmp_path)
    day = "2026-12-21"
    assert nr._load_pending_state(day) == []
    bad = tmp_path / "noon" / f"resubmit_pending_{day}.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("not-json", encoding="utf-8")
    assert nr._load_pending_state(day) == []
    bad.write_text('{"x": 1}', encoding="utf-8")
    assert nr._load_pending_state(day) == []
    nr._save_pending_state(day, [{"order_id": "A", "code": "600000", "side": "buy", "volume": 1}])
    loaded = nr._load_pending_state(day)
    assert len(loaded) == 1 and loaded[0]["order_id"] == "A"
    nr._save_pending_state(day, [])
    assert not bad.exists()


@pytest.mark.asyncio
async def test_job_store_records_started_at(monkeypatch):
    from web.backend.job_store import JobStore

    store = JobStore()
    monkeypatch.setattr(store, "_persist", lambda job: asyncio.sleep(0))
    monkeypatch.setattr(store, "_prune_scheduled", lambda *a, **k: None)

    async def _coro(job):
        assert job.started_at
        return {"ok": True}

    job = await store.run("t", _coro, wait=True)
    assert job.created_at <= job.started_at <= job.finished_at


@pytest.mark.asyncio
async def test_job_store_background_task_kept_and_cancel_closes_error(monkeypatch):
    """后台任务持有强引用避免 GC；取消时不把任务永久粘在 running。"""
    from web.backend.job_store import JobStore

    store = JobStore()
    monkeypatch.setattr(store, "_persist", lambda job: asyncio.sleep(0))
    monkeypatch.setattr(store, "_prune_scheduled", lambda *a, **k: None)

    gate = asyncio.Event()
    cleaned = []

    async def _coro(job):
        await gate.wait()
        return {"ok": True}

    job = await store.run(
        "t_cancel", _coro, wait=False,
        on_finally=lambda _j: cleaned.append(_j.id),
    )
    assert len(store._bg_tasks) == 1
    task = next(iter(store._bg_tasks))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert job.status == "error"
    assert "已取消" in job.message
    assert job.finished_at
    assert cleaned == [job.id]
    assert not store._bg_tasks
    gate.set()

