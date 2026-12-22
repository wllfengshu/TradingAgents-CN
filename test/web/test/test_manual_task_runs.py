"""「因子 / 流水线（手动）」4 个「（结束时间）」按钮的后端契约。

覆盖：日期归一化与各任务定点时刻、4 条分派路径确实把「结束日」传下去、
夜跑 --end/起始日回推、trigger 接口接入（kind/message/params/isolated/日志名）。
不动真实调度器、不跑真实下单链路：所有执行体用 monkeypatch 顶掉。
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from web.backend import manual_task_runs as m
from web.backend.routers import data as data_mod


def test_normalize_day():
    assert m.normalize_day("2026-12-18") == "2026-12-18"
    assert m.normalize_day(" 2026-12-18 ") == "2026-12-18"
    for bad in ("", "2026-13-01", "2026-12-32", "18/12/2026", "today"):
        with pytest.raises(ValueError, match="无效的结束日期"):
            m.normalize_day(bad)


def test_target_now_uses_each_tasks_scheduled_clock():
    expected = {
        "task_premarket": "2026-12-18 08:00:00",
        "task_intraday": "2026-12-18 09:15:00",
        "task_postmarket": "2026-12-18 18:00:00",
        "task_nightly": "2026-12-18 20:00:00",
    }
    for action, text in expected.items():
        assert m.target_now(action, "2026-12-18") == datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    with pytest.raises(ValueError, match="未知的手动任务"):
        m.target_now("task_unknown", "2026-12-18")
    with pytest.raises(ValueError, match="无效的结束日期"):
        m.target_now("task_intraday", "bad")


def test_task_metadata_is_complete_and_wired_into_trigger():
    assert set(m.TASK_ACTIONS) == set(m.TASK_LABELS) == set(m.TASK_CLOCK) == set(m.TASK_LOG_NAME)
    assert set(m.TASK_ACTIONS) <= data_mod._ACTIONS
    for action in m.TASK_ACTIONS:
        assert data_mod._ACTION_LOG_NAME[action] == m.TASK_LOG_NAME[action]
        assert m.TASK_LABELS[action].endswith("（结束时间）")
        # 时刻必须能被 strptime 解析
        datetime.strptime(m.TASK_CLOCK[action], "%H:%M:%S")
    # 日志名覆盖测试（test_data_log_file.py）的前提不能因为新增 action 被破坏
    assert not (data_mod._ACTIONS - set(data_mod._ACTION_LOG_NAME))


@pytest.mark.asyncio
async def test_run_manual_task_dispatches_each_action_with_target_date(monkeypatch):
    calls = []

    def _recorder(name):
        def _fn(now):
            calls.append((name, now))
            return {"status": "ok", "message": f"{name} done", "huge": [1, 2, 3]}
        return _fn

    for name in ("_run_premarket", "_run_intraday", "_run_postmarket"):
        monkeypatch.setattr(m, name, _recorder(name))

    async def _nightly(now):
        calls.append(("_run_nightly", now))
        return {"ok": True, "start": "2026-12-03", "end": "2026-12-18"}

    monkeypatch.setattr(m, "_run_nightly", _nightly)

    for action in m.TASK_ACTIONS:
        out = await m.run_manual_task(action, "2026-12-18")
        assert out["ok"] is True and out["action"] == action
        assert out["trade_date"] == "2026-12-18"
        assert out["ran_at"] == m.target_now(action, "2026-12-18").isoformat(sep=" ")
        # 精简结果：不把执行体的大对象落进 job.result
        assert "huge" not in out

    assert [name for name, _ in calls] == [
        "_run_premarket", "_run_intraday", "_run_postmarket", "_run_nightly",
    ]
    assert [now for _, now in calls] == [m.target_now(a, "2026-12-18") for a in m.TASK_ACTIONS]
    # 夜跑额外带起止区间
    out = await m.run_manual_task("task_nightly", "2026-12-18")
    assert out["start"] == "2026-12-03" and out["end"] == "2026-12-18"


@pytest.mark.asyncio
async def test_run_manual_task_tolerates_non_dict_detail(monkeypatch):
    """非 dict 返回不崩，但无法确认成功 → 按失败收口（白名单口径）。"""
    monkeypatch.setattr(m, "_run_premarket", lambda now: "done")
    out = await m.run_manual_task("task_premarket", "2026-12-18")
    assert out["ok"] is False and out["trade_date"] == "2026-12-18"
    assert out["error"]


def test_run_premarket_uses_explicit_now_and_event_source(monkeypatch):
    from zstock.monitor_management.script import premarket_review

    seen = {}

    def _collected(cfg, now, *, use_llm, push, backfill=False):
        seen.update(cfg=cfg, now=now, use_llm=use_llm, push=push, backfill=backfill)
        return {"status": "ok"}

    monkeypatch.setattr(premarket_review, "_run_collected", _collected)
    monkeypatch.setattr(premarket_review, "_load_config", lambda: {"news_limit": 20})
    now = m.target_now("task_premarket", "2026-12-18")
    assert m._run_premarket(now) == {"status": "ok"}
    assert seen["now"] == now
    assert seen["cfg"] == {"news_limit": 20}
    assert seen["use_llm"] is True and seen["push"] is True
    assert seen["backfill"] is True


def test_run_intraday_passes_now_and_skips_qmt_orders(monkeypatch):
    """补跑盘中必须带 skip_qmt_orders=True：只按结束日读数据，不向 QMT 报单。"""
    from web.backend.job_scripts import intraday_0930

    seen = {}

    def _run(*, now=None, skip_qmt_orders=False):
        seen.update(now=now, skip_qmt_orders=skip_qmt_orders)
        return {"status": "ok"}

    monkeypatch.setattr(intraday_0930, "run", _run)
    now = m.target_now("task_intraday", "2026-12-17")
    m._run_intraday(now)
    assert seen["now"] == now and seen["now"].strftime("%Y-%m-%d") == "2026-12-17"
    assert seen["skip_qmt_orders"] is True


def test_run_postmarket_threads_day_into_collectors(monkeypatch):
    from web.backend.job_scripts import postmarket_1800 as pm

    seen = {}

    def _collected(now, *, use_llm, push, day=None):
        seen.update(now=now, use_llm=use_llm, push=push, day=day)
        return {"status": "ok"}

    monkeypatch.setattr(pm, "_run_collected", _collected)
    now = m.target_now("task_postmarket", "2026-12-16")
    m._run_postmarket(now)
    assert seen["day"] == "2026-12-16"
    assert seen["now"] == now
    assert seen["use_llm"] is True and seen["push"] is True


def test_postmarket_collectors_accept_optional_day(monkeypatch):
    from web.backend.job_scripts import postmarket_1800 as pm

    # 三个采集函数都支持 day 且默认仍是今天（定时/立即跑路径不变）
    import inspect
    for fn in (pm.collect_task_states, pm.collect_today_orders, pm.collect_shadow_snapshot):
        assert "day" in inspect.signature(fn).parameters

    monkeypatch.setattr(pm, "run_async_with_isolated_db", lambda factory: asyncio.run(factory()))
    from zstock.common.utils import db_utils
    monkeypatch.setattr(db_utils, "get_database", lambda: {"zstock_orders": _FakeOrders()})

    out = pm.collect_today_orders("2026-12-16")
    assert out["available"] is True and out["total"] == 1
    assert out["items"][0]["order_id"] == "20261216-511090-S"


class _FakeOrders:
    def find(self, query):
        assert query == {"$or": [
            {"submitted_at": {"$regex": "^2026-12-16"}},
            {"created_at": {"$regex": "^2026-12-16"}},
            {"trade_date": "2026-12-16"},
        ]}
        return self

    async def to_list(self, length=None):
        return [{"order_id": "20261216-511090-S", "status": "pending", "direction": "sell"}]


@pytest.mark.asyncio
async def test_run_nightly_builds_end_based_range(monkeypatch):
    import zstock.data_management.script.nightly_pipeline as np

    seen = {}

    def _parse_args(argv):
        seen["argv"] = argv
        return SimpleNamespace(end=None, start=None, sync_days=15, factor_days=5,
                               lookback=120, errors=None)

    async def _run(args):
        seen["args"] = args
        return 0

    monkeypatch.setattr(np, "_parse_args", _parse_args)
    monkeypatch.setattr(np, "run_nightly", _run)
    now = m.target_now("task_nightly", "2026-12-18")
    out = await m._run_nightly(now)
    assert seen["argv"] == ["--end", "2026-12-18"]
    # 起始日从「结束日」回推，而不是从今天回推（否则历史日期会 start > end）
    assert seen["args"].start == "2026-12-03"
    assert out == {"ok": True, "start": "2026-12-03", "end": "2026-12-18"}


@pytest.mark.asyncio
async def test_run_nightly_raises_with_step_errors(monkeypatch):
    import zstock.data_management.script.nightly_pipeline as np

    monkeypatch.setattr(np, "_parse_args", lambda argv: SimpleNamespace(
        end=None, start=None, sync_days=15, factor_days=5, lookback=120,
        errors=["pipeline: 已有夜跑实例在运行"]))

    async def _run(args):
        return 1

    monkeypatch.setattr(np, "run_nightly", _run)
    with pytest.raises(RuntimeError, match="已有夜跑实例在运行"):
        await m._run_nightly(m.target_now("task_nightly", "2026-12-18"))


@pytest.mark.asyncio
async def test_trigger_sync_accepts_manual_task_and_ignores_start(monkeypatch):
    """4 个新 action 走 /api/data/trigger：kind/message/params/isolated 都按结束日口径。"""
    captured = {}

    async def _fake_run(kind, coro_factory, message="", *, isolated=False, params=None):
        captured.update(kind=kind, message=message, isolated=isolated,
                        params=params, coro_factory=coro_factory)
        return SimpleNamespace(id="job-1", status="queued")

    monkeypatch.setattr(data_mod.job_store, "run", _fake_run)
    dispatched = {}

    async def _fake_manual(action, day):
        dispatched.update(action=action, day=day)
        return {"ok": True, "trade_date": day}

    monkeypatch.setattr(m, "run_manual_task", _fake_manual)

    out = await data_mod.trigger_sync(data_mod.TriggerBody(
        action="task_postmarket", start="2026-01-01", end="2026-12-18"))
    assert out["job_id"] == "job-1"
    assert captured["kind"] == "data:task_postmarket"
    assert captured["isolated"] is True
    assert captured["params"] == {
        "action": "task_postmarket",
        "end": "2026-12-18",
        "trade_date": "2026-12-18",
        "note": "按结束日期手动执行，与开始日期无关",
    }
    assert "结束日 2026-12-18" in captured["message"]
    assert "start" not in captured["params"]

    # 真正执行 _dispatch 时只传 end 给 run_manual_task
    import zstock.common.logging_setup as ls
    monkeypatch.setattr(ls, "attach_file_log", lambda name: "/tmp/fake.log")
    result = await captured["coro_factory"](SimpleNamespace(id="job-1"))
    assert dispatched == {"action": "task_postmarket", "day": "2026-12-18"}
    assert result["trade_date"] == "2026-12-18"
    assert "log_file" in result


@pytest.mark.asyncio
async def test_trigger_sync_rejects_unknown_action():
    from fastapi import HTTPException

    with pytest.raises(HTTPException, match="不支持的 action"):
        await data_mod.trigger_sync(data_mod.TriggerBody(action="task_unknown", end="2026-12-18"))


@pytest.mark.asyncio
async def test_intraday_result_surfaces_auction_failure(monkeypatch):
    """盘中一拍 status=ok 但 9:15 集合竞价报单失败时，job.result 必须带出
    orders_submitted=0 与失败原因，不能只给一个空的 message。"""
    monkeypatch.setattr(
        m, "_run_intraday",
        lambda now: {
            "status": "ok",
            "orders_submitted": 0,
            "morning_auction": {
                "status": "error",
                "error": "影子账 signal_trade_date 落后，拒绝真实下单",
            },
        },
    )
    out = await m.run_manual_task("task_intraday", "2026-12-18")
    assert out["status"] == "ok"
    assert out["orders_submitted"] == 0
    assert out["auction_status"] == "error"
    assert "集合竞价报单失败" in out["message"]
    assert "拒绝真实下单" in out["message"]


@pytest.mark.asyncio
async def test_intraday_result_keeps_summary_on_success(monkeypatch):
    """成功时也不把执行体的大对象塞进 job.result，只多带两个摘要字段。"""
    monkeypatch.setattr(
        m, "_run_intraday",
        lambda now: {
            "status": "ok", "orders_submitted": 3,
            "morning_auction": {"status": "ok"}, "orders": [{"order_id": "x"}] * 3,
            "message": "盘尾避险完成",
        },
    )
    out = await m.run_manual_task("task_intraday", "2026-12-18")
    assert out["orders_submitted"] == 3
    assert out["auction_status"] == "ok"
    assert out["message"] == "盘尾避险完成"
    assert "orders" not in out


@pytest.mark.asyncio
async def test_intraday_result_marks_skipped_auction(monkeypatch):
    """补跑跳过报单时 morning_auction.status=skipped：不能被当成报单失败，
    且 job.result 的 message 要说明已跳过 QMT 报单。"""
    monkeypatch.setattr(
        m, "_run_intraday",
        lambda now: {
            "status": "ok", "orders_submitted": 0, "qmt_orders_skipped": True,
            "morning_auction": {"status": "skipped", "reason": "补跑模式跳过 QMT 报单"},
            "message": "补跑模式：已跳过全部 QMT 报单/撤单步骤，不产生真实委托",
        },
    )
    out = await m.run_manual_task("task_intraday", "2026-12-18")
    assert out["status"] == "ok"
    assert out["orders_submitted"] == 0
    assert out["auction_status"] == "skipped"
    assert "集合竞价报单失败" not in out["message"]
    assert "跳过全部 QMT 报单" in out["message"]


@pytest.mark.asyncio
async def test_intraday_result_reports_backfill_generated_orders(monkeypatch):
    """补跑只落库不报单：auction.status=ok 但 orders_generated>0、orders_submitted=0，
    job.result 必须带出 orders_generated，页面才不会把「已落库 N 单」误显示成「0 单」。"""
    monkeypatch.setattr(
        m, "_run_intraday",
        lambda now: {
            "status": "ok", "orders_submitted": 0, "orders_generated": 2,
            "qmt_orders_skipped": True,
            "morning_auction": {
                "status": "ok", "orders_generated": 2, "orders_submitted": 0,
                "submission_skipped": True, "qmt_submitted": False,
            },
            "message": "补跑模式：9:15 集合竞价已生成并落库 2 笔订单（created，qmt_submitted=false）",
        },
    )
    out = await m.run_manual_task("task_intraday", "2026-12-17")
    assert out["status"] == "ok"
    assert out["orders_submitted"] == 0
    assert out["auction_status"] == "ok"
    assert out["orders_generated"] == 2
    assert "已生成并落库 2 笔订单" in out["message"]
