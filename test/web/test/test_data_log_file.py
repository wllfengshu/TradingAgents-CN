"""data.py 异步任务的日志文件接线：
1. _ACTION_LOG_NAME 必须覆盖 _ACTIONS 里的每一个 action，否则新加的 action
   会悄悄落到兜底的 f"data_{action}" 文件夹，和其它同类任务用的脚本名不一致。
2. _run 包装器（attach_file_log + 把路径塞进 result["log_file"]）在
   _dispatch 返回各种形态的 dict 时都要正确工作，不覆盖已有的同名 key。

这个文件需要 fastapi（data.py 顶层 import），用项目 .venv 跑：
    .venv/Scripts/python.exe -m pytest test/web/test/test_data_log_file.py
"""

from __future__ import annotations

import pytest
from types import SimpleNamespace

from web.backend.routers import data as data_mod


def test_action_log_name_covers_every_action():
    missing = data_mod._ACTIONS - set(data_mod._ACTION_LOG_NAME)
    assert not missing, f"_ACTION_LOG_NAME 没有覆盖这些 action: {missing}"
    # 值本身不能是空字符串（attach_file_log 会把空字符串兜底成 "zstock"，
    # 悄悄把好几个 action 的日志混到同一个文件夹）。
    for action, name in data_mod._ACTION_LOG_NAME.items():
        assert name.strip(), f"{action} 对应的日志文件夹名不能为空"


class _FakeJob:
    id = "fake-job-id"


@pytest.mark.asyncio
async def test_attach_log_and_run_injects_log_file(tmp_path, monkeypatch):
    """_attach_log_and_run 必须：1）真的调用 attach_file_log 落一份按天
    文件；2）把路径塞进 dispatch 返回的 dict 里当 log_file；3）用的文件夹名
    来自 _ACTION_LOG_NAME 映射，不是 action 本身的原始字符串。"""
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "project_root", lambda: tmp_path)

    async def _dispatch(job):
        return {"ok": True}

    out = await data_mod._attach_log_and_run(_FakeJob(), "ohlcv", _dispatch)
    assert out["ok"] is True
    assert "log_file" in out
    # "ohlcv" 映射到 "sync_ohlcv"，不是 "ohlcv" 或兜底的 "data_ohlcv"。
    assert "sync_ohlcv" in out["log_file"]
    assert "ohlcv" not in out["log_file"].replace("sync_ohlcv", "")


@pytest.mark.asyncio
async def test_attach_log_and_run_does_not_overwrite_existing_log_file(tmp_path, monkeypatch):
    """如果 dispatch 自己的返回值里已经带了 log_file（目前没有任何 action
    这么做，但防止以后改动踩到这个坑），不能被这层包装覆盖掉。"""
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "project_root", lambda: tmp_path)

    async def _dispatch(job):
        return {"ok": True, "log_file": "already-set-by-action"}

    out = await data_mod._attach_log_and_run(_FakeJob(), "lhb", _dispatch)
    assert out["log_file"] == "already-set-by-action"


@pytest.mark.asyncio
async def test_attach_log_and_run_falls_back_for_unmapped_action(tmp_path, monkeypatch):
    """_ACTION_LOG_NAME 漏了的 action（理论上不该发生，被上面那条覆盖率
    测试挡住了）仍要有个安全的兜底名字，不能直接 KeyError。"""
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "project_root", lambda: tmp_path)

    async def _dispatch(job):
        return {"ok": True}

    out = await data_mod._attach_log_and_run(_FakeJob(), "some_future_action", _dispatch)
    assert "data_some_future_action" in out["log_file"]


@pytest.mark.asyncio
async def test_manual_task_log_file_is_named_by_trade_date(tmp_path, monkeypatch):
    """「（结束时间）」补跑 2026-12-18 时，日志必须是
    logs/trading_intraday/2026-12-18.log，而不是运行当天的 2026-12-19.log；
    执行体期间还要标记 active script，避免并发任务日志串进这份文件。"""
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "project_root", lambda: tmp_path)
    captured = {}

    async def _dispatch(job):
        captured["script"] = ls._active_log_script.get()
        captured["day"] = ls._active_log_day.get()
        return {"ok": True}

    out = await data_mod._attach_log_and_run(
        _FakeJob(), "task_intraday", _dispatch, trade_date="2026-12-18"
    )
    assert "trading_intraday" in out["log_file"]
    assert out["log_file"].endswith("2026-12-18.log")
    assert captured["script"] == "trading_intraday"
    assert captured["day"] == "2026-12-18"
    assert (tmp_path / "logs" / "trading_intraday" / "2026-12-18.log").is_file()
    # 包装器退出后必须撤销上下文，不能污染同进程里后续的其它任务。
    assert ls._active_log_script.get() is None
    assert ls._active_log_day.get() is None


@pytest.mark.asyncio
async def test_trade_date_only_applies_to_manual_task_actions(tmp_path, monkeypatch):
    """普通同步 action 即使被误传 trade_date，也不改日志日期（仍按运行当天）；
    但执行期间必须设置 active log script，保证日志只写本脚本文件。"""
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "project_root", lambda: tmp_path)
    captured = {}

    async def _dispatch(job):
        captured["script"] = ls._active_log_script.get()
        captured["day"] = ls._active_log_day.get()
        return {"ok": True}

    out = await data_mod._attach_log_and_run(
        _FakeJob(), "ohlcv", _dispatch, trade_date="2026-12-18"
    )
    assert not out["log_file"].endswith("2026-12-18.log")
    assert "sync_ohlcv" in out["log_file"]
    assert captured["script"] == "sync_ohlcv"
    assert captured["day"] is None
    assert ls._active_log_script.get() is None


@pytest.mark.asyncio
async def test_trigger_passes_end_as_log_trade_date(monkeypatch):
    """_run 必须把用户选的结束日透传给日志包装器，否则日志文件仍按运行当天命名。"""
    captured = {}

    async def _fake_attach(job, action, dispatch, *, trade_date=None):
        captured.update(action=action, trade_date=trade_date)
        return {"ok": True}

    class _Job:
        id = "j1"
        status = "done"

    async def _fake_run(kind, fn, **kwargs):
        captured["params"] = kwargs.get("params")
        captured["isolated"] = kwargs.get("isolated")
        await fn(_FakeJob())
        return _Job()

    monkeypatch.setattr(data_mod, "_attach_log_and_run", _fake_attach)
    monkeypatch.setattr(data_mod.job_store, "run", _fake_run)

    out = await data_mod.trigger_sync(
        data_mod.TriggerBody(action="task_intraday", end="2026-12-18")
    )
    assert out == {"job_id": "j1", "status": "done"}
    assert captured["action"] == "task_intraday"
    assert captured["trade_date"] == "2026-12-18"
    assert captured["params"]["trade_date"] == "2026-12-18"
    assert captured["isolated"] is True


# ---------------------------------------------------------------------------
# 「区间夜间计算任务（无预计算）」：逐交易日跑夜跑 + 跳过因子预计算
# ---------------------------------------------------------------------------

class _FakeOHLCVDB:
    """只需 distinct('trade_date', ...) 返回集合。"""

    def __init__(self, days):
        self._days = days
        self.query = None

    async def distinct(self, field, query):
        assert field == "trade_date"
        self.query = query
        return list(self._days)

    def __getitem__(self, name):
        assert name == data_mod.COL_OHLCV
        return self


@pytest.mark.asyncio
async def test_nightly_range_runs_each_trade_day_with_skip_factors(monkeypatch):
    """区间内每个交易日各跑一遍夜跑，每天 start=end=当日且带 --skip-factors；
    其余参数（sync-days/factor-days/lookback）照常透传。"""
    import zstock.data_management.script.nightly_pipeline as np

    calls = []

    async def _fake_run_nightly(args):
        calls.append((args.start, args.end, args.skip_factors, args.lookback))
        return 0

    monkeypatch.setattr(np, "run_nightly", _fake_run_nightly)

    db = _FakeOHLCVDB(["2026-12-17", "2026-12-15", "2026-12-16"])  # 故意乱序
    out = await data_mod.run_nightly_range_no_precompute(
        "2026-12-15", "2026-12-18", sync_days=15, factor_days=5, lookback=120, db=db
    )

    assert out["ok"] is True and out["skip_precompute"] is True
    assert out["trade_days"] == 3 and out["succeeded"] == 3 and out["failed_days"] == []
    assert calls == [
        ("2026-12-15", "2026-12-15", True, 120),
        ("2026-12-16", "2026-12-16", True, 120),
        ("2026-12-17", "2026-12-17", True, 120),
    ]
    # 区间过滤条件传到行情库
    assert db.query["trade_date"] == {"$gte": "2026-12-15", "$lte": "2026-12-18"}


@pytest.mark.asyncio
async def test_nightly_range_continues_after_failed_day(monkeypatch):
    """某一天失败只记进 failed_days 并继续下一天，最终 ok=False。"""
    import zstock.data_management.script.nightly_pipeline as np

    async def _fake_run_nightly(args):
        if args.end == "2026-12-16":
            args.errors = ["ohlcv: 缺当天数据"]
            return 1
        return 0

    monkeypatch.setattr(np, "run_nightly", _fake_run_nightly)
    db = _FakeOHLCVDB(["2026-12-15", "2026-12-16", "2026-12-17"])
    out = await data_mod.run_nightly_range_no_precompute(
        "2026-12-15", "2026-12-17", db=db
    )

    assert out["ok"] is False
    assert out["succeeded"] == 2
    assert out["failed_days"] == [
        {"trade_date": "2026-12-16", "errors": "ohlcv: 缺当天数据"}
    ]


@pytest.mark.asyncio
async def test_nightly_range_no_trade_days_raises():
    """区间内无交易日行情要明确报错，不能静默跑 0 天冒充成功。"""
    db = _FakeOHLCVDB([])
    with pytest.raises(RuntimeError, match="没有交易日行情"):
        await data_mod.run_nightly_range_no_precompute(
            "2026-12-20", "2026-12-21", db=db
        )


@pytest.mark.asyncio
async def test_trigger_nightly_wires_range_no_precompute(monkeypatch):
    """trigger_sync 的 nightly 分派必须走新的逐日函数，并把用户选的 start/end 透传。"""
    captured = {}

    async def _fake_range(start, end, **kwargs):
        captured.update(start=start, end=end, kwargs=kwargs)
        return {"ok": True, "trade_days": 2}

    monkeypatch.setattr(data_mod, "run_nightly_range_no_precompute", _fake_range)

    async def _fake_attach(job, action, dispatch, *, trade_date=None):
        return await dispatch(job)

    async def _fake_run(kind, fn, **kwargs):
        await fn(_FakeJob())
        return SimpleNamespace(id="j1", status="done")

    monkeypatch.setattr(data_mod, "_attach_log_and_run", _fake_attach)
    monkeypatch.setattr(data_mod.job_store, "run", _fake_run)

    out = await data_mod.trigger_sync(
        data_mod.TriggerBody(action="nightly", start="2026-12-15", end="2026-12-17")
    )
    assert out["status"] == "done"
    assert captured["start"] == "2026-12-15"
    assert captured["end"] == "2026-12-17"
    assert captured["kwargs"]["sync_days"] == 15
    # 日志回调可用于逐日进度，必须是可调用的
    assert callable(captured["kwargs"]["log"])


# ---------------------------------------------------------------------------
# 「区间夜间计算任务（无预计算）」：逐交易日跑夜跑 + 跳过因子预计算
# ---------------------------------------------------------------------------

class _FakeOHLCVDB:
    """只需 distinct('trade_date', ...) 返回集合。"""

    def __init__(self, days):
        self._days = days
        self.query = None

    async def distinct(self, field, query):
        assert field == "trade_date"
        self.query = query
        return list(self._days)

    def __getitem__(self, name):
        assert name == data_mod.COL_OHLCV
        return self


@pytest.mark.asyncio
async def test_nightly_range_runs_each_trade_day_with_skip_factors(monkeypatch):
    """区间内每个交易日各跑一遍夜跑，每天 start=end=当日且带 --skip-factors；
    其余参数（sync-days/factor-days/lookback）照常透传。"""
    import zstock.data_management.script.nightly_pipeline as np

    calls = []

    async def _fake_run_nightly(args):
        calls.append((args.start, args.end, args.skip_factors, args.lookback))
        return 0

    monkeypatch.setattr(np, "run_nightly", _fake_run_nightly)

    db = _FakeOHLCVDB(["2026-12-17", "2026-12-15", "2026-12-16"])  # 故意乱序
    out = await data_mod.run_nightly_range_no_precompute(
        "2026-12-15", "2026-12-18", sync_days=15, factor_days=5, lookback=120, db=db
    )

    assert out["ok"] is True and out["skip_precompute"] is True
    assert out["trade_days"] == 3 and out["succeeded"] == 3 and out["failed_days"] == []
    assert calls == [
        ("2026-12-15", "2026-12-15", True, 120),
        ("2026-12-16", "2026-12-16", True, 120),
        ("2026-12-17", "2026-12-17", True, 120),
    ]
    # 区间过滤条件传到行情库
    assert db.query["trade_date"] == {"$gte": "2026-12-15", "$lte": "2026-12-18"}


@pytest.mark.asyncio
async def test_nightly_range_continues_after_failed_day(monkeypatch):
    """某一天失败只记进 failed_days 并继续下一天，最终 ok=False。"""
    import zstock.data_management.script.nightly_pipeline as np

    async def _fake_run_nightly(args):
        if args.end == "2026-12-16":
            args.errors = ["ohlcv: 缺当天数据"]
            return 1
        return 0

    monkeypatch.setattr(np, "run_nightly", _fake_run_nightly)
    db = _FakeOHLCVDB(["2026-12-15", "2026-12-16", "2026-12-17"])
    out = await data_mod.run_nightly_range_no_precompute(
        "2026-12-15", "2026-12-17", db=db
    )

    assert out["ok"] is False
    assert out["succeeded"] == 2
    assert out["failed_days"] == [
        {"trade_date": "2026-12-16", "errors": "ohlcv: 缺当天数据"}
    ]


@pytest.mark.asyncio
async def test_nightly_range_no_trade_days_raises():
    """区间内无交易日行情要明确报错，不能静默跑 0 天冒充成功。"""
    db = _FakeOHLCVDB([])
    with pytest.raises(RuntimeError, match="没有交易日行情"):
        await data_mod.run_nightly_range_no_precompute(
            "2026-12-20", "2026-12-21", db=db
        )


@pytest.mark.asyncio
async def test_trigger_nightly_wires_range_no_precompute(monkeypatch):
    """trigger_sync 的 nightly 分派必须走新的逐日函数，并把用户选的 start/end 透传。"""
    captured = {}

    async def _fake_range(start, end, **kwargs):
        captured.update(start=start, end=end, kwargs=kwargs)
        return {"ok": True, "trade_days": 2}

    monkeypatch.setattr(data_mod, "run_nightly_range_no_precompute", _fake_range)

    async def _fake_attach(job, action, dispatch, *, trade_date=None):
        return await dispatch(job)

    async def _fake_run(kind, fn, **kwargs):
        await fn(_FakeJob())
        return SimpleNamespace(id="j1", status="done")

    monkeypatch.setattr(data_mod, "_attach_log_and_run", _fake_attach)
    monkeypatch.setattr(data_mod.job_store, "run", _fake_run)

    out = await data_mod.trigger_sync(
        data_mod.TriggerBody(action="nightly", start="2026-12-15", end="2026-12-17")
    )
    assert out["status"] == "done"
    assert captured["start"] == "2026-12-15"
    assert captured["end"] == "2026-12-17"
    assert captured["kwargs"]["sync_days"] == 15
    # 日志回调可用于逐日进度，必须是可调用的
    assert callable(captured["kwargs"]["log"])
