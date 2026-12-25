"""premarket_scheduler：状态机与 run_now，不真正跑 AI 分析/推送。

和 test_nightly_scheduler.py 同一个模式（两个调度器本来就是同一套代码抄过来
改的，见 premarket_scheduler.py 顶部注释）。scheduler fixture 必须从一开始
就把 logging_setup.project_root 重定向到 tmp_path——_execute() 会调用真实的
attach_file_log("premarket_review")（2026-12-11 新增，让「调度日志预览」的
完整路径功能在这条路径上也有文件可指），不隔离的话测试会直接往项目真实的
logs/premarket_review/<今天日期>.log 里写测试产物，污染生产环境展示给用户的
那份文件——这正是 test_nightly_scheduler.py 踩过的坑，这里从一开始就避免。
"""

from __future__ import annotations

import pytest

from zstock.monitor_management.script import premarket_scheduler as ps


@pytest.fixture
def scheduler(tmp_path, monkeypatch):
    state = tmp_path / "scheduler_state.json"
    monkeypatch.setattr(ps, "STATE_DIR", tmp_path)
    monkeypatch.setattr(ps, "STATE_PATH", state)

    import zstock.common.logging_setup as logging_setup

    monkeypatch.setattr(logging_setup, "project_root", lambda: tmp_path)
    # 重新构造，避免污染模块单例
    sched = ps.PremarketScheduler()
    return sched


@pytest.mark.asyncio
async def test_run_now_ok_writes_isolated_log_file(scheduler, monkeypatch, tmp_path):
    async def _ok():
        return {"analysis": {"risk_level": "low"}, "pushed": False}

    captured = {}

    async def _to_thread(fn, *a, **kw):
        captured["called"] = True
        return {"analysis": {"risk_level": "low"}, "pushed": False}

    monkeypatch.setattr(
        "zstock.monitor_management.script.premarket_review.run",
        lambda: None,
    )
    import asyncio

    monkeypatch.setattr(asyncio, "to_thread", _to_thread)

    out = await scheduler.run_now()
    assert captured.get("called") is True
    assert out["last_status"] == "ok"
    assert "low" in out["last_message"]
    # attach_file_log 必须落在隔离出来的 tmp_path 下，不是真实项目 logs/。
    log_file = tmp_path / "logs" / "premarket_scheduler"
    assert log_file.is_dir()
    assert list(log_file.glob("*.log"))
    # 2026-12-11 新增：路径要记在 scheduler.last_log_file 上，供
    # web/backend/routers/jobs.py 的 scheduler:premarket job 和
    # web/backend/routers/monitor.py 的 monitor:premarket_scheduler 试跑
    # 把它塞进 job.result——之前点"详情"只能看到 job.logs 里一行
    # "盘前体检日志文件: ..."，没有结构化字段。
    assert scheduler.last_log_file
    assert "premarket_scheduler" in scheduler.last_log_file


@pytest.mark.asyncio
async def test_run_now_error_sets_status_and_message(scheduler, monkeypatch):
    import asyncio

    async def _boom(fn, *a, **kw):
        raise RuntimeError("premarket boom")

    monkeypatch.setattr(
        "zstock.monitor_management.script.premarket_review.run",
        lambda: None,
    )
    monkeypatch.setattr(asyncio, "to_thread", _boom)

    out = await scheduler.run_now()
    assert out["last_status"] == "error"
    assert "boom" in out["last_message"]
    assert scheduler.running is False


@pytest.mark.asyncio
async def test_run_now_busy_does_not_rerun(scheduler, monkeypatch):
    import asyncio

    called = {"n": 0}

    async def _count(fn, *a, **kw):
        called["n"] += 1
        return {"analysis": {}, "pushed": False}

    monkeypatch.setattr(
        "zstock.monitor_management.script.premarket_review.run",
        lambda: None,
    )
    monkeypatch.setattr(asyncio, "to_thread", _count)

    scheduler.running = True
    out = await scheduler.run_now()
    assert called["n"] == 0
    assert "执行中" in out.get("message", "")


def test_status_enable_disable(scheduler):
    st = scheduler.status()
    assert st["backend"] == "python"
    assert st["status"] in {"Ready", "Disabled", "Running"}

    scheduler.set_enabled(False)
    assert scheduler.status()["status"] == "Disabled"
    assert scheduler.next_run is None
    scheduler.set_enabled(True)
    scheduler.set_time(9, 15)
    assert scheduler.hour == 9 and scheduler.minute == 15
    assert scheduler.next_run
