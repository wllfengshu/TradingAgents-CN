"""nightly_scheduler：状态机与 run_now，不真正跑全市场同步。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from zstock.data_management.script import nightly_scheduler as ns


@pytest.fixture
def scheduler(tmp_path, monkeypatch):
    state = tmp_path / "scheduler_state.json"
    monkeypatch.setattr(ns, "STATE_DIR", tmp_path)
    monkeypatch.setattr(ns, "STATE_PATH", state)
    # 2026-12-11 新增：run_now()/_execute() 内部会调用真实的
    # logging_setup.attach_file_log("nightly_scheduler")，这个函数没有被
    # monkeypatch 过（只 patch 了 run_nightly/_parse_args），之前会直接往
    # 项目真实的 logs/nightly_scheduler/<今天日期>.log 里写——这份文件是
    # 「调度日志预览」在生产环境真正读取展示给用户的那份，被测试的
    # "pipeline boom" 等假报错污染了，用户会在页面上看到这些测试产物。
    # 把 project_root 重定向到 tmp_path，attach_file_log 落到
    # tmp_path/logs/nightly_scheduler/ 下，不碰真实项目目录。
    import zstock.common.logging_setup as logging_setup

    monkeypatch.setattr(logging_setup, "project_root", lambda: tmp_path)
    # 重新构造，避免污染模块单例
    sched = ns.NightlyScheduler()
    return sched


def test_next_run_skips_weekend(monkeypatch):
    open_days = {"2026-12-04", "2026-12-07"}

    monkeypatch.setattr(
        "zstock.common.utils.common_utils.trading_day_status",
        lambda day: str(day)[:10] in open_days,
    )
    saturday = datetime(2026, 12, 5, 10, 0, 0)
    monday = ns._next_run_at(21, 0, after=saturday)
    assert monday == datetime(2026, 12, 7, 21, 0, 0)
    friday_night = ns._next_run_at(21, 0, after=datetime(2026, 12, 4, 22, 0, 0))
    assert friday_night == datetime(2026, 12, 7, 21, 0, 0)


def test_parse_hhmm_and_status(scheduler):
    assert ns._parse_hhmm("21:30") == (21, 30)
    with pytest.raises(ValueError):
        ns._parse_hhmm("25:00")
    st = scheduler.status()
    assert st["backend"] == "python"
    assert st["status"] in {"Ready", "Disabled", "Running"}

    scheduler.set_enabled(False)
    assert scheduler.status()["status"] == "Disabled"
    assert scheduler.next_run is None
    scheduler.set_enabled(True)
    scheduler.set_time(22, 15)
    assert scheduler.hour == 22 and scheduler.minute == 15
    assert scheduler.next_run


@pytest.mark.asyncio
async def test_run_now_ok_and_busy(scheduler, monkeypatch):
    async def _ok(args):
        return 0

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_nightly",
        _ok,
    )
    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline._parse_args",
        lambda argv=None: object(),
    )
    out = await scheduler.run_now()
    assert out["last_status"] == "ok"
    assert out.get("accepted") is True
    # 2026-12-11 新增：_execute() 落盘日志文件后要把路径记在
    # scheduler.last_log_file 上，供 web/backend/routers/jobs.py 的
    # scheduler:nightly job 把它塞进 job.result——之前点"详情"只能看到
    # job.logs 里一行"夜跑日志文件: ..."，没有结构化字段。
    assert scheduler.last_log_file
    assert "nightly_scheduler" in scheduler.last_log_file

    scheduler.running = True
    busy = await scheduler.run_now()
    assert "执行中" in busy.get("message", "")
    assert busy.get("accepted") is False


@pytest.mark.asyncio
async def test_run_now_background_returns_immediately(scheduler, monkeypatch):
    import asyncio

    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow(args):
        started.set()
        await release.wait()
        return 0

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_nightly",
        _slow,
    )
    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline._parse_args",
        lambda argv=None: object(),
    )
    out = await scheduler.run_now(background=True)
    assert out.get("accepted") is True
    assert out["last_status"] == "running"
    await asyncio.wait_for(started.wait(), timeout=1)
    busy = await scheduler.run_now(background=True)
    assert busy.get("accepted") is False
    release.set()
    await asyncio.sleep(0.05)
    assert scheduler.running is False
    assert scheduler.last_status == "ok"


@pytest.mark.asyncio
async def test_run_now_failure_detail_surfaces_args_errors(scheduler, monkeypatch):
    """2026-12-11 新增：run_nightly 返回非 0 退出码（没有抛异常）时，之前
    last_message 永远是"退出码 N"，看不出六步里具体哪一步、为什么失败。
    现在 run_nightly 把失败原因挂在 args.errors 上（见
    nightly_pipeline.py::run_nightly），_execute() 要把它拼成人能看懂的
    一行话，不是重新退回"退出码 N"。"""

    async def _failed_without_raising(args):
        args.errors = ["completeness: 最近 10 天全市场日线覆盖率 88.89% 低于阈值"]
        return 1

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_nightly",
        _failed_without_raising,
    )
    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline._parse_args",
        lambda argv=None: __import__("argparse").Namespace(),
    )
    out = await scheduler.run_now()
    assert out["last_status"] == "error"
    assert "退出码" not in out["last_message"]
    assert "完整性抽查" in out["last_message"] or "覆盖率" in out["last_message"]


@pytest.mark.asyncio
async def test_run_now_failure_without_errors_falls_back_to_exit_code(scheduler, monkeypatch):
    """args.errors 为空（比如 run_nightly 收尾代码本身炸了，还没来得及
    append 到 errors）时，退回旧的"退出码 N"兜底，不能因为取不到 errors
    就什么都不显示。"""

    async def _failed_no_detail(args):
        args.errors = []
        return 1

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_nightly",
        _failed_no_detail,
    )
    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline._parse_args",
        lambda argv=None: __import__("argparse").Namespace(),
    )
    out = await scheduler.run_now()
    assert out["last_status"] == "error"
    assert "退出码 1" in out["last_message"]


@pytest.mark.asyncio
async def test_run_now_error_and_loop_trigger(scheduler, monkeypatch):
    async def _boom(args):
        raise RuntimeError("pipeline boom")

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_nightly",
        _boom,
    )
    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline._parse_args",
        lambda argv=None: object(),
    )
    out = await scheduler.run_now()
    assert out["last_status"] == "error"
    assert "boom" in out["last_message"]

    calls = {"n": 0}

    async def _exec():
        calls["n"] += 1
        scheduler.running = False

    monkeypatch.setattr(scheduler, "_execute", _exec)
    scheduler.enabled = True
    scheduler.running = False
    scheduler.next_run = (datetime.now() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")

    async def _sleep(_):
        raise asyncio.CancelledError()

    import asyncio

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    with pytest.raises(asyncio.CancelledError):
        await scheduler._loop()
    assert calls["n"] == 1


def test_restart_after_missed_slot_catches_up_immediately(tmp_path, monkeypatch):
    """进程在定点前崩溃、重启时已经过了那个点：不能顺延到下一个交易日。"""
    state = tmp_path / "scheduler_state.json"
    monkeypatch.setattr(ns, "STATE_DIR", tmp_path)
    monkeypatch.setattr(ns, "STATE_PATH", state)

    missed_at = datetime(2026, 12, 9, 21, 0, 0)
    state.write_text(
        json.dumps(
            {
                "enabled": True,
                "hour": 21,
                "minute": 0,
                "last_run": "2026-12-08 21:00:00",
                "last_status": "ok",
                "last_message": "完成",
                "next_run": missed_at.strftime("%Y-%m-%d %H:%M:%S"),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ns, "_now", lambda: missed_at + timedelta(hours=1))
    sched = ns.NightlyScheduler()
    # 立即补跑：next_run 被拉回"现在"，不是顺延到下一个交易日。
    assert sched.next_run == (missed_at + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")


def test_restart_clears_stale_running_status(tmp_path, monkeypatch):
    """进程被杀时状态文件可能停在 running：重启应标成中断，避免 UI 永久 Running。"""
    state = tmp_path / "scheduler_state.json"
    monkeypatch.setattr(ns, "STATE_DIR", tmp_path)
    monkeypatch.setattr(ns, "STATE_PATH", state)
    state.write_text(
        json.dumps(
            {
                "enabled": True,
                "hour": 21,
                "minute": 0,
                "last_run": "2026-12-09 16:04:59",
                "last_status": "running",
                "last_message": "nightly_pipeline 执行中",
                "next_run": "2026-12-09 21:00:00",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ns, "_now", lambda: datetime(2026, 12, 9, 16, 30, 0))
    sched = ns.NightlyScheduler()
    assert sched.running is False
    assert sched.last_status == "error"
    assert "中断" in sched.last_message


def test_restart_after_already_ran_does_not_rerun(tmp_path, monkeypatch):
    """定点已过，但那之后已经成功跑过——不是漏跑，不应该被当成补跑触发。"""
    state = tmp_path / "scheduler_state.json"
    monkeypatch.setattr(ns, "STATE_DIR", tmp_path)
    monkeypatch.setattr(ns, "STATE_PATH", state)

    past_slot = datetime(2026, 12, 9, 21, 0, 0)
    now = past_slot + timedelta(minutes=5)
    state.write_text(
        json.dumps(
            {
                "enabled": True,
                "hour": 21,
                "minute": 0,
                "last_run": past_slot.strftime("%Y-%m-%d %H:%M:%S"),
                "last_status": "ok",
                "last_message": "完成",
                "next_run": past_slot.strftime("%Y-%m-%d %H:%M:%S"),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(ns, "_now", lambda: now)
    sched = ns.NightlyScheduler()
    # 已经成功跑过了，next_run 应该顺延到下一个交易日，不是"现在"。
    assert sched.next_run != now.strftime("%Y-%m-%d %H:%M:%S")
    assert datetime.strptime(sched.next_run, "%Y-%m-%d %H:%M:%S") > now


def test_main_is_deprecated_guard(tmp_path, monkeypatch, capsys):
    """旧 CLI 与新 Web 调度器共用 state，必须拒绝启动而不是双触发。"""
    monkeypatch.setattr(ns, "STATE_DIR", tmp_path)
    monkeypatch.setattr(ns, "STATE_PATH", tmp_path / "scheduler_state.json")
    ns.scheduler = ns.NightlyScheduler()
    state = tmp_path / "scheduler_state.json"
    before = state.read_text(encoding="utf-8") if state.exists() else None
    code = ns.main(["--disable", "--time", "20:00"])
    assert code != 0
    assert "已废弃" in capsys.readouterr().err
    # 旧 CLI 不得改动 state，避免覆盖 Web 进程内的调度状态
    after = state.read_text(encoding="utf-8") if state.exists() else None
    assert after == before
