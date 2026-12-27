"""四个定时任务的分支覆盖补充：纯函数、报告渲染、状态加载与异常收口。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime

import pytest

from web.backend.job_scripts import (
    _base,
    nightly_2000,
    postmarket_1800 as pm,
    premarket_0800 as pre,
)
from zstock.monitor_management.script import premarket_review as pr
from zstock.common.job_context import StepFailures


@pytest.fixture(autouse=True)
def _no_real_stockdb_service(monkeypatch):
    """默认不真的拉起本机 stockdb.exe，也不与真实服务抢 pipeline.lock。"""
    import contextlib
    import zstock.common.utils.stockdb_utils as su
    import zstock.data_management.script.nightly_pipeline_lock as lock_mod

    monkeypatch.setattr(
        su, "ensure_stockdb_service",
        lambda **kw: {"ok": True, "started": False, "alive": True, "exe": "stub", "port": 7899},
    )

    @contextlib.contextmanager
    def _free_lock():
        yield True

    monkeypatch.setattr(lock_mod, "nightly_pipeline_locked", _free_lock)


# ---------- 8:00 盘前体检 ----------
def test_premarket_default_hhmm_reads_config_and_falls_back(monkeypatch):
    monkeypatch.setattr(
        "zstock.common.config.strategy_config.load_strategy_params",
        lambda: {"premarket_review": {"schedule_time": "07:45"}},
    )
    assert pre._default_hhmm() == (7, 45)
    monkeypatch.setattr(
        "zstock.common.config.strategy_config.load_strategy_params",
        lambda: {"premarket_review": {"schedule_time": "bad"}},
    )
    assert pre._default_hhmm() == (8, 0)

    def _boom():
        raise OSError("no config")

    monkeypatch.setattr("zstock.common.config.strategy_config.load_strategy_params", _boom)
    assert pre._default_hhmm() == (8, 0)


def test_premarket_sync_task_report_branches(tmp_path, monkeypatch):
    import zstock.monitor_management.script.premarket_review as review

    monkeypatch.setattr(review, "OUTPUT_DIR", tmp_path / "src")
    monkeypatch.setattr(pre, "write_task_report", lambda *a, **kw: tmp_path / "dst.md")
    # 源文件不存在：静默返回
    pre._sync_task_report()
    # 源文件存在：复制正文
    (tmp_path / "src").mkdir(parents=True)
    day = datetime.now().strftime("%Y-%m-%d")
    (tmp_path / "src" / f"{day}.md").write_text("体检正文", encoding="utf-8")
    pre._sync_task_report()

    monkeypatch.setattr(review, "OUTPUT_DIR", None)
    pre._sync_task_report()  # 异常分支不应抛出


def test_premarket_failures_legacy_and_existing_items():
    f = pre._premarket_failures({
        "rules": {"checks": [{"status": "warn", "name": "w"},
                             {"status": "fail", "id": "qmt_ping", "detail": "桥拒绝连接"}]},
        "analysis": None,
        "llm_skip_reason": "HTTP 403",
    })
    assert [i["name"] for i in f.items] == ["规则验证失败", "AI 分析"]
    assert "桥拒绝连接" in f.items[0]["reason"] and "HTTP 403" in f.items[1]["reason"]

    f2 = pre._premarket_failures({"failed_steps": [{"step": "第四步", "name": "推送", "reason": "失败"}]})
    assert len(f2.items) == 1 and f2.items[0]["step"] == "第四步"
    assert not pre._premarket_failures("not-a-dict").has_failures


def test_premarket_wecom_and_degraded_messages():
    msg = pr._format_wecom_message(
        {
            "risk_level": "high", "risk_level_ai": "medium", "summary": "风险高",
            "strategy_readout": "红灯防守", "issues": ["QMT 桥断开"],
            "recommendation": "暂停下单", "premarket_actions": ["检查桥"],
        },
        "prompt",
        rules={"risk_floor": "high", "pass_count": 3, "warn_count": 1, "fail_count": 1},
    )
    for keyword in ("中等", "规则下限抬升", "规则引擎", "策略解读", "QMT 桥断开", "暂停下单", "检查桥"):
        assert keyword in msg

    degraded = pr._format_degraded_message(
        {
            "web_backend_errors": {"available": True, "lines": ["ERROR 1"]},
            "qmt_bridge": {"available": True, "events": [{"type": "timeout"}]},
        },
        {"available": True, "stale_days": 0},
        "HTTP 403",
        rules={
            "pass_count": 1, "warn_count": 0, "fail_count": 1, "risk_floor": "high",
            "checks": [{"status": "fail", "name": "qmt_ping", "detail": "connect False"},
                       {"status": "pass", "name": "ok", "detail": ""}],
        },
    )
    for keyword in ("降级告警", "HTTP 403", "规则引擎", "qmt_ping", "ERROR 1", "timeout", "stale_days=0"):
        assert keyword in degraded

    degraded2 = pr._format_degraded_message(
        {"web_backend_errors": {"available": False, "error": "无日志"},
         "qmt_bridge": {"available": False, "error": "无桥日志"}},
        {"available": False, "error": "无快照"},
        None,
    )
    assert "调仓目标不可用" in degraded2 and "拿不到 Web 后端日志" in degraded2
    assert "拿不到 QMT 下单桥日志" in degraded2 and "原因：未知" in degraded2


def test_premarket_report_renders_rules_analysis_and_failed_steps(tmp_path):
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(pr, "OUTPUT_DIR", tmp_path)
    try:
        now = datetime(2026, 12, 23, 8, 0)
        result = {
            "generated_at": "2026-12-23 08:00:00",
            "rules": {"pass_count": 2, "warn_count": 1, "fail_count": 0,
                      "risk_floor": "none",
                      "checks": [{"status": "warn", "name": "行情略旧", "detail": "T-1"}]},
            "analysis": {"risk_level": "low", "summary": "正常", "strategy_readout": "绿灯",
                         "issues": ["小问题"], "recommendation": "维持", "premarket_actions": ["观察"]},
            "pushed": False, "push_skip_reason": "--no-push",
            "failed_steps": [{"step": "第一步", "name": "采集", "reason": "快讯超时"}],
        }
        pr._write_report(now, "# prompt", result)
        md = (tmp_path / "2026-12-23.md").read_text(encoding="utf-8")
        assert "规则引擎汇总" in md and "绿灯" in md and "开盘前检查" in md
        assert "## 失败步骤（1 步）" in md and "快讯超时" in md
        assert (tmp_path / "2026-12-23.json").is_file()
    finally:
        monkeypatch.undo()


# ---------- 20:00 夜间计算 ----------
def test_nightly_parse_hhmm_and_recover_missed_run():
    assert nightly_2000._parse_hhmm_nightly("21:30") == (21, 30)
    sched = nightly_2000.NightlyScheduler()
    sched.enabled = True
    sched.next_run = "2026-12-23 20:00:00"
    sched.last_run = "2026-12-23 20:00:00"
    sched.last_status = "ok"
    assert sched._recover_missed_run() is False
    sched.last_status = "error"
    assert sched._recover_missed_run() is True
    assert sched.next_run == nightly_2000._now().isoformat(sep=" ")


@pytest.mark.asyncio
async def test_nightly_load_and_refresh_branches(tmp_path, monkeypatch):
    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(nightly_2000.NightlyScheduler, "_other_process_running",
                        staticmethod(lambda: False))
    sched = nightly_2000.NightlyScheduler()
    assert sched.state_path.is_file()
    # 损坏的 JSON
    sched.state_path.write_text("{broken", encoding="utf-8")
    sched._load()
    assert sched.state_path.is_file()

    # 另一进程持有锁：_load 只读不覆盖
    sched.state_path.write_text(json.dumps({
        "last_status": "running", "last_run": "2026-12-23 20:00:00",
        "next_run": "2026-12-24 20:00:00", "enabled": True,
    }), encoding="utf-8")
    monkeypatch.setattr(nightly_2000.NightlyScheduler, "_other_process_running",
                        staticmethod(lambda: True))
    sched._load()
    assert sched._live_elsewhere is True
    assert sched._refresh_after_other_process() is True
    assert sched.last_status == "running"
    assert sched.status()["status"] == "Running"
    # 锁释放但状态仍 running：对方异常退出
    monkeypatch.setattr(nightly_2000.NightlyScheduler, "_other_process_running",
                        staticmethod(lambda: False))
    assert sched._refresh_after_other_process() is False
    assert "未正常收口" in sched.last_message


@pytest.mark.asyncio
async def test_nightly_run_now_direct_and_write_report_branches(tmp_path, monkeypatch):
    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(_base, "OUTPUT_ROOT", tmp_path / "output")
    monkeypatch.setattr(nightly_2000.NightlyScheduler, "_other_process_running",
                        staticmethod(lambda: False))
    sched = nightly_2000.NightlyScheduler()

    called = []

    async def _exec(*, claimed=False):
        called.append(claimed)
        sched.last_status = "ok"
        sched.last_message = "完成"

    monkeypatch.setattr(sched, "_execute", _exec)
    out = await sched.run_now()
    assert out["accepted"] is True and called == [False]

    # 无日志文件：不抛异常
    sched.last_log_file = str(tmp_path / "missing.log")
    sched._write_report([])
    # 长日志 + 失败步骤章节
    long_log = tmp_path / "long.log"
    long_log.write_text("\n".join(["INFO 行"] * 200 + ["每晚流水线结束 摘要: {}"], ), encoding="utf-8")
    sched.last_log_file = str(long_log)
    sched._write_report([{"step": "第三步", "name": "同步日线 OHLCV（stockdb → Mongo）", "reason": "批次失败"}])
    md = (tmp_path / "output/nightly" / f"{datetime.now().strftime('%Y-%m-%d')}.md").read_text(encoding="utf-8")
    assert "执行状态：ok" in md and "## 失败步骤（1 步）" in md and "批次失败" in md
    assert "…" in md


# ---------- 18:00 盘后复盘 ----------
def test_postmarket_collect_task_states_error_branches(tmp_path, monkeypatch):
    monkeypatch.setattr(pm, "PROJECT_ROOT", tmp_path)
    rel = next(iter(pm._SCHEDULER_STATES.values()))
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    states = pm.collect_task_states("2026-12-23")
    label = next(iter(states))
    assert states[label]["available"] is False and "无状态文件" in states[label]["error"]

    path.write_text("{bad json", encoding="utf-8")
    states = pm.collect_task_states("2026-12-23")
    assert "读取失败" in states[label]["error"]

    path.write_text(json.dumps({"last_run": "2026-12-23 18:00:00",
                                "last_status": "ok", "enabled": True}), encoding="utf-8")
    states = pm.collect_task_states("2026-12-23")
    assert states[label]["ran_today"] is True and states[label]["available"] is True


def test_postmarket_prompt_and_messages_cover_all_branches():
    tasks = {
        "今日任务": {"available": True, "ran_today": True, "last_run": "2026-12-23 18:00:00",
                     "last_status": "error", "last_message": "失败"},
        "往日任务": {"available": True, "ran_today": False, "last_run": "2026-12-20 18:00:00",
                     "last_status": "error", "enabled": True},
        "缺失任务": {"available": False, "error": "无状态文件"},
    }
    orders = {"available": False, "error": "Mongo 断开"}
    health = {
        "web_backend_errors": {"available": True, "lines": ["ERROR 1", "ERROR 2"]},
        "qmt_bridge": {"available": True, "events": [{"msg": "timeout"}]},
    }
    news = {"available": True, "items": [{"published_at": "t", "title": "标题", "summary": "摘要"}]}
    shadow = {"available": True, "trade_date": "2026-12-23", "market_grade": "red",
              "book_state": "defense", "volatility_regime": "low",
              "holdings": [{"code": "511090", "weight": 0.9}]}
    prompt = pm.build_prompt(tasks, orders, health, news, shadow=shadow, backfill=True)
    for keyword in ("今日已跑", "今日未运行", "无状态文件", "拿不到今日委托",
                    "市场灯色/状态", "Web 后端日志报错", "QMT 下单桥异常事件", "标题", "调度状态文件为单份最新快照"):
        assert keyword in prompt

    msg = pm._format_wecom_message({"risk_level": "high", "summary": "存在问题",
                                    "issues": ["QMT 桥异常"], "recommendation": "人工介入"})
    assert "严重" in msg and "QMT 桥异常" in msg and "人工介入" in msg

    degraded = pm._format_degraded_message(tasks, orders, "HTTP 403", shadow=shadow)
    for keyword in ("今日失败任务", "今天无运行记录", "今日委托读取失败", "511090"):
        assert keyword in degraded

    no_orders_degraded = pm._format_degraded_message(
        tasks, {"available": True, "total": 0, "by_status": {}}, None
    )
    assert "今日委托 0 笔" in no_orders_degraded


def test_postmarket_sync_stockdb_data_exception(monkeypatch):
    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_stockdb_update_sync",
        lambda day: (_ for _ in ()).throw(RuntimeError("数据更新.exe 缺失")),
    )
    out = pm.sync_stockdb_data("2026-12-23")
    assert out["ok"] is False and "数据更新.exe 缺失" in out["error"]


def test_postmarket_main_no_llm_no_push_calls_run(monkeypatch):
    calls = []
    monkeypatch.setattr(pm, "run", lambda **kw: (calls.append(kw) or {"status": "ok"}))
    assert pm.main(["--no-llm", "--no-push"]) == 0
    assert calls == [{"use_llm": False, "push": False}]


# ---------- _base 公共底座 ----------
def test_base_apply_scheduled_error_uses_job_step_error():
    from zstock.common.job_context import JobStepError

    sched = _base.JobScheduler(
        key="ut", task_name="UT", cn_name="UT任务", hour=9, minute=0,
        log_name="ut_log", executor=lambda: {"status": "ok"},
    )
    _base.apply_scheduled_error(sched, JobStepError("第一步", "采集", "桥不可用"))
    assert sched.last_status == "error"
    assert sched.last_message == "失败 1 步：第一步 采集：桥不可用"
    _base.apply_scheduled_result(sched, RuntimeError("意外异常"))
    assert sched.last_status == "error" and "UT任务" in sched.last_message


@pytest.mark.asyncio
async def test_base_execute_scheduled_and_status(tmp_path, monkeypatch):
    monkeypatch.setattr(_base, "OUTPUT_ROOT", tmp_path / "output")
    sched = _base.JobScheduler(
        key="ut_sched", task_name="UT", cn_name="UT任务", hour=9, minute=0,
        log_name="ut_log", executor=lambda: {"status": "ok", "message": "完成"},
        interval_minutes=True, poll_seconds=1,
    )
    sched.state_dir = tmp_path
    sched.state_path = tmp_path / "state.json"
    info = sched.status()
    assert info["status"] in {"Ready", "Running"}

    import web.backend.job_store as store_mod

    calls = []

    async def _fake_run(job_kind, factory, *, message, isolated, params, wait, slot_group="user"):
        calls.append((job_kind, slot_group))
        await factory(type("Job", (), {"id": "ut-job"})())
        return {"ok": True}

    monkeypatch.setattr(store_mod.job_store, "run", _fake_run)
    monkeypatch.setattr(store_mod.job_store, "log", lambda jid, line: None)
    await sched._execute_scheduled()
    assert calls == [("scheduler:trading/ut_sched", "user")]
    assert sched.last_status == "ok" and sched.running is False


@pytest.mark.asyncio
async def test_base_loop_claim_timeout_and_start_stop(tmp_path, monkeypatch):
    import time

    sched = _base.JobScheduler(
        key="ut_loop", task_name="UT", cn_name="UT任务", hour=9, minute=0,
        log_name="ut_log", executor=lambda: {"status": "ok"}, poll_seconds=0.01,
    )
    sched.state_dir = tmp_path
    sched.state_path = tmp_path / "state.json"
    sched.enabled = False
    sched.next_run = ""
    sched.claim()
    sched._claim_at = time.monotonic() - 1000
    sched.start()
    await asyncio.sleep(0.06)
    assert sched._claim_pending is False
    assert sched.last_message == "异常退出"
    await sched.stop()
    assert sched._task is None


def test_base_run_standalone_cli_branches(tmp_path, monkeypatch):
    import zstock.common.logging_setup as logging_setup

    monkeypatch.setattr(logging_setup, "setup_logging", lambda *a, **kw: None)
    sched = _base.JobScheduler(
        key="ut_cli", task_name="UT", cn_name="UT任务", hour=9, minute=0,
        log_name="ut_log", executor=lambda: {"status": "ok"},
    )
    sched.state_dir = tmp_path
    sched.state_path = tmp_path / "state.json"
    assert _base.run_standalone(sched, description="UT", argv=["--time", "09:30", "--disable"]) == 0
    assert (sched.hour, sched.minute, sched.enabled) == (9, 30, False)

    async def _fake_execute(self, *, claimed=False):
        self.last_status = "ok"
        self.last_message = "完成"

    monkeypatch.setattr(_base.JobScheduler, "_execute", _fake_execute)
    assert _base.run_standalone(sched, description="UT", argv=["--run-once"]) == 0
    assert sched.enabled is True and sched.last_status == "ok"


@pytest.mark.asyncio
async def test_nightly_stop_waits_exec_done_event(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(nightly_2000, "_STOP_WAIT_SECONDS", 0.01)
    sched = nightly_2000.NightlyScheduler()
    sched._exec_done_event = threading.Event()
    await sched.stop()
    assert sched._task is None and sched._stopping is True


def test_premarket_review_parse_args_and_main(tmp_path, monkeypatch):
    import zstock.common.logging_setup as logging_setup

    monkeypatch.setattr(logging_setup, "default_log_path", lambda name: tmp_path / f"{name}.log")
    monkeypatch.setattr(logging_setup, "setup_logging", lambda *a, **kw: tmp_path / "premarket_review.log")
    calls = []
    monkeypatch.setattr(pr, "run", lambda **kw: (calls.append(kw) or {"status": "ok", "analysis": {}, "pushed": False}))
    assert pr.main(["--no-llm", "--no-push"]) == 0
    assert calls == [{"use_llm": False, "push": False}]


# ---------- 夜跑 stockdb 更新判定 ----------
@pytest.mark.asyncio
async def test_nightly_run_stockdb_update_all_outcomes(monkeypatch):
    import zstock.common.utils.stockdb_utils as su
    from zstock.data_management.script import nightly_pipeline as np

    monkeypatch.setattr(su, "terminate_stockdb_updater_orphans", lambda: None)
    state = {"result": {}, "has_bar": True}

    monkeypatch.setattr(su, "update_data", lambda **kw: dict(state["result"]))
    monkeypatch.setattr(np, "_stockdb_has_daily_bar",
                        lambda day: asyncio.sleep(0, result=state["has_bar"]))

    # GUI 超时仍在运行 → 真失败
    state["result"] = {"running": True, "returncode": 1}
    with pytest.raises(RuntimeError, match="仍未结束"):
        await np._run_stockdb_update("2026-12-23")

    # 退出码 1 + idle 关闭（正常设计）→ 成功
    state["result"] = {"running": False, "returncode": 1, "closed_after_idle": True}
    out = await np._run_stockdb_update("2026-12-23")
    assert out["ok"] is True and out["closed_after_idle"] is True

    # 退出码 1 + manifest 已更新 → 成功
    state["result"] = {"running": False, "returncode": 1, "manifest_updated": True}
    out = await np._run_stockdb_update("2026-12-23")
    assert out["ok"] is True and out["manifest_updated"] is True

    # 退出码 1 + 无 idle/无 manifest，但本地库已有当日日线 → 按无需更新成功
    state["result"] = {"running": False, "returncode": 1, "stderr": "boom"}
    out = await np._run_stockdb_update("2026-12-23")
    assert out["ok"] is True and out["noop_verified"] is True

    # 同上但本地库没有当日日线 → 真失败
    state["has_bar"] = False
    with pytest.raises(RuntimeError, match="boom"):
        await np._run_stockdb_update("2026-12-23")

    # 正常退出码 0 → 成功
    state["result"] = {"running": False, "returncode": 0}
    out = await np._run_stockdb_update("2026-12-23")
    assert out["ok"] is True


@pytest.mark.asyncio
async def test_nightly_probe_stockdb_latest_daily_branches(monkeypatch):
    import pandas as pd
    import zstock.common.utils.stockdb_utils as su
    from zstock.data_management.script import nightly_pipeline as np

    class _FakeClient:
        def __init__(self, frame):
            self.frame = frame

        def connect(self):
            return True

        def get_bars(self, codes, start, end, frequency="1d"):
            return {"000001": self.frame}

    monkeypatch.setattr(su, "StockDbClient", lambda: _FakeClient(state["frame"]))
    state = {"frame": pd.DataFrame({"trade_date": ["2026-12-21", "2026-12-23"]})}
    assert np._probe_stockdb_latest_daily("2026-12-23") == "2026-12-23"
    assert await np._stockdb_has_daily_bar("2026-12-23") is True

    state["frame"] = pd.DataFrame()
    assert np._probe_stockdb_latest_daily("2026-12-23") == ""
    state["frame"] = pd.DataFrame({"close": [1.0]})
    assert np._probe_stockdb_latest_daily("2026-12-23") == ""
    state["frame"] = pd.DataFrame({"trade_date": ["", "  "]})
    assert np._probe_stockdb_latest_daily("2026-12-23") == ""

    async def _boom(*a, **kw):
        raise OSError("stockdb 不可用")

    monkeypatch.setattr(np.asyncio, "to_thread", _boom)
    assert await np._stockdb_has_daily_bar("2026-12-23") is False


@pytest.mark.asyncio
async def test_nightly_run_nightly_lock_held_records_failed_steps(monkeypatch):
    import contextlib
    import zstock.data_management.script.nightly_pipeline_lock as lock_mod
    from zstock.data_management.script import nightly_pipeline as np

    @contextlib.contextmanager
    def _locked():
        yield False

    monkeypatch.setattr(lock_mod, "nightly_pipeline_locked", _locked)
    args = np._parse_args(["--skip-data-update"])
    assert await np.run_nightly(args) == 1
    assert args.failed_steps == [{
        "step": "启动", "name": "夜跑实例检查",
        "reason": "已有夜跑实例在运行（pipeline.lock），本次拒绝启动",
    }]



@pytest.mark.asyncio
async def test_nightly_first_step_starts_stockdb_service_and_blocks_on_failure(monkeypatch):
    import contextlib
    import zstock.common.utils.stockdb_utils as su
    import zstock.data_management.script.nightly_pipeline_lock as lock_mod
    from zstock.data_management.script import nightly_pipeline as np

    @contextlib.contextmanager
    def _locked():
        yield True

    monkeypatch.setattr(lock_mod, "nightly_pipeline_locked", _locked)
    calls = []
    monkeypatch.setattr(su, "ensure_stockdb_service",
                        lambda **kw: (calls.append("start") or {"ok": True, "started": True}))
    monkeypatch.setattr(np, "_run_stockdb_update", lambda day: asyncio.sleep(0, result={"ok": True}))
    monkeypatch.setattr(np, "_run_ohlcv_sync", lambda *a: asyncio.sleep(0, result={"ok": True}))
    monkeypatch.setattr(np, "_run_capital_flow_sync", lambda *a: asyncio.sleep(0, result=1))
    monkeypatch.setattr(np, "_run_lhb_sync", lambda *a: asyncio.sleep(0, result={"ok": True}))
    monkeypatch.setattr(np, "_run_precompute", lambda *a: asyncio.sleep(0, result={"ok": True}))
    monkeypatch.setattr(np, "_run_shadow", lambda *a: asyncio.sleep(0, result={"ok": True}))
    monkeypatch.setattr("zstock.data_management.script.audit_db_completeness.quick_completeness_check",
                        lambda *a: asyncio.sleep(0, result={"ok": True, "calendar_coverage_pct": 100}))
    monkeypatch.setattr("zstock.data_management.db.connection.close_storage",
                        lambda: None)
    args = np._parse_args([])
    assert await np.run_nightly(args) == 0
    assert calls == ["start"]

    # 服务启动失败：直接终止流水线，记「第一步」失败原因，后续步骤不执行
    calls.clear()
    monkeypatch.setattr(su, "ensure_stockdb_service",
                        lambda **kw: (_ for _ in ()).throw(su.StockDbError("stockdb.exe 未监听 7899")))
    args = np._parse_args([])
    assert await np.run_nightly(args) == 1
    assert calls == []
    assert len(args.failed_steps) == 1
    assert args.failed_steps[0]["step"] == "第一步"
    assert args.failed_steps[0]["name"] == "启动 stockdb 本地服务"
    assert "7899" in args.failed_steps[0]["reason"]


def test_postmarket_before_step6_starts_stockdb_service_and_blocks_on_failure(tmp_path, monkeypatch, caplog):
    from datetime import datetime as _dt
    import zstock.common.utils.stockdb_utils as su
    import web.backend.job_scripts._base as base

    monkeypatch.setattr(base, "OUTPUT_ROOT", tmp_path / "output")
    monkeypatch.setattr(pm, "OUTPUT_DIR", tmp_path / "output/postmarket")
    from test.store_fakes import FakeOrderStore

    FakeOrderStore().install(monkeypatch)
    monkeypatch.setattr("web.backend.daily_trading_summary._SUMMARY_DIR", tmp_path / "daily_summary")
    monkeypatch.setattr(pm, "collect_task_states", lambda day=None: {})
    monkeypatch.setattr(pm, "collect_today_orders",
                        lambda day=None: {"available": True, "total": 0, "by_status": {},
                                          "by_direction": {}, "bond_bought": 0})
    monkeypatch.setattr(pm, "collect_shadow_snapshot", lambda day=None: {
        "available": True, "required_trade_date": "2026-12-23", "trade_date": "2026-12-23",
        "market_grade": "red", "book_state": "defense", "regime": "trend",
        "holdings": [{"code": "511090", "weight": 1.0}], "error": None,
    })
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_system_health",
                        lambda **kw: {"web_backend_errors": {"available": True, "lines": []},
                                      "qmt_bridge": {"available": True, "events": []}})
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_news",
                        lambda **kw: {"available": True, "items": []})
    monkeypatch.setattr(pm, "_load_config", lambda: {"risk_alert_threshold": "medium",
                                                     "news_limit": 20, "log_lookback_hours": 12})

    # 该用例走真实的盘后复盘主链路，必须顶掉所有会落库/读实盘账户的下游，
    # 否则跑 UT 会给「今天」写入一条 daily_reconciliation、回写 zstock_orders，
    # 污染页面与后续日结数据。
    import unittest.mock as mock

    import web.backend.daily_reconciliation as daily_mod
    import web.backend.order_reconciliation as order_mod
    import web.backend.shadow_rebalance as shadow_mod

    monkeypatch.setattr(
        "web.backend.daily_trading_summary._actual_portfolio_weights",
        lambda day: {"available": True, "weights": {"511090": 1.0}, "cash": 0.0,
                     "total_value": 1_000_000.0, "error": None},
    )
    monkeypatch.setattr(daily_mod, "save_daily_reconciliation",
                        mock.Mock(return_value={"available": True}))
    monkeypatch.setattr(order_mod, "reconcile_today_orders",
                        mock.Mock(return_value={"available": True, "total": 0}))
    monkeypatch.setattr(shadow_mod, "reconcile_shadow_rebalance",
                        mock.Mock(return_value={"available": True}))

    order = []
    monkeypatch.setattr(su, "ensure_stockdb_service",
                        lambda **kw: (order.append("start") or {"ok": True, "started": True}))
    monkeypatch.setattr(pm, "sync_stockdb_data",
                        lambda day=None: (order.append("sync") or {"ok": True}))
    import logging

    with caplog.at_level(logging.INFO):
        result = pm.run(use_llm=False, push=False)
    assert order == ["start", "sync"]
    assert result["status"] == "ok" and result["stockdb_service"]["started"] is True

    day = _dt.now().strftime("%Y-%m-%d")
    assert (tmp_path / "output/postmarket" / f"{day}.md").is_file()
    assert "第六步开始：启动 stockdb 本地服务" in caplog.text

    # 服务启动失败 → 第六步同步不执行，最终 status=error 且写清失败步骤/原因
    order.clear()
    monkeypatch.setattr(su, "ensure_stockdb_service",
                        lambda **kw: (_ for _ in ()).throw(su.StockDbError("stockdb.exe 未监听 7899")))
    result = pm.run(use_llm=False, push=False)
    assert order == []
    assert result["status"] == "error"
    assert result["failed_steps"][0]["step"] == "第六步"
    assert "启动 stockdb 本地服务" in result["failed_steps"][0]["name"]
    assert "7899" in result["failed_steps"][0]["reason"]


@pytest.mark.asyncio
async def test_nightly_logs_strict_chinese_step_sequence(monkeypatch, caplog):
    """夜跑日志严格按第一步～第八步连续打印，不得出现旧混排步号。"""
    import logging
    from zstock.common.job_context import cn_step
    from zstock.data_management.script import nightly_pipeline as np

    monkeypatch.setattr(np, "_run_stockdb_update", lambda day: asyncio.sleep(0, result={"ok": True}))
    monkeypatch.setattr(np, "_run_ohlcv_sync", lambda *a: asyncio.sleep(0, result={"ok": True}))
    monkeypatch.setattr(np, "_run_capital_flow_sync", lambda *a: asyncio.sleep(0, result=1))
    monkeypatch.setattr(np, "_run_lhb_sync", lambda *a: asyncio.sleep(0, result={"ok": True}))
    monkeypatch.setattr(np, "_run_precompute", lambda *a: asyncio.sleep(0, result={"ok": True}))
    monkeypatch.setattr(np, "_run_shadow", lambda *a: asyncio.sleep(0, result={"ok": True}))
    monkeypatch.setattr("zstock.data_management.script.audit_db_completeness.quick_completeness_check",
                        lambda *a: asyncio.sleep(0, result={"ok": True, "calendar_coverage_pct": 100}))
    monkeypatch.setattr("zstock.data_management.db.connection.close_storage",
                        lambda: None)

    with caplog.at_level(logging.INFO, logger="zstock.data_management.script.nightly_pipeline"):
        args = np._parse_args([])
        assert await np.run_nightly(args) == 0

    text = caplog.text
    expected = [cn_step(idx) for idx, _ in np._STEP_DEFS.values()]
    assert len(expected) == 8 and expected[0] == "第一步" and expected[-1] == "第八步"
    starts = []
    for _, (idx, name) in np._STEP_DEFS.items():
        marker = f"----- {cn_step(idx)}开始：{name}"
        assert marker in text, marker
        starts.append(text.index(marker))
    assert starts == sorted(starts)
    assert "----- 第一步开始：启动 stockdb 本地服务" in text
    assert "----- 第八步结束：" in text
    for legacy in ("[第1步]", "[准备]", "[1/6]", "[6/6]"):
        assert legacy not in text
