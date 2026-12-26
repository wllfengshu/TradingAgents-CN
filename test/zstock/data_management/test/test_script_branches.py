"""同步/夜跑脚本分支：失败路径、纯函数、CLI，不跑全市场。"""

from __future__ import annotations

import asyncio

import pandas as pd
import pytest

from test.zstock.data_management.test.conftest import FakeMongoDB
from zstock.data_management.query_service import PERIOD_L2_DAILY


@pytest.fixture(autouse=True)
def _no_real_stockdb_service(monkeypatch):
    """本模块直接调 np.run_nightly：隔离本机 stockdb.exe 与真实 pipeline.lock。

    用模块级局部夹具而非 conftest，避免污染 test/zstock/common/test/test_stockdb_utils.py
    里对真实 ensure_stockdb_service 的测试。
    """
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


@pytest.mark.asyncio
async def test_nightly_pipeline_step_failures(monkeypatch, tmp_path):
    from zstock.data_management.script import nightly_pipeline as np

    async def boom_ohlcv(start, end):
        raise RuntimeError("ohlcv down")

    async def boom_flow(start, end):
        raise RuntimeError("flow down")

    async def boom_pre(start, end, lookback):
        raise RuntimeError("factors down")

    async def fake_lhb(start, end):
        # 不真的打外部 stockdb 接口；lhb 失败不影响下面的断言（它不计入
        # critical_errors），这里让它直接"成功"更贴近真实夜跑里它和
        # ohlcv/flow/factors 互不干扰的设计。
        return {"written": 0, "total": 0}

    async def fake_completeness(trade_date, **kwargs):
        # 第 6 步会打真实 Mongo，且"今天"是否覆盖完整取决于夜跑是否已经跑过
        # ——不 mock 掉会让这个测试随运行时刻真假不定（夜跑定点前运行必然
        # 因为当天数据量不足而判定不完整，和这里要测的"前面几步失败/跳过"
        # 完全无关）。
        return {"ok": True, "window": {"start": trade_date, "end": trade_date}}

    monkeypatch.setattr(np, "_run_ohlcv_sync", boom_ohlcv)
    monkeypatch.setattr(np, "_run_capital_flow_sync", boom_flow)
    monkeypatch.setattr(np, "_run_lhb_sync", fake_lhb)
    monkeypatch.setattr(np, "_run_precompute", boom_pre)
    # 第 5 步用桩，避免真实库里指数落后全市场时把本用例变成"预期失败"。
    async def _fake_shadow(end=None):
        return {"trade_date": "2024-01-03", "holdings": []}

    monkeypatch.setattr(np, "_run_shadow", _fake_shadow)
    monkeypatch.setattr(
        "zstock.data_management.script.audit_db_completeness.quick_completeness_check",
        fake_completeness,
    )

    args = np._parse_args(["--skip-data-update", "--log-dir", str(tmp_path), "--start", "2024-01-02", "--end", "2024-01-03"])
    assert await np.run_nightly(args) == 1
    # 2026-12-11 新增：调用方（nightly_scheduler/web 手动触发）之前只拿到
    # 0/1，失败原因必须靠人去翻日志文件。现在 run_nightly 把 errors 列表
    # 挂在 args 上，调用方自己拼成人能看懂的一行话（不是"退出码 1"）。
    assert any("ohlcv" in e and "ohlcv down" in e for e in args.errors)
    assert any("capital_flow" in e and "flow down" in e for e in args.errors)

    args2 = np._parse_args(
        ["--skip-data-update", "--skip-ohlcv", "--skip-flow", "--skip-factors", "--log-dir", str(tmp_path)]
    )
    assert await np.run_nightly(args2) == 0
    assert args2.errors == []

    log_path = np._setup_logging(tmp_path / "logs")
    assert log_path.is_file()


@pytest.mark.asyncio
async def test_nightly_pipeline_skips_completeness_when_aborted(monkeypatch, tmp_path):
    """2026-12-11 新增：前 5 步各自内部都有批次级终止检查，终止后会在各自
    下一批次边界 fail-fast；但最后一步（完整性抽查）是单次查询，不是循环，
    之前完全没有检查点——这里验证终止标记存在时，这一步会被跳过，不会真的
    去跑一次完整性审计查询。
    """
    from zstock.data_management.script import nightly_pipeline as np
    import types

    async def _ok_sync(start, end):
        return {"ok": True}

    async def _ok_capital(start, end):
        return 0

    completeness_called = {"n": 0}

    async def _completeness_should_not_run(trade_date, **kwargs):
        completeness_called["n"] += 1
        return {"ok": True, "window": {}}

    monkeypatch.setattr(np, "_run_ohlcv_sync", _ok_sync)
    monkeypatch.setattr(np, "_run_capital_flow_sync", _ok_capital)
    monkeypatch.setattr(np, "_run_lhb_sync", lambda start, end: {"written": 0, "total": 0})
    monkeypatch.setattr(np, "_run_precompute", lambda start, end, lookback: {})
    monkeypatch.setattr(np, "_run_shadow", lambda end=None: {"trade_date": "2024-01-02"})
    monkeypatch.setattr(
        "zstock.data_management.script.audit_db_completeness.quick_completeness_check",
        _completeness_should_not_run,
    )

    fake_module = types.ModuleType("zstock.common.job_context")
    fake_module.check_job_aborted = lambda: (_ for _ in ()).throw(RuntimeError("已手动终止"))
    monkeypatch.setitem(__import__("sys").modules, "zstock.common.job_context", fake_module)

    args = np._parse_args(["--skip-data-update", "--log-dir", str(tmp_path), "--start", "2024-01-02", "--end", "2024-01-03"])
    code = await np.run_nightly(args)
    assert code == 1
    assert completeness_called["n"] == 0
    assert any("completeness" in e and "已手动终止" in e for e in args.errors)


def test_capital_flow_frames_and_parse():
    from zstock.data_management.script import sync_capital_flow as scf

    frames = {
        "000060": pd.DataFrame(
            [
                {"trade_date": "2024-01-02", "main_net": 1.0, "xl_net": 0.5},
                {"trade_date": "2024-01-03", "main_net": 2.0, "xl_net": 1.0},
            ]
        ),
        "603201": pd.DataFrame(),
    }
    amount_map = {("000060", "2024-01-02"): 1_000_000.0}
    df = scf._frames_to_df(frames, amount_map)
    assert not df.empty
    row = df[df["trade_date"] == "2024-01-02"].iloc[0]
    assert float(row["turnover"]) == 1_000_000.0
    assert row["period"] == PERIOD_L2_DAILY
    # 2026-12-11 新增：main_net_pct/main_net_ratio/xl_net_pct/xl_net_ratio
    # 之前从来没在这里（turnover 真正并进来之后）补算过，一直停在
    # stockdb_utils.py::_local_flow_row 里查一个不存在的 stockdb 字段算出
    # 来的假 0——main_net=1.0 万元 = 10000 元，/turnover 1,000,000 元 = 1%。
    assert float(row["main_net_ratio"]) == pytest.approx(0.01)
    assert float(row["main_net_pct"]) == pytest.approx(1.0)
    assert float(row["xl_net_ratio"]) == pytest.approx(0.005)
    assert float(row["xl_net_pct"]) == pytest.approx(0.5)
    # 2024-01-03 这天 amount_map 里没有对应条目、frame 本身也没有 turnover
    # 列，turnover 落到 0——占比算不出来，必须是 NaN，不能悄悄给 0.0
    # （0.0 看起来像"真的没有资金流入"）。
    row2 = df[df["trade_date"] == "2024-01-03"].iloc[0]
    assert float(row2["turnover"]) == 0.0
    assert pd.isna(row2["main_net_ratio"])
    assert pd.isna(row2["main_net_pct"])
    assert scf._frames_to_df({}).empty

    args = scf._parse_args(["--start", "2024-01-01", "--end", "2024-01-02", "--code-batch", "10"])
    assert args.start == "2024-01-01"
    assert args.code_batch == 10


@pytest.mark.asyncio
async def test_persist_capital_flow_empty_and_error(monkeypatch):
    from zstock.data_management.script import sync_capital_flow as scf

    assert await scf._persist_capital_flow_bulk(pd.DataFrame()) == 0

    class BoomDB:
        def __getitem__(self, name):
            raise RuntimeError("mongo boom")

    class BoomMgr:
        async def init_mongodb(self):
            return None

    monkeypatch.setattr(
        "zstock.common.utils.db_utils.db_manager",
        BoomMgr(),
    )
    monkeypatch.setattr(
        "zstock.common.utils.db_utils.get_database",
        lambda: BoomDB(),
    )
    df = pd.DataFrame(
        [{"code": "000060", "trade_date": "2024-01-02", "main_net": 1.0, "period": PERIOD_L2_DAILY}]
    )
    with pytest.raises(RuntimeError, match="mongo boom"):
        await scf._persist_capital_flow_bulk(df)


@pytest.mark.asyncio
async def test_capital_flow_main(monkeypatch):
    from zstock.data_management.script import sync_capital_flow as scf

    async def fake_sync(start, end, **kwargs):
        return 3

    async def fake_close():
        return None

    monkeypatch.setattr(scf, "sync_capital_flow_range", fake_sync)
    monkeypatch.setattr(
        "zstock.common.utils.db_utils.db_manager.close_connections",
        fake_close,
    )
    assert await scf.main(["--start", "2024-01-01", "--end", "2024-01-02"]) == 0


def test_enrich_turnover_with_float_volume(stock_ohlcv_docs):
    from zstock.data_management.script.sync_ohlcv import _enrich_turnover_rate, _iter_windows, FREQ_SPEC

    rows = [dict(d) for d in stock_ohlcv_docs if d["code"] == "603201"][:5]
    assert rows
    for r in rows:
        r["floatVolume"] = 1e8
        r["volume"] = 1000.0
    df = pd.DataFrame(rows)
    out = _enrich_turnover_rate(df, ["603201"])
    assert float(out["turnover_rate"].iloc[0]) > 0

    wins = _iter_windows("2024-01-02", "2024-01-10", FREQ_SPEC["5m"])
    assert len(wins) >= 1
    wins_y = _iter_windows("2024-01-02", "2025-03-01", FREQ_SPEC["1d"])
    assert len(wins_y) >= 1


@pytest.mark.asyncio
async def test_persist_ohlcv_and_empty(monkeypatch, stock_ohlcv_docs):
    from zstock.data_management.script import sync_ohlcv as so

    fake = FakeMongoDB()

    class Mgr:
        mongo_db = fake
        # 2026-12-11 修复：get_database() 现在先检查
        # db_manager.mongo_client is None 来判断"真的已经连上"（防止用一个
        # mongo_db 已设但 client 其实没连的半初始化 db_manager），这个假
        # Mgr 之前完全没有 mongo_client 这个属性，访问直接 AttributeError，
        # 不是预期的 RuntimeError("未初始化")。随便给个非 None 的占位值
        # 模拟"已连接"状态——这里要测的是 _persist_ohlcv 本身的写入逻辑，
        # 不是连接检查这一步。
        mongo_client = object()

        async def init_mongodb(self):
            self.mongo_db = fake

    monkeypatch.setattr("zstock.common.utils.db_utils.db_manager", Mgr())
    await so._persist_ohlcv(pd.DataFrame(), "D")
    sample = pd.DataFrame([d for d in stock_ohlcv_docs if d["code"] == "603201"][:2])
    await so._persist_ohlcv(sample, "D")
    assert await fake["zstock_ohlcv"].count_documents({"code": "603201"}) >= 1



@pytest.mark.asyncio
async def test_nightly_data_update_step(monkeypatch, tmp_path):
    """夜跑准备步骤：先跑数据更新.exe；成功/skip/失败三条路径。

    2026-12-15 事故：夜跑从不更新 stockdb 本地库，某天库停在 T-1 导致当天
    只有 4 条指数、完整性抽查失败。这里验证新步骤真被接进流水线：失败计入
    errors + critical_errors（影子账被跳过），--skip-data-update 时不调用更新程序。
    """
    from zstock.data_management.script import nightly_pipeline as np

    async def _ok(*a, **k):
        return {"ok": True}

    state = {"update": 0, "shadow": 0}

    async def _zero(*a, **k):
        return 0

    async def _empty_dict(*a, **k):
        return {"written": 0}

    async def _empty(*a, **k):
        return {}

    def _install_mocks(*, update_impl=None):
        monkeypatch.setattr(np, "_run_ohlcv_sync", _ok)
        monkeypatch.setattr(np, "_run_capital_flow_sync", _zero)
        monkeypatch.setattr(np, "_run_lhb_sync", _empty_dict)
        monkeypatch.setattr(np, "_run_precompute", _empty)

        async def _fake_shadow(end=None):
            state["shadow"] += 1
            return {"trade_date": "2024-01-02"}

        monkeypatch.setattr(np, "_run_shadow", _fake_shadow)
        monkeypatch.setattr(
            "zstock.data_management.script.audit_db_completeness.quick_completeness_check",
            _ok,
        )

        impl = update_impl or (lambda: {"ok": True, "returncode": 0})

        def _fake_update(**kwargs):
            state["update"] += 1
            return impl()

        monkeypatch.setattr("zstock.common.utils.stockdb_utils.update_data", _fake_update)

    # 1) 成功：整体 ok，更新程序被调用一次，影子账照常写
    _install_mocks()
    args = np._parse_args(["--log-dir", str(tmp_path)])
    assert await np.run_nightly(args) == 0
    assert args.errors == []
    assert state == {"update": 1, "shadow": 1}

    # 2) 跳过：不调用更新程序
    state["update"] = 0
    _install_mocks()
    args2 = np._parse_args(["--skip-data-update", "--log-dir", str(tmp_path)])
    assert await np.run_nightly(args2) == 0
    assert state["update"] == 0

    # 3) 失败（抛异常）：计入 errors，影子账因 critical_error 被跳过
    def _boom():
        raise RuntimeError("数据更新.exe 退出码 1: disk full")

    state["shadow"] = 0
    _install_mocks(update_impl=_boom)
    args3 = np._parse_args(["--log-dir", str(tmp_path)])
    assert await np.run_nightly(args3) == 1
    assert any("data_update" in e and "disk full" in e for e in args3.errors)
    assert state["shadow"] == 0


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_nightly_shadow_fails_when_index_lags_stock_day(monkeypatch, caplog):
    """指数落后全市场交易日时必须记失败，不能让整条夜跑仍报 ok。"""
    from zstock.data_management.script import nightly_pipeline as np

    class _FakeCollection:
        def __init__(self):
            self.responses = [
                {"trade_date": "2026-12-15", "source": "akshare"},
                {"trade_date": "2026-12-16"},
            ]

        async def find_one(self, *args, **kwargs):
            return self.responses.pop(0)

    class _FakeDB(dict):
        def __init__(self):
            super().__init__()
            self.collections = {}

        def __getitem__(self, key):
            if key not in self.collections:
                self.collections[key] = _FakeCollection()
            return self.collections[key]

    class _FakeQueryService:
        db = _FakeDB()

    async def _fake_init_db():
        return None

    written = []

    async def _fake_write(day, snapshot_trade_date=None):
        written.append(day)
        return {"trade_date": day, "holdings": []}

    monkeypatch.setattr(
        "zstock.common.utils.db_utils.init_zstock_database", _fake_init_db
    )
    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _FakeQueryService(),
    )
    monkeypatch.setattr(
        "zstock.strategy_management.live_target.write_shadow_snapshot", _fake_write
    )

    with caplog.at_level("WARNING", logger="zstock.data_management.script.nightly_pipeline"):
        with pytest.raises(RuntimeError, match="未生成当日快照"):
            await np._run_shadow("2026-12-16")

    # 旧日期仍然按用户要求重算覆盖，但该步骤必须抛错让流水线判失败。
    assert written == ["2026-12-15"]
    assert "落后于全市场最新交易日 2026-12-16" in caplog.text
    assert "本次按 2026-12-15 重算覆盖旧快照" in caplog.text


@pytest.mark.asyncio
async def test_nightly_shadow_backfill_uses_end_to_cap_index_day(monkeypatch):
    """补跑历史结束日：沪深300行情日必须按 end 截断，不能取库里最新。

    2026-12-19 事故：结束日 12-11，但沪深300查询没加 $lte，取到库里最新
    12-18，影子账标签日被推成 12-21，与结束日完全脱节。
    """
    from zstock.data_management.script import nightly_pipeline as np

    seen_queries = []

    class _FakeCollection:
        async def find_one(self, query, *args, **kwargs):
            seen_queries.append(query)
            if query.get("code") == "399300":
                # 模拟库里已有到 12-18 的行情；按 end 截断应取到 12-11。
                cap = (query.get("trade_date") or {}).get("$lte")
                return {"trade_date": cap or "2026-12-18", "source": None}
            # 全市场最新交易日查询
            cap = (query.get("trade_date") or {}).get("$lte")
            return {"trade_date": cap or "2026-12-18"}

    class _FakeDB(dict):
        def __init__(self):
            super().__init__()
            self.collections = {}

        def __getitem__(self, key):
            if key not in self.collections:
                self.collections[key] = _FakeCollection()
            return self.collections[key]

    class _FakeQueryService:
        db = _FakeDB()

    captured = {}

    async def _fake_write(day, snapshot_trade_date=None):
        captured["day"] = day
        captured["label"] = snapshot_trade_date
        return {"trade_date": snapshot_trade_date or day, "holdings": []}

    monkeypatch.setattr(
        "zstock.common.utils.db_utils.init_zstock_database", lambda: _async_none()
    )
    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _FakeQueryService(),
    )
    monkeypatch.setattr(
        "zstock.strategy_management.live_target.write_shadow_snapshot", _fake_write
    )

    await np._run_shadow("2026-12-11")

    # 第一个查询（沪深300）必须带 $lte=结束日
    assert seen_queries[0]["trade_date"] == {"$lte": "2026-12-11"}
    # 行情日取结束日 12-11，不是库里最新的 12-18
    assert captured["day"] == "2026-12-11"
    # 标签日 = 12-11 的下一工作日（12-11 是周五 → 12-14 周一）
    assert captured["label"] == "2026-12-14"


async def _async_none():
    return None

@pytest.mark.asyncio
async def test_nightly_overall_fails_when_shadow_is_stale(monkeypatch, tmp_path):
    """影子账落后必须让 run_nightly 返回 1，不能再给页面/调度器报 ok。"""
    from zstock.data_management.script import nightly_pipeline as np

    async def _stale_shadow(end=None):
        raise RuntimeError("影子账交易日 2026-12-15 落后于全市场最新交易日 2026-12-16")

    async def _ok_check(*a, **k):
        return {"ok": True}

    monkeypatch.setattr(np, "_run_shadow", _stale_shadow)
    monkeypatch.setattr(
        "zstock.data_management.script.audit_db_completeness.quick_completeness_check",
        _ok_check,
    )
    args = np._parse_args([
        "--skip-data-update", "--skip-sync", "--skip-factors",
        "--log-dir", str(tmp_path),
    ])
    assert await np.run_nightly(args) == 1
    assert any("shadow" in e and "落后" in e for e in args.errors)


@pytest.mark.asyncio
async def test_run_stockdb_update_idle_close_nonzero_code_ok(monkeypatch):
    """manifest 无变化时强关 GUI，taskkill 退出码常为 1；本地库已有目标日日线仍算成功。"""
    from zstock.data_management.script import nightly_pipeline as np

    monkeypatch.setattr(np, "_stockdb_has_daily_bar", lambda day: asyncio.sleep(0, result=True))
    monkeypatch.setattr(
        "zstock.common.utils.stockdb_utils.update_data",
        lambda **k: {"running": False, "returncode": 1, "closed_after_idle": True},
    )
    out = await np._run_stockdb_update()
    assert out["ok"] is True
    assert out["closed_after_idle"] is True
    assert out["returncode"] == 1


@pytest.mark.asyncio
async def test_run_stockdb_update_idle_close_stale_local_db_fails(monkeypatch):
    """2026-12-25 事故回归：idle 强杀且本地库无目标交易日日线，不能静默报 ok。"""
    from zstock.common.utils import common_utils as cu
    from zstock.data_management.script import nightly_pipeline as np

    monkeypatch.setattr(cu, "trading_day_status_cached", lambda day: True)
    monkeypatch.setattr(cu, "trading_day_status", lambda day: True)
    monkeypatch.setattr(np, "_stockdb_has_daily_bar", lambda day: asyncio.sleep(0, result=False))
    monkeypatch.setattr(
        "zstock.common.utils.stockdb_utils.update_data",
        lambda **k: {"running": False, "returncode": 1, "closed_after_idle": True},
    )
    with pytest.raises(RuntimeError, match="本地 stockdb 尚无 2026-12-25 日线"):
        await np._run_stockdb_update("2026-12-25")


@pytest.mark.asyncio
async def test_run_stockdb_update_idle_close_skips_non_trading_day(monkeypatch):
    """休市日 idle 强杀不应校验本地库日线，避免节假日误报。"""
    from zstock.common.utils import common_utils as cu
    from zstock.data_management.script import nightly_pipeline as np

    monkeypatch.setattr(cu, "trading_day_status_cached", lambda day: False)
    monkeypatch.setattr(cu, "trading_day_status", lambda day: False)
    monkeypatch.setattr(np, "_stockdb_has_daily_bar", lambda day: asyncio.sleep(0, result=False))
    monkeypatch.setattr(
        "zstock.common.utils.stockdb_utils.update_data",
        lambda **k: {"running": False, "returncode": 1, "closed_after_idle": True},
    )
    out = await np._run_stockdb_update("2026-12-26")
    assert out["ok"] is True


@pytest.mark.asyncio
async def test_run_stockdb_update_idle_close_backfill_and_repeat_idempotent(monkeypatch):
    """补跑历史日/同日重复执行：本地库已有目标日日线即放行，不依赖交易日历接口。"""
    from zstock.common.utils import common_utils as cu
    from zstock.data_management.script import nightly_pipeline as np

    def _calendar_unavailable(day):
        raise AssertionError("本地库已有目标日日线时不应调用交易日历")

    monkeypatch.setattr(cu, "trading_day_status_cached", _calendar_unavailable)
    monkeypatch.setattr(cu, "trading_day_status", _calendar_unavailable)
    monkeypatch.setattr(np, "_stockdb_has_daily_bar", lambda day: asyncio.sleep(0, result=True))
    monkeypatch.setattr(
        "zstock.common.utils.stockdb_utils.update_data",
        lambda **k: {"running": False, "returncode": 1, "closed_after_idle": True},
    )
    for day in ("2026-12-23", "2026-12-25"):
        out = await np._run_stockdb_update(day)
        assert out["ok"] is True


@pytest.mark.asyncio
async def test_run_stockdb_update_real_failure_exit_code(monkeypatch):
    """退出码非0 + 非 idle 结束 + manifest 未更新 + 本地库也没有目标日数据 = 真失败。"""
    from zstock.data_management.script import nightly_pipeline as np

    async def _not_fresh(day):
        return False

    monkeypatch.setattr(np, "_stockdb_has_daily_bar", _not_fresh)
    monkeypatch.setattr(
        "zstock.common.utils.stockdb_utils.update_data",
        lambda **k: {
            "running": False,
            "returncode": 1,
            "closed_after_idle": False,
            "manifest_updated": False,
        },
    )
    with pytest.raises(RuntimeError, match="退出码 1"):
        await np._run_stockdb_update()


@pytest.mark.asyncio
async def test_run_stockdb_update_noop_success_when_local_db_already_fresh(monkeypatch):
    """退出码 1 + manifest 未变，但本地 stockdb 已有目标日数据 = 无需更新（不误报）。"""
    from zstock.data_management.script import nightly_pipeline as np

    async def _fresh(day):
        return True

    monkeypatch.setattr(np, "_stockdb_has_daily_bar", _fresh)
    monkeypatch.setattr(
        "zstock.common.utils.stockdb_utils.update_data",
        lambda **k: {
            "running": False,
            "returncode": 1,
            "closed_after_idle": False,
            "manifest_updated": False,
        },
    )
    out = await np._run_stockdb_update("2026-12-21")
    assert out["ok"] is True
    assert out["noop_verified"] is True
    assert out["returncode"] == 1


@pytest.mark.asyncio
async def test_run_stockdb_update_manifest_updated_nonzero_code_ok(monkeypatch):
    """2026-12-19 误报回归：GUI 自行退出返回 1，但 manifest 已更新 = 同步成功。

    周末/库已最新时 数据更新.exe 正常跑完就退出，退出码常为 1；只要本次运行
    确实更新了 manifest（写本地库的证据），就不应判失败、不应跳过影子账。
    """
    from zstock.data_management.script import nightly_pipeline as np

    monkeypatch.setattr(
        "zstock.common.utils.stockdb_utils.update_data",
        lambda **k: {
            "running": False,
            "returncode": 1,
            "closed_after_idle": False,
            "manifest_updated": True,
        },
    )
    out = await np._run_stockdb_update()
    assert out["ok"] is True
    assert out["returncode"] == 1
    assert out["closed_after_idle"] is False
    assert out["manifest_updated"] is True
