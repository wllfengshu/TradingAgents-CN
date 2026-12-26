"""交易名额隔离 / 清空订单前券商核对 / 交易日历非阻塞 修复的单测。

对应审查结论：
- P0-1 立即跑、重新生成订单必须传 slot_group="trading"；
- P0-2 只有 intraday 走交易专用名额；等名额超时有界并落调度失败状态；
- P0-3 券商轮询失败（orders_ok != 1）必须 fail-closed 拒绝清空；
- P1-4 交易日历只在 worker 线程预热，同步路径只读缓存；
- P1-5 调度停机后排队线程拿到名额也不得再执行执行体。
"""
from __future__ import annotations

import asyncio
import json
import threading
import time as _time
from datetime import datetime
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# job_store：交易名额等待超时 / 取消排队线程
# ---------------------------------------------------------------------------
def test_acquire_slot_timeout_and_abort(monkeypatch):
    from web.backend import job_store as js
    from web.backend.job_store import Job, JobStore

    job = Job(id="j-slot", kind="k")
    slots = threading.BoundedSemaphore(1)
    assert slots.acquire(timeout=0.01)
    try:
        with pytest.raises(RuntimeError, match="等待交易并发名额超时"):
            JobStore._acquire_isolated_slot(job, slots, timeout=0.05)
    finally:
        slots.release()

    # _run_isolated 走 trading 分组：名额被占满时超时抛错且不进入 coro
    monkeypatch.setattr(js, "_TRADING_ACQUIRE_TIMEOUT_SECONDS", 0.05)
    occupied = threading.BoundedSemaphore(1)
    assert occupied.acquire(timeout=0.01)
    monkeypatch.setattr(js, "_trading_slots", occupied)
    called = []
    try:
        with pytest.raises(RuntimeError, match="等待交易并发名额超时"):
            JobStore._run_isolated(
                Job(id="j-slot2", kind="k"), lambda j: called.append(j.id), "trading"
            )
        assert called == []
    finally:
        occupied.release()

    # 已终止的任务直接抛「已手动终止」，不占名额
    aborted = Job(id="j-abort", kind="k", abort_requested=True)
    with pytest.raises(RuntimeError, match="已手动终止"):
        JobStore._acquire_isolated_slot(aborted, slots, timeout=0.05)


@pytest.mark.asyncio
async def test_cancel_while_queued_signals_isolated_thread(monkeypatch):
    """wait=True 的隔离任务在排队等名额时被取消：线程要收到 abort 标记并退出。"""
    from web.backend import job_store as js
    from web.backend.job_store import JobStore

    store = JobStore()

    async def _persist(job):
        return None

    monkeypatch.setattr(store, "_persist", _persist)

    # 占满通用名额，让任务停在 queued 等名额
    assert js._isolated_slots.acquire(timeout=0.1)
    assert js._isolated_slots.acquire(timeout=0.1)
    ran = []

    async def _coro(job):
        ran.append(job.id)
        return {"status": "ok"}

    task = asyncio.create_task(
        store.run("t_queue", _coro, isolated=True, wait=True)
    )
    try:
        await asyncio.sleep(0.2)
        job = store.list()[0]
        assert job.status == "queued"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert job.abort_requested is True
        assert job.status == "error" and "已取消" in job.message
        # 线程最长 0.5s 轮询一次 abort 标记；给足时间确认它退出且未执行 coro
        await asyncio.sleep(0.7)
        assert ran == []
    finally:
        js._isolated_slots.release()
        js._isolated_slots.release()


# ---------------------------------------------------------------------------
# _base：调度器名额分组 / 等名额失败收口 / 停机拦截 / 交易日历
# ---------------------------------------------------------------------------
def _make_sched(tmp_path, monkeypatch, key="intraday"):
    from web.backend.job_scripts import _base

    monkeypatch.setattr(_base, "OUTPUT_ROOT", tmp_path / "output")
    ran = []
    sched = _base.JobScheduler(
        key=key, task_name="UT", cn_name="UT任务", hour=9, minute=0,
        log_name="ut_iso_log", poll_seconds=1,
        executor=lambda: (ran.append(1) or {"status": "ok", "message": "完成"}),
    )
    sched.state_dir = tmp_path
    sched.state_path = tmp_path / "state.json"
    sched.next_run = "2026-12-25 09:15:00"
    return sched, ran


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,expected",
    [
        ("intraday", "trading"),
        ("premarket", "user"),
        ("nightly", "user"),
        ("postmarket", "user"),
    ],
)
async def test_execute_scheduled_slot_group_by_key(tmp_path, monkeypatch, key, expected):
    from web.backend import job_store as store_mod

    sched, ran = _make_sched(tmp_path, monkeypatch, key=key)
    seen = []

    class _Job:
        id = "ut-job"
        status = "ok"
        message = ""
        abort_requested = False

    async def _fake_run(kind, factory, **kw):
        seen.append((kind, kw.get("slot_group"), kw.get("wait")))
        await factory(_Job())
        return _Job

    monkeypatch.setattr(store_mod.job_store, "run", _fake_run)
    monkeypatch.setattr(store_mod.job_store, "log", lambda jid, line: None)
    await sched._execute_scheduled()
    assert seen == [(sched.job_kind, expected, True)]
    assert ran and sched.last_status == "ok" and sched.running is False


@pytest.mark.asyncio
async def test_execute_scheduled_slot_timeout_marks_error(tmp_path, monkeypatch):
    """等名额超时执行体没起来：调度状态记 error + 企微告警 + 事件日志，不再静默。"""
    from web.backend import job_store as store_mod
    from zstock.monitor_management import alerts as alerts_mod

    monkeypatch.setenv("MONITOR_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    sent = []

    async def _fake_alert(text):
        sent.append(text)
        return True

    monkeypatch.setattr(alerts_mod, "send_alert_async", _fake_alert)
    sched, ran = _make_sched(tmp_path, monkeypatch, key="intraday")

    class _Job:
        id = "ut-job"
        status = "error"
        message = "等待交易并发名额超时（30s），本次放弃执行"
        abort_requested = False

    async def _fake_run(kind, factory, **kw):
        return _Job

    monkeypatch.setattr(store_mod.job_store, "run", _fake_run)
    await sched._execute_scheduled()
    assert ran == []
    assert sched.last_status == "error"
    assert "等待交易并发名额超时" in sched.last_message
    assert sched.running is False
    # 未进执行体 → 任务自己的 alert_session 没覆盖到：必须补企微 + 事件日志
    assert len(sent) == 1
    assert "定时任务到点未启动" in sent[0]
    assert "等待交易并发名额超时" in sent[0]
    rows = [
        json.loads(line)
        for line in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(
        r["kind"] == "scheduler" and r["status"] == "error" and "未启动" in r["summary"]
        for r in rows
    )


def test_missed_1455_tick_retries_inside_tail_hedge_window(tmp_path, monkeypatch):
    """14:55 拍被占名额/手动立即跑跨过 14:55：下一拍必须落在 14:56（避险窗口内），
    而不是直接跳到 15:01 把当日盘尾避险整拍丢掉。"""
    from web.backend.job_scripts import _base
    from zstock.common.utils import common_utils as cu

    monkeypatch.setattr(
        cu, "trading_day_status_cached",
        lambda day: day in {"2026-12-25", "2026-12-28"},
    )
    monkeypatch.setattr(_base, "_now", lambda: datetime(2026, 12, 25, 14, 55, 12))
    monkeypatch.setattr(_base, "OUTPUT_ROOT", tmp_path / "output")
    sched = _base.JobScheduler(
        key="intraday", task_name="UT", cn_name="UT任务", hour=9, minute=15,
        log_name="ut_iso_log", interval_minutes=True, poll_seconds=1,
        executor=lambda: {"status": "ok"},
    )
    sched.state_dir = tmp_path
    sched.state_path = tmp_path / "state.json"
    assert sched.claim() is True  # 模拟 14:55 拍到点占位
    sched.last_run = "2026-12-25 14:55:00"
    sched.release_claim()  # 14:55 拍在 14:55:12 收口（未跑成避险/被别处阻断）
    assert sched.next_run == "2026-12-25 14:56:00"
    assert sched.running is False

    # 逐分钟续到 14:59 末拍，15:01 收口；15:01 之后才是下一交易日
    monkeypatch.setattr(_base, "_now", lambda: datetime(2026, 12, 25, 14, 59, 10))
    sched.enabled = True
    sched._recompute_next()
    assert sched.next_run == "2026-12-25 15:01:00"
    monkeypatch.setattr(_base, "_now", lambda: datetime(2026, 12, 25, 15, 1, 5))
    sched._recompute_next()
    assert sched.next_run == "2026-12-28 09:15:00"


@pytest.mark.asyncio
async def test_execute_scheduled_stopping_blocks_executor(tmp_path, monkeypatch):
    """停机后排队线程拿到名额：_run 必须直接拒绝，不能再进执行体。"""
    from web.backend import job_store as store_mod

    sched, ran = _make_sched(tmp_path, monkeypatch, key="intraday")

    class _Job:
        id = "ut-job"
        status = "error"
        message = ""
        abort_requested = False

    async def _fake_run(kind, factory, **kw):
        sched._stopping = True  # 模拟 stop() 发生在排队期间
        try:
            await factory(_Job)
        except RuntimeError as e:
            _Job.message = str(e)
        return _Job

    monkeypatch.setattr(store_mod.job_store, "run", _fake_run)
    await sched._execute_scheduled()
    assert ran == []
    assert sched.last_status == "error"
    assert "调度已停止" in sched.last_message
    assert sched.running is False


@pytest.mark.asyncio
async def test_warm_trading_calendar_paths(monkeypatch):
    from web.backend.job_scripts import _base
    from zstock.common.utils import common_utils as cu

    calls = []

    def _fake_status(day):
        calls.append(day)
        return True

    monkeypatch.setattr(cu, "trading_day_status", _fake_status)
    monkeypatch.setattr(cu, "_TRADE_CALENDAR_CACHE", None)
    monkeypatch.setattr(_base, "_calendar_warm_at", -1e18)

    # 缓存缺失 + 非 force：不触网（退化为只跳周末）
    await _base.warm_trading_calendar()
    assert calls == []

    # force：在 worker 线程里拉一次
    await _base.warm_trading_calendar(force=True)
    assert len(calls) == 1

    # 缓存新鲜（<10 分钟）：跳过
    monkeypatch.setattr(cu, "_TRADE_CALENDAR_CACHE", (_time.monotonic(), {"2026-12-25"}))
    await _base.warm_trading_calendar()
    assert len(calls) == 1

    # 缓存过期但上次尝试刚发生（退避窗口内）：跳过
    monkeypatch.setattr(
        cu, "_TRADE_CALENDAR_CACHE", (_time.monotonic() - 700.0, {"2026-12-25"})
    )
    await _base.warm_trading_calendar()
    assert len(calls) == 1

    # 退避也过期：续期一次
    monkeypatch.setattr(_base, "_calendar_warm_at", -1e18)
    await _base.warm_trading_calendar()
    assert len(calls) == 2

    # 预热抛错只记 debug，不外抛
    def _boom(day):
        raise RuntimeError("ak down")

    monkeypatch.setattr(cu, "trading_day_status", _boom)
    monkeypatch.setattr(_base, "_calendar_warm_at", -1e18)
    await _base.warm_trading_calendar(force=True)


def test_next_weekday_holiday_skip_and_no_none(monkeypatch):
    from web.backend.job_scripts import _base
    from zstock.common.utils import common_utils as cu

    # 2026 国庆：10-01(四) ~ 10-07(三) 休市，10-08(四) 开市
    monkeypatch.setattr(cu, "_TRADE_CALENDAR_CACHE", (0.0, {"2026-09-30", "2026-10-08"}))
    out = _base._next_weekday(9, 15, datetime(2026, 9, 30, 16, 0))
    assert out == datetime(2026, 10, 8, 9, 15)

    # 日历异常（30 天都查不到交易日）：也返回兜底日期，绝不返回 None
    monkeypatch.setattr(cu, "_TRADE_CALENDAR_CACHE", (0.0, set()))
    fallback = _base._next_weekday(9, 15, datetime(2026, 9, 30, 16, 0))
    assert fallback == datetime(2026, 10, 31, 9, 15)


def test_next_intraday_minute_skips_holiday(tmp_path, monkeypatch):
    from zstock.common.utils import common_utils as cu

    sched, _ = _make_sched(tmp_path, monkeypatch, key="intraday")
    monkeypatch.setattr(cu, "_TRADE_CALENDAR_CACHE", (0.0, {"2026-10-08"}))
    # 10-01 周四但国庆休市 → 顺延到节后首个交易日 9:15
    assert sched._next_intraday_minute(datetime(2026, 10, 1, 9, 20)) == datetime(
        2026, 10, 8, 9, 15
    )


# ---------------------------------------------------------------------------
# routers/jobs.py：立即跑 / 重新生成订单传入交易名额
# ---------------------------------------------------------------------------
class _FakeSched:
    cn_name = "盘中任务"
    last_status = "ok"
    last_message = "完成"
    last_run = None
    last_log_file = None

    def __init__(self):
        self.running = False

    def claim(self):
        self.running = True
        return True

    def release_claim(self):
        self.running = False

    def status(self):
        return {"task": self.cn_name, "status": "Running"}

    async def _execute(self, claimed=False):
        self.last_status = "ok"


@pytest.mark.asyncio
async def test_trading_run_route_passes_slot_group(monkeypatch):
    from web.backend.routers import jobs as jobs_mod

    seen = []

    async def _fake_run(kind, factory, **kw):
        seen.append((kind, kw.get("slot_group")))
        return SimpleNamespace(id="job-1")

    monkeypatch.setattr(jobs_mod.job_store, "run", _fake_run)

    for key in ("intraday", "postmarket"):
        sched = _FakeSched()
        monkeypatch.setattr(jobs_mod, "_trading_scheduler", lambda k, s=sched: s)
        _, action = jobs_mod._make_trading_routes(key)
        out = await action(jobs_mod.SchedulerAction(action="run"))
        assert out["accepted"] is True

    assert seen == [
        ("scheduler:trading/intraday", "trading"),
        ("scheduler:trading/postmarket", "user"),
    ]


@pytest.mark.asyncio
async def test_regenerate_orders_route_passes_trading_slot(monkeypatch):
    from web.backend.job_scripts import intraday_0930
    from web.backend.routers import jobs as jobs_mod

    sched = _FakeSched()
    monkeypatch.setattr(jobs_mod, "_trading_scheduler", lambda key: sched)
    monkeypatch.setattr(
        intraday_0930,
        "regenerate_pricing_plan",
        lambda now=None: {
            "session": "连续竞价", "auction_wide_price": False,
            "buy_cap_at_open": False, "price_note": "现价限价",
        },
    )
    monkeypatch.setattr(intraday_0930, "count_generated_orders_today", lambda day=None: 0)

    seen = {}

    async def _fake_run(kind, factory, **kw):
        seen.update(kind=kind, slot_group=kw.get("slot_group"))
        return SimpleNamespace(id="job-r")

    monkeypatch.setattr(jobs_mod.job_store, "run", _fake_run)
    _, action = jobs_mod._make_trading_routes("intraday")
    out = await action(jobs_mod.SchedulerAction(action="regenerate_orders"))
    assert out["accepted"] is True and out["job_id"] == "job-r"
    assert seen == {"kind": "manual:intraday:regenerate_orders", "slot_group": "trading"}


# ---------------------------------------------------------------------------
# intraday_0930：清空订单前券商在途核对
# ---------------------------------------------------------------------------
class _FakeBrokerExec:
    def __init__(self, report=None, docs=None, poll_error=None, new_error=None):
        self.report = report
        self.docs = docs or []
        self.poll_error = poll_error
        self.new_error = new_error

    async def poll_broker_reports(self):
        if self.poll_error:
            raise self.poll_error
        return self.report

    async def query_all_orders(self):
        return self.docs


def _run_guard(monkeypatch, executor):
    from web.backend.job_scripts import intraday_0930 as it

    if isinstance(executor, Exception):
        def _new():
            raise executor
    else:
        def _new():
            return executor
    monkeypatch.setattr(it, "_new_executor", _new)
    monkeypatch.setattr(it, "run_async_with_isolated_db", lambda f: asyncio.run(f()))
    return it.assert_no_active_broker_orders("2026-12-25")


@pytest.mark.parametrize(
    "executor",
    [
        # 桥连上了但 query_stock_orders 失败：poll 不抛、只回 orders_ok=0
        _FakeBrokerExec(report={"orders_ok": 0}),
        # 旧替身/缺标记：不能当成「已核对」
        _FakeBrokerExec(report=None),
        _FakeBrokerExec(report={"status_updates": 0}),
        # 校验前轮询直接抛错
        _FakeBrokerExec(poll_error=RuntimeError("bridge timeout")),
    ],
)
def test_guard_fail_closed_when_broker_query_not_ok(monkeypatch, executor):
    with pytest.raises(RuntimeError, match="无法向 QMT 桥核对在途委托"):
        _run_guard(monkeypatch, executor)


def test_guard_fail_closed_when_bridge_connect_fails(monkeypatch):
    with pytest.raises(RuntimeError, match="无法向 QMT 桥核对在途委托"):
        _run_guard(monkeypatch, ConnectionError("QMT 桥不可用"))


def test_guard_blocks_active_orders_but_ignores_local_and_old(monkeypatch):
    docs = [
        "not-a-dict",
        {"order_id": "settled", "status": "filled", "xt_order_id": "1"},
        {"order_id": "cancelled", "status": "cancelled", "xt_order_id": "2"},
        # 补跑/本地生成：确实没有任何券商委托号与申报时间，才允许豁免
        {"order_id": "backfill", "status": "created", "qmt_submitted": False},
        {"order_id": "bf2", "status": "submitted", "source": "backfill"},
        {"order_id": "local", "status": "created", "qmt_submitted": False},
        {"order_id": "old", "status": "submitted", "xt_order_id": "5",
         "created_at": "2026-12-24T14:00:00+08:00"},
        {"order_id": "live", "status": "submitted", "xt_order_id": "6",
         "created_at": "2026-12-25T09:20:00+08:00"},
        {"order_id": "weird", "status": "unknown_state", "xt_order_id": "7",
         "created_at": "2026-12-25 09:21:00"},
    ]
    ex = _FakeBrokerExec(report={"orders_ok": 1}, docs=docs)
    with pytest.raises(RuntimeError) as ei:
        _run_guard(monkeypatch, ex)
    msg = str(ei.value)
    assert "仍有 2 笔在途委托" in msg
    assert "live(submitted)" in msg and "weird(unknown_state)" in msg
    assert "local" not in msg and "backfill" not in msg and "old" not in msg


def test_guard_passes_when_only_local_or_settled_orders(monkeypatch):
    docs = [
        {"order_id": "a", "status": "created", "qmt_submitted": False},
        {"order_id": "b", "status": "filled", "xt_order_id": "9"},
        {"order_id": "c", "status": "", "qmt_submitted": False},
    ]
    ex = _FakeBrokerExec(report={"orders_ok": 1}, docs=docs)
    assert _run_guard(monkeypatch, ex) is None


def test_guard_blocks_empty_status_and_inconsistent_local_marks(monkeypatch):
    """空状态、带委托号的 backfill/未报单标记、UTC 落库跨日订单都要按在途拦住。"""
    docs = [
        # 状态字段缺失，但已有券商委托号 → 不能当「已终结」跳过
        {"order_id": "nostatus", "xt_order_id": "11",
         "created_at": "2026-12-25T09:20:00+08:00"},
        # 标着 backfill 却已拿到券商委托号：标记与事实矛盾，保守按在途
        {"order_id": "bf-xid", "status": "created", "source": "backfill",
         "xt_order_id": "12", "created_at": "2026-12-25T09:21:00+08:00"},
        # 标着未报单却已有券商委托号 → 同样按在途
        {"order_id": "flag-xid", "status": "submitted", "qmt_submitted": False,
         "xt_order_id": "13", "created_at": "2026-12-25T09:22:00+08:00"},
        # 历史 UTC 落库：2026-12-24T17:30Z 实际是上海 12-25 01:30，不能被当成旧单
        {"order_id": "utc-cross", "status": "submitted", "xt_order_id": "14",
         "created_at": "2026-12-24T17:30:00+00:00"},
    ]
    ex = _FakeBrokerExec(report={"orders_ok": 1}, docs=docs)
    with pytest.raises(RuntimeError) as ei:
        _run_guard(monkeypatch, ex)
    msg = str(ei.value)
    assert "仍有 4 笔在途委托" in msg
    assert "nostatus(unknown)" in msg
    assert "bf-xid(created)" in msg and "flag-xid(submitted)" in msg
    assert "utc-cross(submitted)" in msg


def test_guard_ignores_prev_day_utc_order(monkeypatch):
    """前一天上海时间 23:59（UTC 15:59）的单属于旧日，不阻塞今天清空。"""
    docs = [
        {"order_id": "old-utc", "status": "submitted", "xt_order_id": "21",
         "created_at": "2026-12-24T15:59:00+00:00"},
    ]
    ex = _FakeBrokerExec(report={"orders_ok": 1}, docs=docs)
    assert _run_guard(monkeypatch, ex) is None

    # 空列表/None 也直接放行
    ex2 = _FakeBrokerExec(report={"orders_ok": 1}, docs=None)
    assert _run_guard(monkeypatch, ex2) is None


def test_clear_orders_loads_env_before_broker_guard(monkeypatch):
    from web.backend.job_scripts import intraday_0930 as it

    calls = []
    monkeypatch.setattr(it, "_load_env", lambda: calls.append("env"))

    def _guard(day):
        calls.append(("guard", day))
        raise RuntimeError("券商侧仍有 1 笔在途委托")

    monkeypatch.setattr(it, "assert_no_active_broker_orders", _guard)
    with pytest.raises(RuntimeError, match="在途委托"):
        it.clear_today_generated_orders("2026-12-25")
    assert calls == ["env", ("guard", "2026-12-25")]
    # 异常路径也必须释放盘中执行锁
    assert it._RUN_LOCK.acquire(timeout=0.1)
    it._RUN_LOCK.release()


# ---------------------------------------------------------------------------
# 日历覆盖上限：跨年后 next_run 不能被推到一个月后
# ---------------------------------------------------------------------------
def test_next_weekday_beyond_calendar_scope_degrades_to_weekday(monkeypatch):
    from web.backend.job_scripts import _base
    from zstock.common.utils import common_utils as cu

    # 新浪日历只到 2026-12-31（真实观测到的覆盖上限）
    monkeypatch.setattr(cu, "_TRADE_CALENDAR_CACHE", (0.0, {"2026-12-31"}, "2026-12-31"))
    # 超范围日期：未知（None）而不是休市（False），调度只跳周末
    assert cu.trading_day_status_cached("2027-01-04") is None
    assert _base._next_weekday(8, 0, datetime(2026, 12, 31, 16, 0)) == datetime(2027, 1, 1, 8, 0)
    # 盘中任务下一拍同理：不会被 30 天兜底推到 1 月 31 日
    assert _base._next_weekday(9, 15, datetime(2026, 12, 31, 15, 30)) == datetime(2027, 1, 1, 9, 15)


@pytest.mark.asyncio
async def test_warm_trading_calendar_timeout_does_not_block(monkeypatch):
    from web.backend.job_scripts import _base
    from zstock.common.utils import common_utils as cu

    def _hang(day):
        _time.sleep(0.5)
        return True

    monkeypatch.setattr(cu, "trading_day_status", _hang)
    monkeypatch.setattr(_base, "_CALENDAR_WARM_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(_base, "_calendar_warm_at", -1e18)
    t0 = _time.monotonic()
    await _base.warm_trading_calendar(force=True)
    assert _time.monotonic() - t0 < 0.4  # 超时即返回，不把调度循环拖住


# ---------------------------------------------------------------------------
# routers/orders.py：立即下单 / 手动报价同样走交易名额
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_order_execute_and_manual_quote_use_trading_slot(monkeypatch):
    from web.backend.routers import orders as orders_mod

    seen = []

    async def _fake_run(kind, factory, **kw):
        seen.append((kind, kw))
        return SimpleNamespace(id="job-t", status="ok", message="", result={})

    monkeypatch.setattr(orders_mod.job_store, "run", _fake_run)

    out = await orders_mod.execute_orders(orders_mod.ExecuteOrdersRequest(trade_date="2026-12-25"))
    assert out["job_id"] == "job-t" and out["trade_date"] == "2026-12-25"
    kind, kw = seen[-1]
    assert kind == "order_execute"
    assert kw["isolated"] is True and kw["slot_group"] == "trading"

    out2 = await orders_mod.manual_quote(
        orders_mod.ManualQuoteRequest(code="511090", direction="buy", price=1.5, volume=100)
    )
    assert out2["job_id"] == "job-t"
    kind2, kw2 = seen[-1]
    assert kind2 == "manual:order:quote"
    assert kw2["isolated"] is True and kw2["slot_group"] == "trading" and kw2["wait"] is True
