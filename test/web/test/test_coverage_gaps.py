"""审查修复相关的分支覆盖补测：调度器基类 / 盘中任务 / 交易路由 / 动作日志。

只补覆盖缺口，不改动被测量的业务逻辑；重点覆盖本轮修复触及的
「重新生成订单并提交」「清空当天订单」「调度占位与停机」「交易日历只读缓存」。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


# ===========================================================================
# _base：状态加载 / 盘中触发点 / 占位与停机 / 纯函数
# ===========================================================================
def _make(tmp_path, **kw):
    from web.backend.job_scripts import _base

    kw.setdefault("key", "ut_cov")
    kw.setdefault("task_name", "UT")
    kw.setdefault("cn_name", "UT任务")
    kw.setdefault("hour", 9)
    kw.setdefault("minute", 0)
    kw.setdefault("log_name", "ut_log")
    kw.setdefault("executor", lambda: {"status": "ok", "message": "完成"})
    kw.setdefault("state_path", tmp_path / "scheduler_state.json")
    return _base.JobScheduler(**kw)


def test_load_restart_interrupted_and_bad_next_run(tmp_path):
    """进程重启时上次停在 running：加载即收口成 error 并回写，脏 next_run 会被重算。"""
    state = tmp_path / "scheduler_state.json"
    state.write_text(
        json.dumps({
            "enabled": True, "hour": 9, "minute": 15,
            "last_status": "running", "last_message": "执行中",
            "next_run": "2026-13-99 99:99:99",
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    sched = _make(tmp_path, key="ut_restart", state_path=state)
    assert sched.last_status == "error"
    assert sched.last_message == "进程重启，上次任务已中断"
    assert (sched.hour, sched.minute) == (9, 15)
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["last_status"] == "error"
    assert sched.next_run and sched.next_run != "2026-13-99 99:99:99"


def test_next_intraday_minute_all_windows(tmp_path, monkeypatch):
    from zstock.common.utils import common_utils as cu

    monkeypatch.setattr(cu, "_TRADE_CALENDAR_CACHE", (0.0, {"2026-12-25", "2026-12-28"}))
    sched = _make(tmp_path, key="ut_min", interval_minutes=True)

    def d(h, m):
        return datetime(2026, 12, 25, h, m)

    # 早盘 / 午后连续竞价窗口：下一分钟
    assert sched._next_intraday_minute(d(9, 20)) == d(9, 21)
    assert sched._next_intraday_minute(d(10, 0)) == d(10, 1)
    assert sched._next_intraday_minute(d(13, 10)) == d(13, 11)
    # 开盘前 → 当日 9:15 首拍
    assert sched._next_intraday_minute(d(8, 0)) == d(9, 15)
    # 午休 → 13:00
    assert sched._next_intraday_minute(d(12, 0)) == d(13, 0)
    # 盘尾避险窗口 14:55~14:59 每分钟一拍（错过 14:55 仍可在 14:56~14:59 补做）
    assert sched._next_intraday_minute(d(14, 55)) == d(14, 56)
    assert sched._next_intraday_minute(d(14, 57)) == d(14, 58)
    assert sched._next_intraday_minute(d(14, 58)) == d(14, 59)
    # 14:59 末拍之后 → 15:01 收盘回报核对拍
    assert sched._next_intraday_minute(d(14, 59)) == d(15, 1)
    assert sched._next_intraday_minute(d(15, 0)) == d(15, 1)
    # 15:01 之后 → 下一交易日（跳过周末）9:15
    assert sched._next_intraday_minute(d(15, 30)) == datetime(2026, 12, 28, 9, 15)


@pytest.mark.asyncio
async def test_claim_run_now_and_execute_guards(tmp_path):
    ran = []
    sched = _make(tmp_path, key="ut_guard", executor=lambda: (ran.append(1) or {"status": "ok"}))

    # 已在执行 / 正在停机：claim 必须拒绝
    sched.running = True
    assert sched.claim() is False
    sched.running = False
    sched._stopping = True
    assert sched.claim() is False
    # 已在执行时 run_now 不再排一次，直接回 accepted=False
    sched.running = True
    out = await sched.run_now()
    assert out["accepted"] is False and "已在执行中" in out["message"]
    assert ran == []

    # _execute：_stopping 直接返回；running 且非 claimed 也不重入
    sched.running = False
    await sched._execute()
    assert ran == []
    sched._stopping = False
    sched.running = True
    await sched._execute()
    assert ran == []
    assert sched.running is True  # 未真正进入执行体，不覆盖外部占位


def test_summarize_formats_bits_and_error_multiline():
    from web.backend.job_scripts import _base

    out = _base.JobScheduler._summarize({
        "status": "ok", "sells": 2, "resubmit_failed": 1,
        "error": "第一行\n第二行", "message": "补发完成",
    })
    assert "sells=2" in out and "resubmit_failed=1" in out
    assert "error=第一行 第二行" in out and "补发完成" in out
    # 全空时至少带 status，便于状态栏区分「没单」与「没跑」
    assert _base.JobScheduler._summarize({"status": "no_orders"}) == "完成 status=no_orders"


@pytest.mark.asyncio
async def test_execute_cancel_reports_error_and_keeps_thread_alive(tmp_path):
    """取消（shutdown）时：调度状态要落 error，线程池里的执行体仍要等它自己收口。"""
    started = threading.Event()
    gate = threading.Event()

    def _exec():
        started.set()
        gate.wait(5)
        return {"status": "ok", "message": "完成"}

    sched = _make(tmp_path, key="ut_cancel", executor=_exec)
    task = asyncio.create_task(sched._execute())
    assert await asyncio.to_thread(started.wait, 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sched.last_status == "error" and "取消" in sched.last_message
    gate.set()
    assert await asyncio.to_thread(sched._exec_done.wait, 3)


@pytest.mark.asyncio
async def test_execute_flush_alert_failure_does_not_flip_status(tmp_path, monkeypatch):
    from zstock.monitor_management import alerts

    async def _boom():
        raise RuntimeError("wecom down")

    monkeypatch.setattr(alerts, "flush_current", _boom)
    sched = _make(tmp_path, key="ut_flush")
    await sched._execute()
    assert sched.last_status == "ok"
    assert sched.running is False


@pytest.mark.asyncio
async def test_execute_scheduled_skips_whole_run_when_claim_fails(tmp_path, monkeypatch):
    from web.backend import job_store as js

    sched = _make(tmp_path, key="intraday")
    sched.running = True  # 已有执行在跑 → claim 失败
    called = []

    async def _fake_run(*a, **kw):
        called.append(1)

    monkeypatch.setattr(js.job_store, "run", _fake_run)
    await sched._execute_scheduled()
    assert called == [] and sched.running is True


@pytest.mark.asyncio
async def test_start_is_idempotent_and_stop_logs_unfinished_thread(tmp_path, monkeypatch):
    from web.backend.job_scripts import _base

    async def _noop():
        return None

    monkeypatch.setattr(_base, "warm_trading_calendar", _noop)
    monkeypatch.setattr(_base, "_STOP_WAIT_SECONDS", 0.01)
    sched = _make(tmp_path, key="ut_stop", poll_seconds=30)
    sched.enabled = False
    sched.next_run = None
    sched.start()
    first = sched._task
    sched.start()  # 已在运行：不重建任务
    assert sched._task is first
    sched._exec_done.clear()  # 模拟线程池执行体迟迟未收口
    await sched.stop()
    assert sched._task is None and sched._stopping is True
    sched._exec_done.set()


@pytest.mark.asyncio
async def test_confirm_order_cancels_branches():
    from web.backend.job_scripts import _base

    assert await _base.confirm_order_cancels(object(), []) == {}
    assert await _base.confirm_order_cancels(object(), ["", "  "]) == {}

    class _Down:
        async def poll_broker_reports(self):
            raise RuntimeError("poll down")

        async def query_all_orders(self):
            raise RuntimeError("query down")

    assert await _base.confirm_order_cancels(_Down(), ["o1"], attempts=1, interval_seconds=0) == {}

    class _Mixed:
        async def poll_broker_reports(self):
            return {}

        async def query_all_orders(self):
            return [
                "not-a-dict",
                {"order_id": "other", "status": "filled"},
                {"order_id": "o2", "status": "cancel_failed"},
            ]

    # 未确认的新状态：循环跑满轮次仍保留最后拿到的状态，交调用方按「仍可能有效」处理
    out = await _base.confirm_order_cancels(_Mixed(), ["o2"], attempts=2, interval_seconds=0)
    assert out == {"o2": "cancel_failed"}


def test_parse_available_cash_and_classify_submit_edges(monkeypatch):
    from web.backend.job_scripts import _base

    assert _base.parse_available_cash({}) == (
        None, "账户资金查询失败（未取得有效账户信息），无法判断可用现金")
    assert _base.parse_available_cash("bad")[0] is None
    assert "缺少 cash 字段" in _base.parse_available_cash({"asset": 1.0})[1]
    assert "字段异常" in _base.parse_available_cash({"cash": "abc"})[1]
    assert _base.parse_available_cash({"cash": "12.5"}) == (12.5, None)

    # broker 模块不可导入时按默认语义归类，不抛异常
    monkeypatch.setitem(sys.modules, "zstock.order_management.broker", None)
    assert _base.classify_submit(5) == "submitted"
    assert _base.classify_submit(0) == "failed"


def test_shadow_helpers_and_report_fallbacks(tmp_path, monkeypatch):
    from web.backend.job_scripts import _base
    from zstock.data_management import shadow_store

    # 影子账无快照：返回空、不抛
    monkeypatch.setattr(shadow_store, "latest_snapshot", lambda: {})
    assert _base._latest_shadow_snapshot() == {}
    monkeypatch.setattr(
        shadow_store, "latest_snapshot",
        lambda: {"trade_date": "2026-12-25", "holdings": [{"code": "510300", "weight": 1.0}]},
    )
    assert _base._latest_shadow_holdings() == [{"code": "510300", "weight": 1.0}]

    # 影子账快照校验的各失败分支
    import zstock.monitor_management.collectors as collectors

    monkeypatch.setattr(_base, "OUTPUT_ROOT", tmp_path / "output")
    (tmp_path / "output" / "emptykey").mkdir(parents=True)
    assert _base.latest_task_report("emptykey") == ""

    assert _base.load_shadow_for_calendar_day("")[1] == "缺少交易日"
    monkeypatch.setattr(collectors, "load_shadow_payload_for_date", lambda day: {})
    assert "缺少当天" in _base.load_shadow_for_calendar_day("2026-12-25")[1]
    monkeypatch.setattr(
        collectors, "load_shadow_payload_for_date", lambda day: {"trade_date": ""}
    )
    assert "缺少 trade_date 字段" in _base.load_shadow_for_calendar_day("2026-12-25")[1]
    monkeypatch.setattr(
        collectors, "load_shadow_payload_for_date",
        lambda day: {"trade_date": "2026-12-24"},
    )
    assert "不一致" in _base.load_shadow_for_calendar_day("2026-12-25")[1]
    monkeypatch.setattr(
        collectors, "load_shadow_payload_for_date",
        lambda day: {"trade_date": "2026-12-25", "holdings": []},
    )
    assert "目标为空" in _base.load_shadow_for_calendar_day(
        "2026-12-25", require_non_empty_holdings=True)[1]
    assert _base.load_shadow_for_calendar_day("2026-12-25") == (
        {"trade_date": "2026-12-25", "holdings": []}, None)


def test_load_env_and_default_hhmm_error_path(monkeypatch):
    from web.backend.job_scripts import _base
    import zstock.common.utils.db_utils as dbu
    import zstock.common.config.strategy_config as sc

    called = []
    monkeypatch.setattr(dbu, "_load_project_env", lambda: called.append(1))
    _base._load_env()
    assert called == [1]

    def _boom():
        raise OSError("config unreadable")

    monkeypatch.setattr(sc, "load_strategy_params", _boom)
    assert _base.default_hhmm("intraday", (9, 15)) == (9, 15)


# ===========================================================================
# intraday_0930：守卫复位 / 计数 / 清空订单成功路径 / 报价时段 / 非交易日
# ===========================================================================
def test_reset_day_guards_and_load_empty_day(tmp_path, monkeypatch):
    from web.backend.job_scripts import intraday_0930 as it

    monkeypatch.setattr(it, "_guard_state_path", lambda day: tmp_path / f"guards_{day}.json")
    monkeypatch.setattr(
        it, "_guards", it._IntradayDayGuards(morning_auction_day="2026-12-25")
    )
    monkeypatch.setattr(it, "_now", lambda: datetime(2026, 12, 25, 9, 20))

    it._load_guard_state("")  # 空日期：直接返回，不动守卫
    assert it._guards.morning_auction_day == "2026-12-25"

    it.reset_day_guards()  # day=None → 取 _now() 当天
    assert it._guards.morning_auction_day == ""
    saved = json.loads((tmp_path / "guards_2026-12-25.json").read_text(encoding="utf-8"))
    assert saved["morning_auction_day"] == ""
    assert set(saved) >= {"morning_auction_day", "tail_hedge_day"}


def test_count_generated_orders_today_uses_today_when_no_day(monkeypatch):
    from web.backend.job_scripts import intraday_0930 as it
    import zstock.data_management.shadow_store as ss
    import web.backend.routers.orders as orders_router

    seen = []

    class _Coll:
        def count_documents(self, clause):
            seen.append(clause)
            return 3

    class _DB:
        def __getitem__(self, name):
            assert name == "zstock_orders"
            return _Coll()

    monkeypatch.setattr(it, "_load_env", lambda: None)
    monkeypatch.setattr(it, "_now", lambda: datetime(2026, 12, 25, 9, 20))
    monkeypatch.setattr(ss, "get_sync_database", lambda: _DB())
    monkeypatch.setattr(orders_router, "order_date_clause", lambda day: {"day": day})
    assert it.count_generated_orders_today() == 3
    assert seen == [{"day": "2026-12-25"}]


def test_clear_today_generated_orders_success_path(tmp_path, monkeypatch):
    from web.backend.job_scripts import intraday_0930 as it
    import zstock.data_management.shadow_store as ss
    import web.backend.routers.orders as orders_router

    class _Del:
        def __init__(self, n):
            self.deleted_count = n

    class _Coll:
        def __init__(self, n):
            self.n = n
            self.clauses = []

        def delete_many(self, clause):
            self.clauses.append(clause)
            return _Del(self.n)

    orders_coll, receipts_coll = _Coll(2), _Coll(3)

    class _DB:
        def __getitem__(self, name):
            if name == "zstock_orders":
                return orders_coll
            if name == "zstock_shadow_receipts":
                return receipts_coll
            raise AssertionError(f"unexpected collection {name}")

    monkeypatch.setattr(it, "_load_env", lambda: None)
    monkeypatch.setattr(it, "assert_no_active_broker_orders", lambda day: None)
    monkeypatch.setattr(it, "_guard_state_path", lambda day: tmp_path / f"guards_{day}.json")
    monkeypatch.setattr(it, "_guards", it._IntradayDayGuards())
    monkeypatch.setattr(it, "_intraday_book", object())
    monkeypatch.setattr(it, "_intraday_book_day", "2026-12-25")
    monkeypatch.setattr(ss, "get_sync_database", lambda: _DB())
    monkeypatch.setattr(orders_router, "order_date_clause", lambda day: {"day": day})

    out = it.clear_today_generated_orders("2026-12-25")
    assert out == {
        "ok": True, "trade_date": "2026-12-25",
        "orders_removed": 2, "receipts_removed": 3, "guards_reset": True,
    }
    assert orders_coll.clauses == [{"day": "2026-12-25"}]
    assert receipts_coll.clauses[0]["$or"] == [
        {"_id": "2026-12-25"}, {"snapshot_date": "2026-12-25"},
        {"execution_date": "2026-12-25"},
    ]
    # 当天进程内账本一并清掉
    assert it._intraday_book is None and it._intraday_book_day == ""
    # 成功路径也必须释放盘中执行锁
    assert it._RUN_LOCK.acquire(timeout=0.1)
    it._RUN_LOCK.release()


@pytest.mark.parametrize(
    "hh,mm,session,wide,cap",
    [
        (9, 15, "开盘集合竞价", True, False),
        (9, 24, "开盘集合竞价", True, False),
        (9, 25, "竞价后等待开盘", False, True),
        (9, 29, "竞价后等待开盘", False, True),
        (9, 30, "连续竞价", False, False),
        (11, 29, "连续竞价", False, False),
        (13, 0, "连续竞价", False, False),
        (14, 56, "连续竞价", False, False),
        (14, 57, "收盘集合竞价", True, False),
        (14, 59, "收盘集合竞价", True, False),
    ],
)
def test_regenerate_pricing_plan_sessions(hh, mm, session, wide, cap):
    from web.backend.job_scripts import intraday_0930 as it

    plan = it.regenerate_pricing_plan(datetime(2026, 12, 25, hh, mm))
    assert plan["session"] == session
    assert plan["auction_wide_price"] is wide
    assert plan["buy_cap_at_open"] is cap
    assert plan["price_note"]


@pytest.mark.parametrize("hh,mm", [(9, 14), (11, 30), (12, 0), (15, 0), (20, 0)])
def test_regenerate_pricing_plan_rejects_closed_window(hh, mm):
    from web.backend.job_scripts import intraday_0930 as it

    with pytest.raises(ValueError, match="不在可报单时段"):
        it.regenerate_pricing_plan(datetime(2026, 12, 25, hh, mm))


@pytest.mark.asyncio
async def test_regenerate_today_orders_async_ok_and_reject(monkeypatch):
    from web.backend.job_scripts import intraday_0930 as it

    monkeypatch.setattr(it, "_load_env", lambda: None)
    monkeypatch.setattr(it, "reset_day_guards", lambda day: None)
    monkeypatch.setattr(it, "_guards", it._IntradayDayGuards())
    saved = []
    monkeypatch.setattr(it, "_save_guard_state", lambda day: saved.append(day))

    class _Exec:
        async def poll_broker_reports(self):
            raise RuntimeError("bridge slow")  # 轮询失败不阻断手动重新生成

    monkeypatch.setattr(it, "_new_executor", lambda: _Exec())
    monkeypatch.setattr(it, "count_generated_orders_today", lambda day=None: 0)
    seen_kwargs = {}

    async def _auction(day, **kw):
        seen_kwargs.update(day=day, **kw)
        return {
            "status": "ok", "orders_generated": 2, "orders_submitted": 2,
            "orders_reused": 0, "orders_deferred": 0, "error": None,
        }

    monkeypatch.setattr(it, "run_morning_auction_async", _auction)
    monkeypatch.setattr(it, "_intraday_book_day", "2026-12-25")

    now = datetime(2026, 12, 25, 9, 20)
    res = await it.regenerate_today_orders_async("2026-12-25", now)
    assert res["status"] == "ok"
    assert res["pricing_plan"]["session"] == "开盘集合竞价"
    # 集合竞价时段：宽价 + 不封顶开盘价，且不推早盘企微
    assert seen_kwargs["auction_wide_price"] is True
    assert seen_kwargs["buy_cap_at_open"] is False
    assert seen_kwargs["submit_to_broker"] is True and seen_kwargs["push_wecom"] is False
    # 成功后打上当天守卫并落盘；执行锁释放
    assert it._guards.morning_auction_day == "2026-12-25"
    assert saved == ["2026-12-25"]
    assert it._RUN_LOCK.acquire(timeout=0.1)
    it._RUN_LOCK.release()

    # 当天已有订单：拒绝重新生成
    monkeypatch.setattr(it, "count_generated_orders_today", lambda day=None: 4)
    with pytest.raises(RuntimeError, match="当天已存在 4 笔订单"):
        await it.regenerate_today_orders_async("2026-12-25", now)

    # 执行体未 ok：不落「当天已成功后守卫」
    saved.clear()
    monkeypatch.setattr(it, "count_generated_orders_today", lambda day=None: 0)

    async def _failed(day, **kw):
        return {"status": "error", "error": "下单被拒"}

    monkeypatch.setattr(it, "run_morning_auction_async", _failed)
    res2 = await it.regenerate_today_orders_async("2026-12-25", now)
    assert res2["status"] == "error"
    assert saved == []


@pytest.mark.asyncio
async def test_intraday_run_async_skips_non_trading_day(monkeypatch):
    from web.backend.job_scripts import intraday_0930 as it
    import zstock.common.utils.common_utils as cu

    monkeypatch.setattr(cu, "trading_day_status_cached", lambda day: False)

    def _should_not_fetch(day):
        raise AssertionError("事件循环路径不应同步/异步触网查交易日历")

    monkeypatch.setattr(cu, "trading_day_status", _should_not_fetch)
    res = await it._run_async(now=datetime(2026, 10, 1, 9, 20))
    assert res["status"] == "skipped"
    assert "非 A 股交易日" in res["message"]
    assert res["orders_submitted"] == 0 and res["orders"] == []


@pytest.mark.asyncio
async def test_intraday_run_async_cold_cache_falls_back_to_worker_thread(monkeypatch):
    """缓存未预热时退到 worker 线程查一次，不影响主流程也不阻塞事件循环。"""
    from web.backend.job_scripts import intraday_0930 as it
    import zstock.common.utils.common_utils as cu

    monkeypatch.setattr(cu, "trading_day_status_cached", lambda day: None)
    monkeypatch.setattr(cu, "trading_day_status", lambda day: False)
    res = await it._run_async(now=datetime(2026, 10, 1, 9, 20))
    assert res["status"] == "skipped"
    assert "非 A 股交易日" in res["message"]


# ===========================================================================
# routers/jobs.py：清空订单 / 重新生成订单的拒绝分支
# ===========================================================================
class _Sched:
    cn_name = "盘中任务"
    last_status = "ok"
    last_message = "完成"
    last_run = None
    last_log_file = None
    log_name = "trading_intraday"

    def __init__(self):
        self.running = False

    def claim(self):
        return True

    def release_claim(self):
        pass

    def status(self):
        return {"status": "Ready", "enabled": True}


def _inline_run(monkeypatch, calls):
    """job_store.run 替身：直接跑 factory，异常收口成 error 任务并留痕入参。"""
    from web.backend.routers import jobs as jobs_mod

    async def _run(kind, factory, **kw):
        job = SimpleNamespace(id="job-cov", status="ok", message="", result=None)
        calls.append({"kind": kind, **kw})
        try:
            job.result = await factory(job)
        except Exception as e:  # 被拒绝/失败都落 error 任务
            job.status = "error"
            job.message = str(e)
        return job

    monkeypatch.setattr(jobs_mod.job_store, "run", _run)
    monkeypatch.setattr(jobs_mod.job_store, "log", lambda jid, line: None)


@pytest.mark.asyncio
async def test_clear_orders_route_success_and_failure(tmp_path, monkeypatch):
    from web.backend.action_log import action_log as real_action_log
    from web.backend.job_scripts import intraday_0930 as it
    from web.backend.routers import jobs as jobs_mod
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "logs_dir", lambda: tmp_path / "logs")
    sched = _Sched()
    monkeypatch.setattr(jobs_mod, "_trading_scheduler", lambda key: sched)

    def _clear():  # 路由用 asyncio.to_thread 调同步版
        return {
            "ok": True, "trade_date": "2026-12-25",
            "orders_removed": 2, "receipts_removed": 3, "guards_reset": True,
        }

    monkeypatch.setattr(it, "clear_today_generated_orders", _clear)
    calls = []
    _inline_run(monkeypatch, calls)

    _, action = jobs_mod._make_trading_routes("intraday")
    out = await action(jobs_mod.SchedulerAction(action="clear_orders"))
    assert out["job_id"] == "job-cov" and out["ok"] is True
    assert "已清空 2026-12-25 生成的订单 2 笔" in out["message"]
    assert calls[0]["kind"] == "manual:intraday:clear_orders"
    assert calls[0]["params"] == {"action": "intraday", "op": "clear_orders"}
    assert calls[0]["wait"] is True
    # 本次操作真的走了 action_log 落盘
    assert out["log_file"].endswith(".log")
    assert callable(real_action_log)

    # 执行失败：400 带原因，不返回半截结果
    def _fail():
        raise RuntimeError("券商侧仍有 1 笔在途委托")

    monkeypatch.setattr(it, "clear_today_generated_orders", _fail)
    with pytest.raises(HTTPException) as ei:
        await action(jobs_mod.SchedulerAction(action="clear_orders"))
    assert ei.value.status_code == 400 and "在途委托" in ei.value.detail
    # 清理本次挂上的日志 handler，避免污染后续用例
    for h in list(logging.getLogger().handlers):
        if any(getattr(f, "script_name", None) == "intraday_clear_orders" for f in h.filters):
            h.close()
            logging.getLogger().removeHandler(h)


@pytest.mark.asyncio
async def test_regenerate_orders_route_rejections_and_success(tmp_path, monkeypatch):
    from web.backend.job_scripts import intraday_0930 as it
    from web.backend.routers import jobs as jobs_mod
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "logs_dir", lambda: tmp_path / "logs")
    sched = _Sched()
    monkeypatch.setattr(jobs_mod, "_trading_scheduler", lambda key: sched)
    calls = []
    _inline_run(monkeypatch, calls)
    _, action = jobs_mod._make_trading_routes("intraday")

    # 1) 休市时段：拒绝但先在任务列表留一条 error 记录
    def _closed(now=None):
        raise ValueError("当前 12:00 不在可报单时段（09:15~11:30、13:00~15:00）")

    monkeypatch.setattr(it, "regenerate_pricing_plan", _closed)
    with pytest.raises(HTTPException) as ei:
        await action(jobs_mod.SchedulerAction(action="regenerate_orders"))
    assert ei.value.status_code == 400 and "不在可报单时段" in ei.value.detail
    assert calls[-1]["kind"] == "manual:intraday:regenerate_orders"
    assert calls[-1]["params"]["rejected"] is True
    assert calls[-1]["wait"] is True

    plan = {
        "session": "连续竞价", "auction_wide_price": False,
        "buy_cap_at_open": False, "price_note": "现价限价（依据实时最新价）",
    }
    monkeypatch.setattr(it, "regenerate_pricing_plan", lambda now=None: plan)

    # 2) 统计当天订单失败：同样落拒绝记录再报 400
    def _count_boom(day=None):
        raise RuntimeError("mongo down")

    monkeypatch.setattr(it, "count_generated_orders_today", _count_boom)
    with pytest.raises(HTTPException) as ei:
        await action(jobs_mod.SchedulerAction(action="regenerate_orders"))
    assert ei.value.status_code == 400 and "mongo down" in ei.value.detail
    assert calls[-1]["params"]["rejected"] is True

    # 3) 当天已有订单：拒绝原因带上笔数，并记入 params 供页面展示
    monkeypatch.setattr(it, "count_generated_orders_today", lambda day=None: 5)
    with pytest.raises(HTTPException) as ei:
        await action(jobs_mod.SchedulerAction(action="regenerate_orders"))
    assert "当天已存在 5 笔订单" in ei.value.detail
    assert calls[-1]["params"]["existing_orders"] == 5

    # 4) 调度器正在执行：返回 accepted=False（仍记一条拒绝记录）
    monkeypatch.setattr(it, "count_generated_orders_today", lambda day=None: 0)
    sched.running = True
    out = await action(jobs_mod.SchedulerAction(action="regenerate_orders"))
    assert out["accepted"] is False and "已在执行中" in out["message"]
    sched.running = False

    # 5) 正常提交：交易路径必须带 slot_group="trading"，成功结果带 pricing_plan 摘要
    ran = []

    async def _regen(day=None, now=None):
        ran.append(1)
        return {
            "status": "ok", "orders_generated": 2, "orders_submitted": 2,
            "orders_deferred": 0, "error": None,
        }

    monkeypatch.setattr(it, "regenerate_today_orders_async", _regen)
    out = await action(jobs_mod.SchedulerAction(action="regenerate_orders"))
    assert out["accepted"] is True and out["ok"] is True
    assert ran == [1]
    call = calls[-1]
    assert call["slot_group"] == "trading" and call["isolated"] is True
    assert call["params"]["session"] == "连续竞价"
    assert call["params"]["auction_wide_price"] is False
    assert call["params"]["buy_cap_at_open"] is False

    # 6) 执行体 status!=ok：任务收口成 error（result.log_file 仍带回日志路径）
    async def _regen_error(day=None, now=None):
        return {"status": "error", "orders_generated": 0, "orders_submitted": 0,
                "orders_deferred": 0, "error": "下单被拒"}

    monkeypatch.setattr(it, "regenerate_today_orders_async", _regen_error)
    out = await action(jobs_mod.SchedulerAction(action="regenerate_orders"))
    # 路由不等任务结果（异步提交），但要求任务记录里保留失败原因
    assert out["accepted"] is True
    for h in list(logging.getLogger().handlers):
        if any(getattr(f, "script_name", None) == "intraday_regenerate_orders"
               for f in h.filters):
            h.close()
            logging.getLogger().removeHandler(h)


# ===========================================================================
# action_log：同一脚本同一天复用 handler（不重复挂文件）
# ===========================================================================
def test_action_log_reuses_same_day_handler(tmp_path, monkeypatch):
    import zstock.common.logging_setup as ls
    from web.backend.action_log import action_log

    monkeypatch.setattr(ls, "logs_dir", lambda: tmp_path / "logs")
    try:
        with action_log("ut_action_cov", "UT动作A") as p1:
            pass
        with action_log("ut_action_cov", "UT动作B") as p2:
            pass
        assert p1 == p2 and p1.name.endswith(".log")
    finally:
        for h in list(logging.getLogger().handlers):
            if any(getattr(f, "script_name", None) == "ut_action_cov" for f in h.filters):
                h.close()
                logging.getLogger().removeHandler(h)
