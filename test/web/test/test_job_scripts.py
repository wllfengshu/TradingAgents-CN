"""web/backend/job_scripts：7 个独立 job 脚本的接线与执行逻辑。

验证每个 job = 一个可独立运行的脚本（有 main + scheduler 单例），
执行逻辑用桩 executor 覆盖主要分支，不连真实 QMT / Mongo，也不调用 run_now
（避免把测试产物写进生产 state 文件）。
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import threading
from datetime import datetime

import pytest

SCRIPTS = [
    "premarket_0800", "morning_0927", "intraday_0930", "noon_1400",
    "tail_1456", "postmarket_1800", "nightly_2000",
]


@pytest.fixture(autouse=True)
def _no_real_stockdb_service(monkeypatch):
    """盘后/夜跑不再真的拉起本机 stockdb.exe，也不与真实服务抢 pipeline.lock。"""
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


class FakeBrokerOrders:
    """券商侧 query_stock_orders 桩（9:30 委托核对用）。"""

    def __init__(self, rows=None):
        self.rows = rows or []
        self.calls = 0

    def query_orders(self):
        self.calls += 1
        return self.rows


class FakeExecutor:
    """QMT 桥执行器桩：不连真实 QMT，可注入异常并记录调用顺序。

    新增的 *_error / seq 参数只服务于盘中任务 UT 重设计；不传时行为与
    原来完全一致，兼容文件里既有的所有用例。
    """

    def __init__(self, *, orders=None, positions=None, prices=None, cash=100000.0,
                 cancel_ok=True, cancel_confirm=True, submit_id=123, broker_rows=None,
                 submit_reused=False, poll_error=None, orders_error=None,
                 submit_error=None, seq=None):
        self._orders = orders or []
        self._positions = positions or []
        self._prices = prices or {}
        self._cash = cash
        self._cancel_ok = cancel_ok
        # True（默认）：模拟桥/柜台撤单回报已落地→订单状态改 cancelled；
        # False：只停在 pending_cancel，用来测「撤单未确认不能重挂/买入」。
        self._cancel_confirm = cancel_confirm
        self._submit_id = submit_id
        self._submit_reused = submit_reused
        self._poll_error = poll_error
        self._orders_error = orders_error
        self._submit_error = submit_error
        self._qmt_util = FakeBrokerOrders(broker_rows)
        self.cancelled: list = []
        self.submitted: list = []
        self.polled = 0
        self.seq = seq if seq is not None else []
        self.account = {"cash": cash, "total_value": cash * 2, "frozen_cash": 0.0}

    async def poll_broker_reports(self):
        self.seq.append("poll")
        self.polled += 1
        if self._poll_error:
            raise self._poll_error
        return {"status_updates": 0, "trade_updates": 0, "unresolved": 0}

    async def query_all_orders(self):
        self.seq.append("query_all_orders")
        if self._orders_error:
            raise self._orders_error
        return self._orders

    async def cancel_order(self, order_id):
        self.seq.append("cancel_order")
        self.cancelled.append(order_id)
        for d in self._orders:
            if isinstance(d, dict) and str(d.get("order_id") or "") == str(order_id):
                if self._cancel_ok:
                    d["status"] = "cancelled" if self._cancel_confirm else "pending_cancel"
                else:
                    d["status"] = "cancel_failed"
        return self._cancel_ok

    async def submit_order(self, order):
        # 与真实 broker 一致：每次调用开头重设复用标记；命中幂等守卫时
        # 返回负的桥队列序号，用真值判断会误当成一次新提交。
        from zstock.order_management.broker import _submit_reused

        self.seq.append("submit_order")
        _submit_reused.set(False)
        self.submitted.append(order)
        if self._submit_error:
            raise self._submit_error
        if self._submit_reused:
            _submit_reused.set(True)
            return -1
        return self._submit_id

    def get_positions(self):
        self.seq.append("get_positions")
        return self._positions

    def get_price_map(self, codes):
        self.seq.append("get_price_map")
        return {c: self._prices.get(c, 0.0) for c in codes if self._prices.get(c, 0.0) > 0}

    def get_account_info(self):
        return self.account


def _load(name):
    return importlib.import_module(f"web.backend.job_scripts.{name}")


@pytest.fixture(autouse=True)
def _protection_on(monkeypatch):
    """生产已关闭浮盈保护；这里打开，继续验证它的卖出链路。"""
    from web.backend.job_scripts import intraday_book

    monkeypatch.setattr(intraday_book, "protection_enabled", lambda: True)


@pytest.fixture(autouse=True)
def _isolate_task_report_dir(tmp_path, monkeypatch):
    """任务报告写进 tmp，并隔离盘后对账落库，避免 UT 污染生产库。

    scheduler 单例的 state_path 在模块导入时就已按 OUTPUT_ROOT 算好，这里
    只影响运行期写报告/读报告的路径，不改 state 文件位置。
    postmarket 用例会真实走到 save_daily_reconciliation / reconcile_today_orders，
    若不顶掉，跑一次 UT 就会往 daily_reconciliation 与 zstock_orders 写一条
    「今日委托读取失败: test」的降级数据（页面因此冒出非交易日的对账记录）。
    """
    base = _load("_base")
    monkeypatch.setattr(base, "OUTPUT_ROOT", tmp_path / "output")
    # 日报 json 也必须隔离：个别盘后复盘用例忘了单独 patch _SUMMARY_DIR，
    # 之前曾把真实的 logs/daily_summary/2026-12-18.json 覆盖成 UT 数据。
    monkeypatch.setattr(
        "web.backend.daily_trading_summary._SUMMARY_DIR", tmp_path / "daily_summary"
    )
    import importlib
    import unittest.mock as mock

    daily = importlib.import_module("web.backend.daily_reconciliation")
    order_recon = importlib.import_module("web.backend.order_reconciliation")
    monkeypatch.setattr(daily, "save_daily_reconciliation",
                        mock.Mock(return_value={"available": True, "trade_date": "ut"}))
    # 订单扫描完整性自检走独立 DB 会话（FakeDB 注入不到），UT 里顶掉避免扫生产库
    monkeypatch.setattr(
        daily, "check_order_ledger_integrity",
        mock.Mock(return_value={"ok": True, "total": 0, "scanned": 0, "error": None}),
    )
    monkeypatch.setattr(order_recon, "reconcile_today_orders",
                        mock.Mock(return_value={"available": True, "total": 0, "by_status": {}}))
    # 18:00 影子账调仓结果回写走独立 DB 会话（FakeDB 注入不到），必须顶掉，
    # 否则跑一次 UT 会往生产 zstock_shadow_receipts 写一条空 postmarket_by_code。
    shadow_rebal = importlib.import_module("web.backend.shadow_rebalance")
    monkeypatch.setattr(shadow_rebal, "reconcile_shadow_rebalance",
                        mock.Mock(return_value={"available": True, "by_code": {}, "by_result": {}}))
    # 影子账快照/回执落 PostgreSQL：替换 stores.shadow_store 为内存仓储，
    # 既不往测试库表写脏数据，也让各用例互不污染。
    from test.shadow_store_fake import install_fake_shadow_store

    install_fake_shadow_store(monkeypatch)


# ---------- 影子账读取：成功时必须在日志里留痕 ----------
def test_latest_shadow_snapshot_logs_details(monkeypatch, caplog):
    """早盘/盘中任务读影子账后，执行日志要能看到来源、交易日与目标明细。"""
    from test.shadow_store_fake import install_fake_shadow_store
    from zstock.data_management import shadow_store

    base = _load("_base")
    db = install_fake_shadow_store(monkeypatch)
    shadow_store.save_snapshot(
        {
            "trade_date": "2026-12-15",
            "market_grade": "red",
            "book_state": "defense",
            "regime": "reversal",
            "holdings": [{"code": "511090", "weight": 0.5}, {"code": "511260", "weight": 0.5}],
        },
        db=db,
    )

    with caplog.at_level("INFO", logger="web.backend.job_scripts._base"):
        payload = base._latest_shadow_snapshot()

    assert payload["trade_date"] == "2026-12-15"
    assert "trade_date=2026-12-15" in caplog.text
    assert "灯色=red" in caplog.text
    assert "511090:0.5" in caplog.text
    # 概要之外还要有完整快照 JSON，盘中/盘后才能核对影子账户全部字段
    assert "影子账户快照 trade_date=2026-12-15 完整内容" in caplog.text
    assert '"book_state": "defense"' in caplog.text
    assert '"weight": 0.5' in caplog.text


# ---------- 脚本形态：每个 job 一个可独立运行脚本 ----------
@pytest.mark.parametrize("name", SCRIPTS)
def test_script_has_main_and_singleton(name):
    mod = _load(name)
    assert callable(mod.main), f"{name} 缺 main()"
    sched = mod.scheduler
    assert sched is not None
    for attr in ("status", "set_enabled", "set_time", "run_now", "start", "stop"):
        assert hasattr(sched, attr), f"{name} scheduler 缺 {attr}"
    st = sched.status()
    assert st["exists"] is True and st["backend"] == "python"


@pytest.mark.parametrize("name", SCRIPTS)
def test_script_has_main_guard(name):
    """每个脚本都有 if __name__ == '__main__' 入口（源码级检查）。"""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[3] / "web" / "backend"
           / "job_scripts" / f"{name}.py").read_text(encoding="utf-8")
    assert 'if __name__ == "__main__":' in src


def test_can_run_as_module_help():
    """--help 走 main 的参数解析，能独立启动而不触发真实任务。"""
    import io
    from contextlib import redirect_stdout

    from web.backend.job_scripts.noon_1400 import main

    buf = io.StringIO()
    with redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out = buf.getvalue()
    assert "--run-once" in out and "--time" in out


# ---------- 聚合入口 ----------
def test_aggregator_exports_schedulers():
    from web.backend import job_scripts as js
    # 早盘集合竞价、午盘撤挂、盘尾避险均并入盘中任务，只保留调试 CLI，不再是常驻调度。
    assert len(js.ALL_SCHEDULERS) == 4
    assert set(js.SCHEDULERS) == {"intraday", "postmarket"}
    assert js.get_scheduler("intraday") is js.intraday_scheduler
    # 已被合并的任务不再有独立路由/调度，get_scheduler 应拒绝。
    for merged in ("morning", "tail", "noon"):
        try:
            js.get_scheduler(merged)
        except KeyError:
            pass
        else:
            raise AssertionError(f"{merged} 不应再有独立调度")


def test_intraday_logic_lives_in_web_only():
    """日内逻辑全在 web：内核 + 3 个回测脚本都在 web.job_scripts，zstock 不再导出。"""
    import importlib.util

    from web.backend.job_scripts.intraday_book import IntradayBook

    assert IntradayBook.__module__ == "web.backend.job_scripts.intraday_book"
    # 三个日内回测脚本都在 web 层，且可导入。
    import web.backend.job_scripts.intraday_sim  # noqa: F401
    import web.backend.job_scripts.intraday_backtest  # noqa: F401
    import web.backend.job_scripts.intraday_grid  # noqa: F401
    # zstock 侧所有日内模块都已删除，order_management 不再 re-export IntradayBook。
    # find_spec 在父包已删除时会抛 ModuleNotFoundError 而不是返回 None，需一并视作「不存在」。
    def _module_exists(name: str) -> bool:
        try:
            return importlib.util.find_spec(name) is not None
        except ModuleNotFoundError:
            return False

    for mod in (
        "zstock.common.intraday_book",
        "zstock.order_management.intraday",
        "zstock.order_management.script.intraday_sim",
        "zstock.strategy_management.script.intraday_backtest",
        "zstock.strategy_management.script.intraday_grid",
    ):
        assert not _module_exists(mod), mod
    import zstock.order_management as om

    assert not hasattr(om, "IntradayBook")


def test_importing_book_has_no_scheduler_side_effect():
    """独立进程里只 import IntradayBook，不应连带加载任何调度器脚本。"""
    import subprocess
    import sys
    code = (
        "import sys; from web.backend.job_scripts.intraday_book import IntradayBook; "
        "assert 'web.backend.job_scripts.intraday_0930' not in sys.modules"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr


# ---------- 执行逻辑 ----------
@pytest.mark.asyncio
async def test_noon_cancels_and_resubmits(monkeypatch):
    noon = _load("noon_1400")
    today = datetime.now().strftime("%Y-%m-%d")
    orders = [
        {"order_id": "A1", "code": "600000", "direction": "buy", "side": "buy",
         "volume": 1000, "filled_volume": 400, "status": "partial",
         "submitted_at": f"{today}T01:00:00+00:00"},
        {"order_id": "A3", "code": "600111", "direction": "buy", "volume": 100,
         "filled_volume": 100, "status": "filled", "submitted_at": f"{today}T01:00:00+00:00"},
    ]
    ex = FakeExecutor(orders=orders, prices={"600000": 10.0})
    monkeypatch.setattr(noon, "_new_executor", lambda: ex)
    monkeypatch.setattr(noon, "_load_env", lambda: None)

    result = await noon._run_async()
    assert result["status"] == "ok"
    assert set(ex.cancelled) == {"A1"}
    assert result["resubmitted"] == 1
    assert ex.submitted[0].volume == 600  # 部分成交单只重挂剩余量


@pytest.mark.asyncio
async def test_tail_buys_bond_with_all_cash(monkeypatch):
    tail = _load("tail_1456")
    ex = FakeExecutor(orders=[], prices={"511090": 110.0}, cash=1100000.0)
    monkeypatch.setattr(tail, "_new_executor", lambda: ex)
    monkeypatch.setattr(tail, "_load_env", lambda: None)

    result = await tail._run_async()
    assert result["status"] == "ok"
    assert result["bond_code"] == "511090"
    assert result["bond_volume"] == 10000
    assert len(ex.submitted) == 1 and ex.submitted[0].direction == "buy"


@pytest.mark.asyncio
async def test_tail_hedge_direct_branch_coverage(monkeypatch):
    """直接测 run_tail_hedge_async：poll 异常/撤单失败/空单号/提交失败/外层异常。"""
    from web.backend.job_scripts import tail_hedge as th

    today = datetime.now().strftime("%Y-%m-%d")

    def _row(oid, code="600000"):
        return {"order_id": oid, "code": code, "direction": "buy", "side": "buy",
                "volume": 100, "filled_volume": 0, "status": "pending",
                "submitted_at": f"{today}T01:00:00+00:00"}

    # poll 异常 + 空 order_id + cancel 失败 → 明确 error、不继续买国债（旧逻辑仍继续）
    ex = FakeExecutor(orders=[_row(""), _row("C1")], prices={"511090": 110.0},
                      cash=0.0, poll_error=RuntimeError("poll down"), cancel_ok=False)
    out = await th.run_tail_hedge_async(ex, write_report=False, poll_reports=True)
    assert out["status"] == "error" and out["cancel_failed"] == 1
    assert "撤单失败" in out["error"] and not ex.submitted

    # 撤单请求发了但券商回报未确认（仍 pending_cancel）→ 也禁止买国债
    ex_nc = FakeExecutor(orders=[_row("C2")], prices={"511090": 110.0},
                         cash=1100000.0, cancel_confirm=False)
    out_nc = await th.run_tail_hedge_async(ex_nc, write_report=False)
    assert out_nc["status"] == "error" and out_nc["cancel_unconfirmed"] == 1
    assert "撤单未确认" in out_nc["error"] and not ex_nc.submitted

    # 账户查询失败（broker.get_account_info 返回 None）→ error，不能当"现金 0"跳过
    ex_na = FakeExecutor(orders=[], prices={"511090": 110.0}, cash=0.0)
    ex_na.account = None
    out_na = await th.run_tail_hedge_async(ex_na, write_report=False)
    assert out_na["status"] == "error" and out_na["error"]
    assert "账户资金查询失败" in out_na["error"] and not ex_na.submitted

    # 提交失败 → detail="提交失败"（254）；用 submit_error 触发外层异常（257-260）
    ex2 = FakeExecutor(orders=[], prices={"511090": 110.0}, cash=1100000.0,
                       submit_error=RuntimeError("submit down"))
    out2 = await th.run_tail_hedge_async(ex2, write_report=False)
    assert out2["status"] == "error" and "submit down" in out2["error"]

    # 复用已有委托 → reused 分支（249-252，已部分覆盖，此处确保 status=ok）
    ex3 = FakeExecutor(orders=[], prices={"511090": 110.0}, cash=1100000.0,
                       submit_reused=True)
    out3 = await th.run_tail_hedge_async(ex3, write_report=False)
    assert out3["status"] == "ok" and out3["bond_volume"] == 0


@pytest.mark.asyncio
async def test_morning_submits_shadow_targets(monkeypatch, tmp_path):
    morning = _load("morning_0927")
    base = _load("_base")
    captured = {}

    class FakePipeline:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def execute_full_pipeline(self, target_positions, trade_date, strategy=None):
            captured["frame"] = target_positions
            captured["strategy"] = strategy
            return {"status": "success", "statistics": {"orders_submitted": 2}}

    def _fake_pipe_factory(**kwargs):
        return FakePipeline(**kwargs)

    monkeypatch.setattr(morning, "pipeline_for_shadow_live_submit", _fake_pipe_factory)
    live_pipe = base.pipeline_for_shadow_live_submit(xtquant_executor=FakeExecutor())
    captured["reconcile_after_execution"] = live_pipe._reconcile_after_execution
    captured["suppress_failure_alerts"] = getattr(live_pipe, "_suppress_failure_alerts", None)
    captured["twap_interval_seconds"] = live_pipe._execution_strategy.twap_interval_seconds
    captured["twap_slices"] = live_pipe._execution_strategy.twap_slices
    monkeypatch.setattr(
        "zstock.monitor_management.collectors.load_shadow_payload_for_date",
        lambda d: {
            "trade_date": "2026-12-16",
            "signal_trade_date": "2026-12-16",
            "holdings": [{"code": "511090", "weight": 0.5}, {"code": "511260", "weight": 0.5}],
        }
        if d == "2026-12-16"
        else {},
    )
    monkeypatch.setattr(base, "OUTPUT_ROOT", tmp_path / "output")

    async def _market_day(*args, **kwargs):
        return "2026-12-16"

    monkeypatch.setattr(morning, "_latest_market_day", _market_day)
    monkeypatch.setattr(
        "web.backend.job_scripts.morning_wecom.push_morning_wecom",
        lambda *a, **k: (True, None),
    )
    monkeypatch.setattr(morning, "_new_executor", lambda: FakeExecutor())

    result = await morning._run_async("2026-12-16")
    assert result["status"] == "ok"
    assert result["target_count"] == 2
    assert result["orders_submitted"] == 2
    assert list(captured["frame"]["code"]) == ["511090", "511260"]
    assert captured["reconcile_after_execution"] is False
    assert captured.get("suppress_failure_alerts") is True
    # 9:15 落在集合竞价时段，显式指定策略绕过 closed 判定
    assert captured["strategy"] == "twap_buy"
    # 小资金单笔提交：不拆 TWAP 批，批次间不 sleep
    assert captured["twap_interval_seconds"] == 0
    assert captured["twap_slices"] == 1
    # 调仓回执：按快照交易日落盘（FakePipeline 无 submitted_orders → 已生成的标的记 failed）
    assert result["snapshot_date"] == "2026-12-16"
    assert result["trade_date"] == "2026-12-16"
    from zstock.data_management import shadow_store

    receipt = shadow_store.load_receipt("2026-12-16")
    assert receipt["execution_date"] == "2026-12-16"
    report = (tmp_path / "output" / "morning" / "2026-12-16.md").read_text(encoding="utf-8")
    assert "9:15 早盘任务报告" in report
    assert set(receipt["by_code"]) == {"511090", "511260"}


@pytest.mark.asyncio
async def test_morning_writes_report_when_shadow_missing(tmp_path, monkeypatch):
    """缺 shadow 时仍写任务报告，前端卡片不出现「暂无报告」。"""
    morning = _load("morning_0927")
    base = _load("_base")
    monkeypatch.setattr(base, "OUTPUT_ROOT", tmp_path / "output")
    monkeypatch.setattr(
        "zstock.monitor_management.collectors.load_shadow_payload_for_date",
        lambda d: {},
    )
    wecom = []
    monkeypatch.setattr(
        "web.backend.job_scripts.morning_wecom.push_morning_wecom",
        lambda *a, **k: wecom.append(1) or (True, None),
    )
    result = await morning._run_async("2026-12-20")
    assert result["status"] == "error"
    assert len(wecom) == 1
    path = tmp_path / "output" / "morning" / "2026-12-20.md"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "影子账" in text and "拒绝真实下单" in text


def _morning_run_stub(monkeypatch, tmp_path, *, execution=None, pipeline_error=None,
                      market_day="2026-12-16", signal_day="2026-12-16", poll_error=None):
    """搭一套 _run_async 分支测试桩：返回 captured dict（记录 pipeline 入参/企微推送）。"""
    morning = _load("morning_0927")
    base = _load("_base")
    captured = {"pipe_kwargs": None, "wecom": []}

    class FakePipeline:
        def __init__(self, **kwargs):
            captured["pipe_kwargs"] = kwargs

        async def execute_full_pipeline(self, target_positions, trade_date, strategy=None):
            if pipeline_error:
                raise pipeline_error
            return execution or {"status": "success", "statistics": {"orders_submitted": 1},
                                 "results": {}}

    monkeypatch.setattr(morning, "pipeline_for_shadow_live_submit",
                        lambda **kw: FakePipeline(**kw))
    monkeypatch.setattr(
        "zstock.monitor_management.collectors.load_shadow_payload_for_date",
        lambda d: {
            "trade_date": d,
            "signal_trade_date": signal_day,
            "holdings": [{"code": "511090", "weight": 1.0}],
        } if d.startswith("2026") else {},
    )
    monkeypatch.setattr(base, "OUTPUT_ROOT", tmp_path / "output")

    async def _market_day(*args, **kwargs):
        return market_day

    monkeypatch.setattr(morning, "_latest_market_day", _market_day)

    class FakeExec:
        async def poll_broker_reports(self):
            if poll_error:
                raise poll_error

    monkeypatch.setattr(morning, "_new_executor", lambda: FakeExec())
    monkeypatch.setattr(
        "web.backend.job_scripts.morning_wecom.push_morning_wecom",
        lambda *a, **k: captured["wecom"].append(1) or (True, None),
    )
    return morning, captured


@pytest.mark.asyncio
async def test_morning_run_stale_signal_rejects_without_pipeline(monkeypatch, tmp_path):
    """371-376：signal 落后行情日 → 拒绝下单，pipeline 不执行。"""
    morning, captured = _morning_run_stub(
        monkeypatch, tmp_path, market_day="2026-12-18", signal_day="2026-12-17"
    )
    result = await morning._run_async("2026-12-18")
    assert result["status"] == "error" and "落后于全市场最新行情日" in result["error"]
    assert captured["pipe_kwargs"] is None


@pytest.mark.asyncio
async def test_morning_run_cli_poll_error_continues(monkeypatch, tmp_path):
    """401-402：独立 CLI 轮询券商回报失败 → 记日志继续下单。"""
    morning, captured = _morning_run_stub(
        monkeypatch, tmp_path, poll_error=RuntimeError("poll down")
    )
    result = await morning._run_async("2026-12-16")
    assert result["status"] == "ok" and captured["pipe_kwargs"] is not None


@pytest.mark.asyncio
async def test_morning_run_submission_skipped_and_defer_note(monkeypatch, tmp_path):
    """425-427：补跑 submission_skipped → 带出 qmt 标记；442-446：defer_note 不报错。"""
    morning, _cap = _morning_run_stub(monkeypatch, tmp_path, execution={
        "status": "success", "submission_skipped": True, "error": None,
        "message": "补跑：订单已落库跳过报单",
        "statistics": {"orders_submitted": 0, "orders_generated": 1},
        "results": {},
    })
    result = await morning._run_async("2026-12-16", submit_to_broker=False)
    assert result["submission_skipped"] is True
    assert result["qmt_submitted"] is False
    assert "订单已落库" in result["qmt_skip_note"]
    # 补跑跳过企微（485-486）
    assert result["wecom_pushed"] is False
    assert "补跑" in result["wecom_skip_reason"]

    # 442-446：partial + deferred>0 → defer_note，status 不报错
    morning2, _ = _morning_run_stub(monkeypatch, tmp_path, execution={
        "status": "partial", "error": "部分推迟",
        "statistics": {"orders_submitted": 1, "orders_deferred": 1, "orders_failed": 0},
        "results": {},
    })
    result2 = await morning2._run_async("2026-12-16")
    assert result2["status"] == "ok" and result2["error"] is None
    assert result2["defer_note"] == "部分推迟"


@pytest.mark.asyncio
async def test_morning_run_pipeline_exception_is_contained(monkeypatch, tmp_path):
    """465-468：pipeline 抛异常 → 收口为 result.error，不向外抛。"""
    morning, _cap = _morning_run_stub(
        monkeypatch, tmp_path, pipeline_error=RuntimeError("pipeline boom")
    )
    result = await morning._run_async("2026-12-16")
    assert result["status"] == "error" and "pipeline boom" in result["error"]


@pytest.mark.asyncio
async def test_morning_broker_check_detects_missing_remark():
    from web.backend.job_scripts.morning_broker_check import (
        _broker_order_refs,
        _morning_order_ids,
        check_morning_orders_reached_broker,
    )

    day = "2026-12-17"
    docs = [{"order_id": "20261217-511090-buy", "status": "pending",
             "claimed_at": "2026-12-17T09:15:01+08:00", "xt_order_id": -1}]
    assert _morning_order_ids(docs, day) == ["20261217-511090-buy"]
    assert "20261217-511090-buy" not in _broker_order_refs(
        [{"order_remark": "Order:OTHER-id"}]
    )

    class Exec:
        async def query_all_orders(self):
            return docs

        _qmt_util = type("Q", (), {"query_orders": lambda self: []})()

    out = await check_morning_orders_reached_broker(Exec(), day, retries=1, interval_seconds=0)
    assert out["status"] == "ok"
    assert out["missing"] == ["20261217-511090-buy"]


@pytest.mark.asyncio
async def test_morning_broker_check_all_landed():
    from web.backend.job_scripts.morning_broker_check import check_morning_orders_reached_broker

    day = "2026-12-17"
    oid = "20261217-511090-buy"

    class Exec:
        async def query_all_orders(self):
            return [{"order_id": oid, "status": "pending",
                     "claimed_at": "2026-12-17T09:15:01+08:00", "xt_order_id": -1}]

        _qmt_util = type(
            "Q",
            (),
            {"query_orders": lambda self: [{"order_remark": f"Order:{oid}"}]},
        )()

    out = await check_morning_orders_reached_broker(Exec(), day, retries=1, interval_seconds=0)
    assert out["status"] == "ok"
    assert out["missing"] == []
    assert oid in out["landed"]


def test_morning_rebalance_by_code_states():
    """调仓状态判定：已提交/失败/无需调仓，且不带入非目标代码。"""
    morning = _load("morning_0927")
    holdings = [{"code": "511090"}, {"code": "511260"}, {"code": "512800"}]

    class _Order:
        def __init__(self, code):
            self.stock_code = code

    execution = {
        "status": "success",
        "results": {
            "orders": [_Order("511090"), _Order("511260"), _Order("999999")],
            "submitted_orders": [
                {"stock_code": "511090", "status": "filled"},
                {"stock_code": "511260.SH", "status": "rejected"},
            ],
        },
    }
    by_code = morning.build_rebalance_by_code(execution, holdings)
    assert by_code == {"511090": "submitted", "511260": "failed", "512800": "unchanged"}

    # no_orders：全部无需调仓（目标已对齐）
    assert morning.build_rebalance_by_code({"status": "no_orders"}, holdings) == {
        "511090": "unchanged", "511260": "unchanged", "512800": "unchanged",
    }

    class _OrderId:
        def __init__(self, code, oid):
            self.stock_code = code
            self.order_id = oid

    defer_exec = {
        "status": "partial",
        "results": {
            "orders": [
                _OrderId("511090", "20261217-511090-S"),
                _OrderId("511260", "20261217-511260-B"),
            ],
            "submitted_orders": [{
                "order_id": "20261217-511090-S",
                "stock_code": "511090",
                "status": "pending",
            }],
            "execution_report": {
                "deferred": 1,
                "failed": 0,
                "failure_details": ["511260 买单推迟：卖单回款未到"],
            },
        },
    }
    assert morning.build_rebalance_by_code(defer_exec, holdings) == {
        "511090": "submitted",
        "511260": "deferred",
        "512800": "unchanged",
    }

    cancel_exec = {
        "status": "partial",
        "results": {
            "orders": [_OrderId("511090", "20261217-511090-S")],
            "submitted_orders": [{
                "order_id": "20261217-511090-S",
                "stock_code": "511090",
                "status": "pending_cancel",
            }],
            "execution_report": {"deferred": 0, "reused": 1, "failed": 0, "failure_details": []},
        },
    }
    assert morning.build_rebalance_by_code(cancel_exec, [{"code": "511090"}]) == {
        "511090": "cancel_pending",
    }


def test_morning_rebalance_by_code_remaining_branches():
    """补覆盖 by_code 判定的剩余分支：非推迟标记、submission_skipped、
    order_id 不在生成集合、pending 兜底转 failed、部分现金推迟/复用撤挂。"""
    morning = _load("morning_0927")

    class _Order:
        def __init__(self, code, oid="", direction="sell"):
            self.stock_code = code
            self.order_id = oid
            self.direction = direction

    holdings = [{"code": "511090"}, {"code": "511260"}, {"code": "512800"}]

    # 74 行：failure_details 无推迟标记 → 不识别为推迟
    assert morning._codes_in_failure_details(
        ["511260 买单已提交"], ["511260"]
    ) == set()
    assert morning._codes_in_failure_details(
        ["511260 买单推迟：回款未到"], ["511260"]
    ) == {"511260"}

    # 99-103 行：submission_skipped（补跑只落库不报单）→ 生成单标 pending
    skip_exec = {
        "status": "success",
        "submission_skipped": True,
        "results": {"orders": [_Order("511090", "20261217-511090-S")]},
    }
    assert morning.build_rebalance_by_code(skip_exec, holdings) == {
        "511090": "pending", "511260": "unchanged", "512800": "unchanged",
    }

    # 134 行：submitted_orders 的 order_id 不在生成集合 → 跳过
    # 137 行：code 不在目标 → 跳过
    stray_exec = {
        "status": "success",
        "results": {
            "orders": [_Order("511090", "20261217-511090-S")],
            "submitted_orders": [
                {"order_id": "OTHER-1", "stock_code": "511090", "status": "filled"},
                {"order_id": "20261217-511090-S", "stock_code": "999999", "status": "filled"},
            ],
            "execution_report": {},
        },
    }
    # 511090 生成单未被 submitted 命中 → pending 兜底转 failed
    assert morning.build_rebalance_by_code(stray_exec, holdings) == {
        "511090": "failed", "511260": "unchanged", "512800": "unchanged",
    }

    # 150-159 行：partial + 买单推迟 / sell 复用撤挂 / pending 兜底 failed
    partial_buy = {
        "status": "partial",
        "results": {
            "orders": [_Order("511090", "o1", direction="buy")],
            "submitted_orders": [],
            "execution_report": {"deferred": 1, "reused": 0,
                                 "failure_details": ["511090 买单推迟"]},
        },
    }
    assert morning.build_rebalance_by_code(partial_buy, [{"code": "511090"}]) == {
        "511090": "deferred",
    }
    sell_reuse = {
        "status": "partial",
        "results": {
            "orders": [_Order("511090", "o1", direction="sell")],
            "submitted_orders": [],
            "execution_report": {"deferred": 1, "reused": 1, "failure_details": []},
        },
    }
    assert morning.build_rebalance_by_code(sell_reuse, [{"code": "511090"}]) == {
        "511090": "cancel_pending",
    }

    # 163 行：成功但 submitted_orders 未落任何状态 → pending 兜底 failed
    pending_only = {
        "status": "success",
        "results": {
            "orders": [_Order("511090", "o1")],
            "submitted_orders": [],
            "execution_report": {},
        },
    }
    assert morning.build_rebalance_by_code(pending_only, [{"code": "511090"}]) == {
        "511090": "failed",
    }


def test_morning_write_rebalance_receipt_branches(monkeypatch):
    """调仓回执：无快照日跳过；正常写入 MongoDB；写入异常只记日志返回 None。"""
    from test.shadow_store_fake import install_fake_shadow_store
    from zstock.data_management import shadow_store

    morning = _load("morning_0927")
    db = install_fake_shadow_store(monkeypatch)

    assert morning.write_rebalance_receipt(
        "", "2026-12-17", {"status": "success"}, {"511090": "submitted"}
    ) is None
    ref = morning.write_rebalance_receipt(
        "2026-12-16", "2026-12-17", {"status": "success", "statistics": {"orders_submitted": 1}},
        {"511090": "submitted"},
    )
    assert ref == "db://shadow_receipts/2026-12-16"
    receipt = shadow_store.load_receipt("2026-12-16", db=db)
    assert receipt["status"] == "success"
    assert receipt["orders_submitted"] == 1
    assert receipt["by_code"] == {"511090": "submitted"}

    # 存储层写入失败 → 返回 None，不抛
    monkeypatch.setattr(
        shadow_store, "save_receipt", lambda *a, **k: (_ for _ in ()).throw(OSError("db"))
    )
    assert morning.write_rebalance_receipt(
        "2026-12-16", "2026-12-17", {"status": "success"}, {}
    ) is None


# ---------- 盘后复盘：读 state 路径与报告落盘 ----------
def test_postmarket_collect_states_paths():
    pm = _load("postmarket_1800")
    states = pm.collect_task_states()
    assert set(states) == {
        "8:00盘前体检",
        "9:15~15:01盘中任务(含9:15集合竞价报单/14:00撤挂/14:55盘尾避险/15:01收盘回报核对)",
        "18:00盘后复盘", "20:00夜间计算",
    }


def test_postmarket_run_no_llm_no_push_writes_report(tmp_path, monkeypatch):
    pm = _load("postmarket_1800")
    monkeypatch.setattr(pm, "sync_stockdb_data", lambda day=None: {"ok": True, "noop_verified": True})
    out = tmp_path / "output/postmarket"
    monkeypatch.setattr(pm, "OUTPUT_DIR", out)
    monkeypatch.setattr("web.backend.daily_trading_summary._SUMMARY_DIR", tmp_path / "daily_summary")
    monkeypatch.setattr(pm, "collect_task_states", lambda day=None: {
        "9:15早盘任务": {"available": True, "ran_today": True, "last_status": "ok", "last_message": "done"},
    })
    monkeypatch.setattr(pm, "collect_today_orders", lambda day=None: {"available": True, "total": 0,
        "by_status": {}, "by_direction": {}, "bond_bought": 0})
    # 本用例只验证「无 LLM/无推送也能写报告」，需给一份可用影子账，
    # 否则影子账缺失会把 status 记成 error（那是另一个用例的职责）。
    monkeypatch.setattr(pm, "collect_shadow_snapshot", lambda day=None: {
        "available": True, "required_trade_date": "2026-12-19", "trade_date": "2026-12-19",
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
    # 单测不依赖本机 QMT 桥的实时资金字段（非交易时段可能返回 total_value=0）
    monkeypatch.setattr("web.backend.daily_trading_summary._actual_portfolio_weights",
                        lambda day: {"available": True, "weights": {"511090": 1.0},
                                     "cash": 0.0, "total_value": 1000.0, "error": None})

    result = pm.run(use_llm=False, push=False)
    assert result["llm_skipped"] is True and result["analysis"] is None
    # 返回体必须带 status，否则基类把成功的复盘记成 error、立即跑抛 RuntimeError
    assert result["status"] == "ok" and result["message"]
    day = datetime.now().strftime("%Y-%m-%d")
    assert (out / f"{day}.md").is_file() and (out / f"{day}.json").is_file()
    # 正常（含降级但 status=ok）的复盘仍要落库，跳过逻辑不能扩大化
    import web.backend.daily_reconciliation as daily_mod
    import web.backend.order_reconciliation as order_mod

    assert daily_mod.save_daily_reconciliation.call_count == 1
    assert order_mod.reconcile_today_orders.call_count == 1
    assert "reconciliation_skipped" not in result


def test_postmarket_shadow_missing_marks_status_error(tmp_path, monkeypatch, caplog):
    """影子账缺失记 error，报告/日志照常写出，但**不生成对账数据**。

    上游 20:00 夜跑没产出当天 shadow 时，早盘/盘中任务都因此停摆；复盘若还
    显示 ok，页面和调度器会把整条断链误判成正常。影子侧为空时 L1 跟踪误差是
    伪值，落进 daily_reconciliation 只会让页面出现「非交易日/失败当天」的假
    对账记录，因此失败运行跳过订单回写与组合级落库，只保留报告与告警。
    """
    pm = _load("postmarket_1800")
    monkeypatch.setattr(pm, "sync_stockdb_data", lambda day=None: {"ok": True, "noop_verified": True})
    out = tmp_path / "output/postmarket"
    monkeypatch.setattr(pm, "OUTPUT_DIR", out)
    monkeypatch.setattr("web.backend.daily_trading_summary._SUMMARY_DIR", tmp_path / "daily_summary")
    monkeypatch.setattr(pm, "collect_task_states", lambda day=None: {})
    monkeypatch.setattr(pm, "collect_today_orders", lambda day=None: {"available": True, "total": 0,
        "by_status": {}, "by_direction": {}, "bond_bought": 0})
    # 让真实的 collect_shadow_snapshot 跑起来，才能验证它把缺失记成 ERROR 日志。
    import unittest.mock as mock
    shadow_err = "缺少 2026-12-19 的影子账快照 shadow/2026-12-19.json（需先成功跑 20:00 夜跑）"
    monkeypatch.setattr("zstock.monitor_management.collectors.calendar_today",
                        lambda: "2026-12-19")
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_target_positions",
                        mock.Mock(return_value={"available": False, "error": shadow_err}))
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_system_health",
                        lambda **kw: {"web_backend_errors": {"available": True, "lines": []},
                                      "qmt_bridge": {"available": True, "events": []}})
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_news",
                        lambda **kw: {"available": True, "items": []})
    monkeypatch.setattr(pm, "_load_config", lambda: {"risk_alert_threshold": "medium",
        "news_limit": 20, "log_lookback_hours": 12})

    with caplog.at_level("INFO"):
        result = pm.run(use_llm=False, push=False)

    assert result["status"] == "error"
    assert "影子账" in str(result.get("error") or "")
    assert "影子账缺失" in result["message"]
    # 采集阶段的 ERROR 日志 + 交给 AI 的 prompt 都要如实带上缺失信息。
    assert "盘后复盘影子账不可用" in caplog.text
    assert "拿不到影子账快照" in caplog.text
    # 关键：状态记 error，但报告照常写出，不能像盘中那样直接停摆。
    day = datetime.now().strftime("%Y-%m-%d")
    assert (out / f"{day}.md").is_file() and (out / f"{day}.json").is_file()
    assert json.loads((out / f"{day}.json").read_text(encoding="utf-8"))["status"] == "error"
    # 失败运行不得生成对账数据：跳过原因写进返回体，两个落库入口一次都不调用
    assert "跳过订单级回写与日结对账落库" in result["reconciliation_skipped"]
    import web.backend.daily_reconciliation as daily_mod
    import web.backend.order_reconciliation as order_mod

    assert daily_mod.save_daily_reconciliation.call_count == 0
    assert order_mod.reconcile_today_orders.call_count == 0


def test_postmarket_logs_every_step_and_order_details(tmp_path, monkeypatch, caplog):
    """盘后复盘四步（采集 → AI → AI 返回 → 企微）+ 影子账户、逐笔委托都要进日志。"""
    pm = _load("postmarket_1800")
    monkeypatch.setattr(pm, "sync_stockdb_data", lambda day=None: {"ok": True, "noop_verified": True})
    monkeypatch.setattr(pm, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr("web.backend.daily_trading_summary._SUMMARY_DIR", tmp_path / "daily_summary")
    monkeypatch.setattr(pm, "collect_task_states", lambda day=None: {
        "9:15早盘任务": {"available": True, "ran_today": True, "last_status": "ok", "last_message": "done"},
    })
    monkeypatch.setattr(pm, "collect_today_orders", lambda day=None: {
        "available": True, "total": 1, "by_status": {"rejected": 1},
        "by_direction": {"buy": 1}, "bond_bought": 0,
        "items": [{"order_id": "O-TEST-1", "stock_code": "511090", "direction": "buy",
                   "volume": 100, "price": 124.142, "status": "rejected"}],
    })
    monkeypatch.setattr(pm, "collect_shadow_snapshot", lambda day=None: {
        "available": True, "required_trade_date": "2026-12-15", "trade_date": "2026-12-15",
        "market_grade": "red", "book_state": "defense", "regime": "reversal",
        "holdings": [{"code": "511090", "weight": 0.5}], "error": None,
    })
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_system_health",
                        lambda **kw: {"web_backend_errors": {"available": True, "lines": []},
                                      "qmt_bridge": {"available": True, "events": []}})
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_news",
                        lambda **kw: {"available": True, "items": [{"title": "测试快讯"}]})
    monkeypatch.setattr(pm, "_load_config", lambda: {"risk_alert_threshold": "medium",
        "news_limit": 20, "log_lookback_hours": 12})

    import zstock.monitor_management.llm_client as llm_client
    import zstock.monitor_management.wecom_sender as wecom_sender
    monkeypatch.setattr(llm_client, "analyze", lambda prompt, timeout=60.0: {
        "risk_level": "high", "summary": "AI摘要", "issues": ["一个问题"], "recommendation": "建议",
    })
    monkeypatch.setattr(wecom_sender, "send_markdown", lambda content: None)

    with caplog.at_level("INFO"):
        result = pm.run(use_llm=True, push=True)

    assert result["pushed"] is True
    for title in ("第一步开始：收集数据·定时任务状态", "第一步开始：收集数据·今日委托",
                  "第一步开始：收集数据·影子账户", "第一步开始：收集数据·系统运行状况",
                  "第一步开始：收集数据·财经快讯", "第二步开始：给AI的数据 prompt",
                  "第三步开始：AI返回的数据 analysis", "第四步开始：给企微的数据 message"):
        assert title in caplog.text, title
    # 每一步开始/结束都带时间戳（YYYY-MM-DD HH:MM:SS）
    import re
    assert len(re.findall(r"----- 第[一二三四五六]步开始：.*  \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} -----", caplog.text)) >= 8
    assert len(re.findall(r"----- 第[一二三四五六]步结束：\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} -----", caplog.text)) >= 8
    assert "511090" in caplog.text
    assert "O-TEST-1" in caplog.text and "124.142" in caplog.text
    assert "委托逐笔明细" in caplog.text
    assert "AI摘要" in caplog.text and "推送判定" in caplog.text


def test_postmarket_main_no_llm_no_push(tmp_path, monkeypatch):
    """main() 的 --no-llm --no-push 通道能跑通（曾因 _setup_logging 签名不一致报错）。"""
    import sys
    pm = _load("postmarket_1800")
    monkeypatch.setattr(pm, "sync_stockdb_data", lambda day=None: {"ok": True, "noop_verified": True})
    out = tmp_path / "output/postmarket"
    monkeypatch.setattr(pm, "OUTPUT_DIR", out)
    monkeypatch.setattr("web.backend.daily_trading_summary._SUMMARY_DIR", tmp_path / "daily_summary")
    monkeypatch.setattr(pm, "_setup_logging", lambda name: tmp_path / "test.log")
    monkeypatch.setattr(pm, "collect_task_states", lambda day=None: {})
    monkeypatch.setattr(pm, "collect_today_orders", lambda day=None: {"available": False, "total": 0,
        "by_status": {}, "by_direction": {}, "bond_bought": 0, "error": "test"})
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_system_health",
                        lambda **kw: {"web_backend_errors": {"available": True, "lines": []},
                                      "qmt_bridge": {"available": True, "events": []}})
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_news",
                        lambda **kw: {"available": True, "items": []})
    monkeypatch.setattr(pm, "_load_config", lambda: {"risk_alert_threshold": "medium",
        "news_limit": 20, "log_lookback_hours": 12})
    assert pm.main(["--no-llm", "--no-push"]) == 0


# ---------- 夜跑：漏跑补偿 ----------
def test_nightly_recover_missed_run(monkeypatch):
    from web.backend.job_scripts.nightly_2000 import scheduler as sched
    from datetime import datetime as dt, timedelta
    monkeypatch.setattr(sched, "enabled", True)
    monkeypatch.setattr(sched, "last_status", "ok")
    monkeypatch.setattr(sched, "last_run", (dt.now() - timedelta(days=1)).isoformat(sep=" "))
    monkeypatch.setattr(sched, "next_run", (dt.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
    assert sched._recover_missed_run() is True
    # 已成功跑过则不再补跑
    monkeypatch.setattr(sched, "last_run", dt.now().isoformat(sep=" "))
    monkeypatch.setattr(sched, "next_run", (dt.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
    assert sched._recover_missed_run() is False


# ---------- 迁移自旧 zstock/trading_management 测试的独特分支 ----------
@pytest.mark.asyncio
async def test_noon_cancel_fail_skips_resubmit(monkeypatch):
    """午盘撤单失败时不重挂，避免新旧并存。"""
    noon = _load("noon_1400")
    today = datetime.now().strftime("%Y-%m-%d")
    orders = [{"order_id": "B1", "code": "600000", "direction": "buy", "side": "buy",
               "volume": 1000, "filled_volume": 0, "status": "pending",
               "submitted_at": f"{today}T01:00:00+00:00"}]
    ex = FakeExecutor(orders=orders, prices={"600000": 10.0}, cancel_ok=False)
    monkeypatch.setattr(noon, "_new_executor", lambda: ex)
    monkeypatch.setattr(noon, "_load_env", lambda: None)

    result = await noon._run_async()
    assert result["cancel_failed"] == 1
    assert result["resubmitted"] == 0
    assert not ex.submitted


@pytest.mark.asyncio
async def test_noon_skips_old_orders(monkeypatch):
    """午盘只处理今日委托，历史遗留单不撤。"""
    noon = _load("noon_1400")
    orders = [{"order_id": "OLD", "code": "600000", "direction": "buy",
               "volume": 1000, "filled_volume": 0, "status": "pending",
               "submitted_at": "2026-01-01T01:00:00+00:00"}]
    ex = FakeExecutor(orders=orders, prices={"600000": 10.0})
    monkeypatch.setattr(noon, "_new_executor", lambda: ex)
    monkeypatch.setattr(noon, "_load_env", lambda: None)

    result = await noon._run_async()
    assert result["cancelled"] == 0
    assert not ex.cancelled


@pytest.mark.asyncio
async def test_tail_no_price_returns_error(monkeypatch):
    """尾盘拿不到国债现价时报错且不下单。"""
    tail = _load("tail_1456")
    ex = FakeExecutor(orders=[], prices={}, cash=100000.0)
    monkeypatch.setattr(tail, "_new_executor", lambda: ex)
    monkeypatch.setattr(tail, "_load_env", lambda: None)

    result = await tail._run_async()
    assert result["status"] == "error"
    assert "国债现价" in result["error"]
    assert not ex.submitted


@pytest.mark.asyncio
async def test_intraday_tick_builds_book_and_syncs_positions(monkeypatch):
    """盘中 tick：能建账本、同步持仓、推进价格机，不连真实桥；卖出决策由 IntradayBook 单测覆盖。"""
    intraday = _load("intraday_0930")
    # 本用例验证 tick 主流程，不依赖真实交易日历（否则周六/节假日会整拍跳过）
    monkeypatch.setattr(
        "zstock.common.utils.common_utils.trading_day_status_cached", lambda day: True
    )
    monkeypatch.setattr(intraday, "_intraday_book", None)
    monkeypatch.setattr(intraday, "_intraday_book_day", "")
    # 固定在新交易时段内，避免受当前系统时钟（午休/收盘）影响
    today = datetime.now().replace(hour=10, minute=3, second=0, microsecond=0)
    positions = [{"code": "600000", "volume": 1000, "can_use_volume": 1000,
                  "cost_price": 10.0}]
    ex = FakeExecutor(positions=positions, prices={"600000": 12.0})
    monkeypatch.setattr(intraday, "_new_executor", lambda: ex)
    monkeypatch.setattr(intraday, "_load_env", lambda: None)
    monkeypatch.setattr(
        intraday,
        "load_shadow_for_calendar_day",
        lambda day, **kw: (
            {"trade_date": day, "holdings": [{"code": "600000", "weight": 1.0}]},
            None,
        ),
    )

    r1 = await intraday._run_async(now=today)
    assert r1["status"] == "ok"
    # 账本已建立、按当天日期缓存，持仓被同步进去
    assert intraday._intraday_book is not None
    assert intraday._intraday_book_day == today.strftime("%Y-%m-%d")
    assert "600000" in intraday._intraday_book.lots
    assert intraday._intraday_book.lots["600000"].volume == 1000
    # 同一 5 分钟 slot 再 tick 不会重复处理（节流）
    r2 = await intraday._run_async(now=today)
    assert r2["status"] == "ok"


@pytest.mark.asyncio
async def test_intraday_logs_shadow_and_generated_orders(monkeypatch, caplog):
    """盘中 tick 的影子账目标、行情输入、决策动作、逐笔订单与提交结果都要进日志。"""
    import web.backend.job_scripts.intraday_book as ib

    intraday = _load("intraday_0930")
    monkeypatch.setattr(
        "zstock.common.utils.common_utils.trading_day_status_cached", lambda day: True
    )
    monkeypatch.setattr(intraday, "_intraday_book", None)
    monkeypatch.setattr(intraday, "_intraday_book_day", "")
    monkeypatch.setattr(intraday, "_load_env", lambda: None)
    monkeypatch.setattr(
        intraday,
        "load_shadow_for_calendar_day",
        lambda day, **kw: (
            {"trade_date": day, "holdings": [{"code": "600000", "weight": 1.0}]},
            None,
        ),
    )
    today = datetime.now().replace(hour=10, minute=3, second=0, microsecond=0)
    ex = FakeExecutor(
        positions=[{"code": "600000", "volume": 1000, "can_use_volume": 1000, "cost_price": 10.0}],
        prices={"600000": 12.0},
    )
    monkeypatch.setattr(intraday, "_new_executor", lambda: ex)
    monkeypatch.setattr(
        ib.IntradayBook, "on_prices",
        lambda self, now, prices: [
            {"action": "sell", "code": "600000", "volume": 500, "price": 12.0, "reason": "测试风控"}
        ],
    )

    with caplog.at_level("INFO"):
        result = await intraday._run_async(now=today)

    assert result["status"] == "ok" and result["sells"] == 1
    assert len(ex.submitted) == 1
    assert result["orders"][0]["order_id"].startswith("INTRADAY-")
    assert result["orders"][0]["xt_order_id"] == 123
    assert result["orders_submitted"] == 1
    # 输入、决策、订单、提交、汇总五段都要有完整数据
    assert "盘中 tick 输入（影子账目标/持仓/行情）" in caplog.text
    assert "盘中 on_prices 决策动作" in caplog.text
    assert "盘中生成订单 INTRADAY-" in caplog.text
    assert '"volume": 500' in caplog.text
    assert "测试风控" in caplog.text
    assert "盘中订单提交完成" in caplog.text
    assert "盘中 tick 执行汇总" in caplog.text


@pytest.mark.asyncio
async def test_intraday_rejects_missing_shadow_file(monkeypatch):
    """盘中必须读 shadow/{今天}.json，缺文件时不沿用目录里其它日期的快照。"""
    intraday = _load("intraday_0930")
    monkeypatch.setattr(
        "zstock.common.utils.common_utils.trading_day_status_cached", lambda day: True
    )
    monkeypatch.setattr(intraday, "_intraday_book", None)
    monkeypatch.setattr(intraday, "_intraday_book_day", "")
    monkeypatch.setattr(intraday, "_load_env", lambda: None)
    today = datetime.now().replace(hour=10, minute=3, second=0, microsecond=0)
    monkeypatch.setattr(
        intraday,
        "load_shadow_for_calendar_day",
        lambda day, **kw: ({}, f"缺少当天（{day}）的影子账快照"),
    )
    ex = FakeExecutor(positions=[], prices={})
    monkeypatch.setattr(intraday, "_new_executor", lambda: ex)
    result = await intraday._run_async(now=today)
    assert result["status"] == "error"
    assert "影子账" in (result.get("error") or "")
    assert not ex.submitted


@pytest.mark.asyncio
async def test_morning_empty_shadow_is_no_orders(monkeypatch):
    """早盘影子账为空时不提交委托。"""
    morning = _load("morning_0927")
    monkeypatch.setattr(
        "zstock.monitor_management.collectors.calendar_today",
        lambda ref=None: "2026-12-15",
    )
    monkeypatch.setattr(
        "zstock.monitor_management.collectors.load_shadow_payload_for_date",
        lambda d: {"trade_date": "2026-12-15", "holdings": []}
        if d == "2026-12-15"
        else {},
    )

    result = await morning._run_async("2026-12-16")
    assert result["status"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("signal_trade_date,market_day", [
    ("2026-12-14", "2026-12-15"),  # signal 落后全市场最新行情日
])
async def test_morning_rejects_stale_shadow_before_real_orders(
    monkeypatch, signal_trade_date, market_day
):
    """影子账 signal 落后全市场最新行情日时，拒绝提交委托。"""
    morning = _load("morning_0927")
    called = []

    class FakePipeline:
        def __init__(self, **_kwargs):
            called.append("pipeline")

        async def execute_full_pipeline(self, target_positions, trade_date, strategy=None):
            called.append("executed")
            return {"status": "success", "statistics": {"orders_submitted": 1}}

    async def _market_day(*args, **kwargs):
        return market_day

    monkeypatch.setattr("zstock.order_management.pipeline.OrderManagementPipeline", FakePipeline)
    monkeypatch.setattr(
        "zstock.monitor_management.collectors.calendar_today",
        lambda ref=None: "2026-12-15",
    )

    def _load_shadow(d):
        if d != "2026-12-15":
            return {}
        return {
            "trade_date": "2026-12-15",
            "signal_trade_date": signal_trade_date,
            "holdings": [{"code": "511090", "weight": 0.5}],
        }

    monkeypatch.setattr(
        "zstock.monitor_management.collectors.load_shadow_payload_for_date",
        _load_shadow,
    )
    monkeypatch.setattr(morning, "_latest_market_day", _market_day)

    result = await morning._run_async("2026-12-16")
    assert result["status"] == "error"
    assert called == []  # 绝不走到真实下单


def test_postmarket_build_prompt_contains_sections():
    """盘后复盘 prompt 覆盖任务/委托/影子账/日志/新闻各段。"""
    pm = _load("postmarket_1800")
    shadow = {
        "available": True, "trade_date": "2026-12-15", "market_grade": "red",
        "book_state": "defense", "regime": "reversal",
        "holdings": [{"code": "511090", "weight": 0.5}],
    }
    prompt = pm.build_prompt(
        {"9:15早盘任务": {"available": True, "last_status": "ok"}},
        {"available": True, "total": 1, "by_status": {"ok": 1}},
        {"web_backend_errors": {"available": True, "lines": []}},
        {"available": True, "items": [{"title": "测试快讯"}]},
        shadow=shadow,
    )
    assert prompt and isinstance(prompt, str)
    for kw in ("早盘", "委托", "影子账", "日志", "快讯", "511090", "2026-12-15"):
        assert kw in prompt, kw


def test_postmarket_prompt_distinguishes_today_from_stale_task_failures():
    """prompt 必须明确标注：今日已跑才算新故障；未运行/往日 error 是历史遗留。"""
    pm = _load("postmarket_1800")
    tasks = {
        "今日失败任务": {"available": True, "ran_today": True,
                     "last_run": "2026-12-21 10:00:00", "last_status": "error",
                     "last_message": "今天真失败"},
        "历史遗留任务": {"available": True, "ran_today": False,
                     "last_run": "2026-12-19 18:08:13", "last_status": "error",
                     "last_message": "data_update 退出码 1"},
    }
    prompt = pm.build_prompt(tasks, {"available": True, "total": 0},
                             {"web_backend_errors": {"available": True, "lines": []}},
                             {"available": True, "items": []})
    assert "判定口径" in prompt
    assert "【今日已跑】" in prompt
    assert "【今日未运行｜历史状态，非今日故障】" in prompt
    assert "2026-12-21 10:00:00" in prompt
    assert "2026-12-19 18:08:13" in prompt


def test_postmarket_degraded_message_excludes_stale_failures():
    """降级告警不能把往日 error 报成「今日失败任务」。"""
    pm = _load("postmarket_1800")
    tasks = {
        "今日挂": {"available": True, "ran_today": True, "last_status": "error"},
        "往日挂": {"available": True, "ran_today": False, "last_status": "error"},
    }
    msg = pm._format_degraded_message(tasks, {"available": True, "total": 0}, "AI 不可用")
    assert "今日失败任务: 今日挂(error)" in msg
    assert "往日挂" not in msg.split("今日失败任务:")[1].split("\n")[0]
    assert "今天无运行记录" in msg


def test_postmarket_collect_today_orders_uses_isolated_session(monkeypatch, caplog):
    """查今日委托必须走隔离会话 + order_store，且不能对连接池 / 仓储返回值做布尔判空。

    历史上这里用 `db_manager.mongo_db` + `asyncio.run()` 复用主循环连接，Web 进程内报
    "attached to a different loop"；更早还用 `if not db` 判空（Motor 对 bool() 直接抛错）。
    现在委托台账走 ``order_store.orders_on_day``，仍在隔离会话的独立事件循环里执行。
    """
    import asyncio

    from zstock.data_management.stores import order_store

    pm = _load("postmarket_1800")
    seen_day = []

    async def _orders_on_day(day):
        seen_day.append(day)
        return [{
            "order_id": "O-TEST-1", "stock_code": "511090", "direction": "buy",
            "volume": 100, "price": 124.142, "price_type": "limit",
            "status": "rejected", "reject_reason": "测试拒绝原因",
        }]

    monkeypatch.setattr(order_store, "orders_on_day", _orders_on_day)
    # 模拟隔离会话：在自己的事件循环里跑协程，不连真实 PG
    monkeypatch.setattr(pm, "run_async_with_isolated_db",
                        lambda coro_factory: asyncio.run(coro_factory()))

    with caplog.at_level("INFO"):
        out = pm.collect_today_orders()
    assert out["available"] is True
    assert out["total"] == 1
    assert out["error"] is None
    assert len(seen_day) == 1 and len(seen_day[0]) == 10
    # 逐笔明细必须留下来并打进日志，不能只剩按状态/方向的汇总数字
    assert out["items"][0]["order_id"] == "O-TEST-1"
    assert out["items"][0]["reject_reason"] == "测试拒绝原因"
    assert "今日委托逐笔明细（共 1 笔）" in caplog.text
    assert "O-TEST-1" in caplog.text


def test_postmarket_collect_shadow_snapshot(monkeypatch):
    """影子账收集要把快照转成复盘可用的结构（明细日志由 _base 统一打）。"""
    import unittest.mock as mock

    pm = _load("postmarket_1800")
    payload = {
        "trade_date": "2026-12-15", "market_grade": "red", "book_state": "defense",
        "regime": "reversal",
        "holdings": [{"code": "511090", "weight": 0.5}, {"code": "511260", "weight": 0.5}],
    }
    ok_targets = {
        "available": True,
        "trade_date": "2026-12-15",
        "market_grade": "red",
        "book_state": "defense",
        "regime": "reversal",
        "holdings": payload["holdings"],
        "error": None,
    }
    with mock.patch(
        "zstock.monitor_management.collectors.collect_target_positions",
        return_value=ok_targets,
    ), mock.patch(
        "zstock.monitor_management.collectors.calendar_today",
        return_value="2026-12-15",
    ):
        out = pm.collect_shadow_snapshot()

    assert out["available"] is True
    assert out["trade_date"] == "2026-12-15"
    assert out["market_grade"] == "red"
    assert [h["code"] for h in out["holdings"]] == ["511090", "511260"]

    with mock.patch(
        "zstock.monitor_management.collectors.collect_target_positions",
        return_value={"available": False, "error": "缺少快照"},
    ), mock.patch(
        "zstock.monitor_management.collectors.calendar_today",
        return_value="2026-12-15",
    ):
        empty = pm.collect_shadow_snapshot()
    assert empty["available"] is False and empty["error"]


# ---------- 盘前体检：AI 降级时状态不能记 ok ----------
@pytest.mark.asyncio
@pytest.mark.parametrize("result,expected_status", [
    ({"analysis": {"risk_level": "low"}, "llm_skipped": False,
      "llm_skip_reason": None, "pushed": True}, "ok"),
    ({"analysis": None, "llm_skipped": True,
      "llm_skip_reason": "LLM 返回 HTTP 403: Free quota exhausted", "pushed": True}, "error"),
    ({"analysis": {}, "llm_skipped": False,
      "llm_skip_reason": None, "pushed": True}, "error"),
    ({"analysis": None, "llm_skipped": True,
      "llm_skip_reason": "--no-llm", "pushed": False}, "ok"),
    ({"analysis": {"risk_level": "high"}, "pushed": True,
      "rules": {
          "fail_count": 1,
          "checks": [
              {
                  "id": "qmt_ping",
                  "name": "QMT HTTP 桥 ping",
                  "status": "fail",
                  "detail": "connect 返回 False",
              }
          ],
      }}, "error"),
])
async def test_premarket_execute_status_on_llm_degradation(tmp_path, monkeypatch, result, expected_status):
    """AI 不可用但 run() 正常返回时，状态必须记 error 而非 ok；
    显式 --no-llm 与成功分析仍记 ok。"""
    from web.backend.job_scripts import premarket_0800

    sched = premarket_0800.scheduler
    monkeypatch.setattr(sched, "state_path", tmp_path / "state.json")
    monkeypatch.setattr(sched, "state_dir", tmp_path)
    monkeypatch.setattr(sched, "_executor", lambda: result)
    monkeypatch.setattr("zstock.common.logging_setup.attach_file_log",
                        lambda name: tmp_path / f"{name}.log")

    await sched._execute()
    assert sched.last_status == expected_status
    if expected_status == "error":
        assert (
            "HTTP 403" in sched.last_message
            or "未返回分析结论" in sched.last_message
            or "规则验证失败" in sched.last_message
        )
    # 不要把测试状态落进生产文件
    assert sched.state_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("mod_name,log_name", [
    ("premarket_0800", "premarket_0800"),
    ("nightly_2000", "nightly_2000"),
])
async def test_rewritten_execute_sets_log_isolation(
    tmp_path, monkeypatch, mod_name, log_name
):
    """premarket/nightly 重写了 _execute，仍必须设置日志隔离标记并在结束后释放。

    否则重写版执行期间的日志会串进其它任务文件（上一轮只修了走基类的任务）。
    """
    import zstock.common.logging_setup as ls

    mod = importlib.import_module(f"web.backend.job_scripts.{mod_name}")
    sched = mod.scheduler
    monkeypatch.setattr(sched, "state_path", tmp_path / "state.json")
    monkeypatch.setattr(sched, "state_dir", tmp_path)
    monkeypatch.setattr("zstock.common.logging_setup.attach_file_log",
                        lambda name: tmp_path / f"{name}.log")

    seen = {}

    async def _fake_run_nightly(args):
        seen["during_nightly"] = ls._active_log_script.get()
        return 0

    if mod_name == "premarket_0800":
        def _executor():
            seen["during"] = ls._active_log_script.get()
            return {"analysis": {"risk_level": "low"}, "pushed": False}
        monkeypatch.setattr(sched, "_executor", _executor)
        await sched._execute()
    else:
        monkeypatch.setattr("zstock.data_management.script.nightly_pipeline._parse_args",
                            lambda argv: type("Args", (), {"errors": []})())
        monkeypatch.setattr("zstock.data_management.script.nightly_pipeline.run_nightly",
                            _fake_run_nightly)
        await sched._execute(claimed=True)
        seen["during"] = seen.pop("during_nightly")

    assert seen["during"] == log_name
    assert ls._active_log_script.get() is None  # 结束后已释放


def test_job_async_loop_gets_fresh_db_session(monkeypatch):
    """job 内部 asyncio.run 必须用隔离连接池，不能沿用外层 ContextVar 注入的池。"""
    from web.backend.job_scripts import _base
    from zstock.data_management.db import connection as conn

    outer = object()
    outer_token = conn._pool_override.set(outer)
    seen = {}

    class _DummySession:
        async def __aenter__(self):
            self.token = conn._pool_override.set("inner-pool")
            return self

        async def __aexit__(self, *args):
            conn._pool_override.reset(self.token)
            return False

    monkeypatch.setattr(conn, "isolated_storage_session", lambda **k: _DummySession())

    async def _coro():
        seen["inside"] = conn._pool_override.get()
        return 42

    try:
        assert _base.run_async_with_isolated_db(_coro) == 42
        assert conn._pool_override.get() is outer  # 外层上下文不受影响
    finally:
        conn._pool_override.reset(outer_token)

    assert seen["inside"] == "inner-pool"


@pytest.mark.asyncio
async def test_isolated_jobs_allow_two_concurrent(monkeypatch):
    """隔离重任务最多 2 个并发，第 3 个保持 queued 直到有名额释放。"""
    from web.backend import job_store as js

    class _DummySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(
        "zstock.data_management.db.connection.isolated_storage_session",
        lambda *a, **k: _DummySession(),
    )

    async def _no_persist(job):
        return None

    monkeypatch.setattr(js.JobStore, "_persist", staticmethod(_no_persist))
    monkeypatch.setattr(js, "_isolated_slots", threading.BoundedSemaphore(2))

    store = js.JobStore()
    started = [threading.Event() for _ in range(3)]
    done = [threading.Event() for _ in range(3)]
    release = threading.Event()

    def _factory(i):
        async def _coro(job):
            started[i].set()
            while not release.is_set():
                await asyncio.sleep(0.01)
            done[i].set()
            return i
        return _coro

    jobs = [
        await store.run(f"scheduler:test/{i}", _factory(i), isolated=True)
        for i in range(3)
    ]

    assert await asyncio.to_thread(started[0].wait, 2)
    assert await asyncio.to_thread(started[1].wait, 2)
    assert not started[2].is_set()
    assert jobs[0].status == "running"
    assert jobs[1].status == "running"
    assert jobs[2].status == "queued"

    release.set()
    assert await asyncio.to_thread(done[2].wait, 2)
    for _ in range(50):
        if all(j.status == "ok" for j in jobs):
            break
        await asyncio.sleep(0.02)
    assert [j.status for j in jobs] == ["ok", "ok", "ok"]


# ---------- 定时触发的执行记录（各常驻任务统一落 zstock_jobs） ----------
SCHEDULER_JOB_KINDS = {
    "premarket": "scheduler:premarket",
    "intraday": "scheduler:trading/intraday",
    "postmarket": "scheduler:trading/postmarket",
    "nightly": "scheduler:nightly",
}


def test_all_schedulers_have_job_kind():
    """4 个常驻调度的 kind 与路由「立即跑」及前端 JOB_LABEL 一致（早盘/午盘/盘尾并入 intraday）。"""
    from web.backend.job_scripts import ALL_SCHEDULERS

    assert {k: s.job_kind for k, s in ALL_SCHEDULERS.items()} == SCHEDULER_JOB_KINDS


@pytest.mark.asyncio
async def test_job_store_run_wait_returns_finished_job(monkeypatch):
    """wait=True 返回时执行体已收口（定时循环靠它避免 next_run 重复触发）。"""
    from web.backend.job_store import JobStore

    store = JobStore()
    seen = []

    async def _coro(job):
        seen.append("run")
        return {"v": 1}

    async def _no_persist(job):
        return None

    monkeypatch.setattr(store, "_persist", staticmethod(_no_persist))
    job = await store.run("scheduler:test", _coro, message="定时触发测试", wait=True)
    assert seen == ["run"]
    assert job.status == "ok"
    assert job.result == {"v": 1}
    assert job.finished_at


def _make_test_scheduler(tmp_path, *, key="premarket", cn_name="8:00盘前体检任务"):
    from web.backend.job_scripts._base import JobScheduler

    return JobScheduler(
        key=key, task_name="ZStockTest", cn_name=cn_name,
        hour=8, minute=0, log_name="test_scheduled",
        executor=lambda: {"status": "ok"},
        state_path=tmp_path / "scheduler_state.json",
    )


@pytest.mark.asyncio
async def test_scheduled_trigger_creates_job_record(monkeypatch, tmp_path):
    """定时到点会在 zstock_jobs 留一条记录，含结果/日志/触发来源。"""
    from web.backend.job_store import JobStore, job_store

    class _DummySession:
        async def __aenter__(self):
            entered.append(True)
            return self

        async def __aexit__(self, *args):
            return False

    entered = []
    async def _no_persist(job):
        return None

    async def _no_prune(kind, keep=None):
        return None

    monkeypatch.setattr(
        "zstock.data_management.db.connection.isolated_storage_session",
        lambda *a, **k: _DummySession(),
    )
    monkeypatch.setattr(JobStore, "_persist", staticmethod(_no_persist))
    monkeypatch.setattr(job_store, "_persist", _no_persist)
    monkeypatch.setattr(job_store, "_prune_scheduled", _no_prune)
    sched = _make_test_scheduler(tmp_path)
    calls = []

    async def _fake_execute(*, claimed=False):
        calls.append(claimed)
        sched.last_status = "ok"
        sched.last_message = "完成 risk_level=medium pushed=True"
        sched.last_run = "2026-12-17 08:00:13"

    monkeypatch.setattr(sched, "_execute", _fake_execute)
    before = set(job_store._jobs)
    try:
        await sched._execute_scheduled()
        new_ids = set(job_store._jobs) - before
        assert len(new_ids) == 1
        job = job_store._jobs[new_ids.pop()]
        assert job.kind == "scheduler:premarket"
        assert job.message == "定时触发8:00盘前体检任务"
        assert job.params == {"trigger": "scheduled", "scheduled_at": sched.next_run}
        assert job.status == "ok"
        assert job.finished_at
        assert job.result["trigger"] == "scheduled"
        assert job.result["last_status"] == "ok"
        assert job.result["status"]["last_status"] == "ok"
        # 与「立即跑」同一条路径：claimed=True（claim 已占位）+ 隔离会话执行。
        assert calls == [True]
        assert entered == [True]
        assert any("开始（定时触发）" in ln for ln in job.logs)
        assert any("结束 last_status=ok" in ln for ln in job.logs)
        # 结束后占位释放，不影响下一拍/手动触发。
        assert sched.running is False
        assert sched._claim_pending is False
    finally:
        for jid in set(job_store._jobs) - before:
            job_store._jobs.pop(jid, None)


@pytest.mark.asyncio
async def test_scheduled_trigger_marks_error(monkeypatch, tmp_path):
    """执行体失败时记录为 error，message 用 last_message，不留假 ok。"""
    from web.backend.job_store import JobStore, job_store

    class _DummySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    async def _no_persist(job):
        return None

    async def _no_prune(kind, keep=None):
        return None

    monkeypatch.setattr(
        "zstock.data_management.db.connection.isolated_storage_session",
        lambda *a, **k: _DummySession(),
    )
    monkeypatch.setattr(JobStore, "_persist", staticmethod(_no_persist))
    monkeypatch.setattr(job_store, "_persist", _no_persist)
    monkeypatch.setattr(job_store, "_prune_scheduled", _no_prune)
    sched = _make_test_scheduler(tmp_path)

    async def _fake_execute(*, claimed=False):
        sched.last_status = "error"
        sched.last_message = "AI分析不可用（降级）: quota exhausted"

    monkeypatch.setattr(sched, "_execute", _fake_execute)
    before = set(job_store._jobs)
    try:
        await sched._execute_scheduled()
        job = job_store._jobs[(set(job_store._jobs) - before).pop()]
        assert job.status == "error"
        assert job.message == "AI分析不可用（降级）: quota exhausted"
        assert job.finished_at
        assert sched.running is False
        assert sched._claim_pending is False
    finally:
        for jid in set(job_store._jobs) - before:
            job_store._jobs.pop(jid, None)


@pytest.mark.asyncio
async def test_loop_uses_scheduled_record(monkeypatch, tmp_path):
    """_loop 到点走 _execute_scheduled，而不是裸 _execute。"""
    from datetime import datetime as dt, timedelta

    sched = _make_test_scheduler(tmp_path)
    monkeypatch.setattr(sched, "next_run", (dt.now() - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"))
    calls = []

    async def _fake_scheduled():
        calls.append(1)

    async def _fake_execute():
        raise AssertionError("不应直接调用 _execute")

    monkeypatch.setattr(sched, "_execute_scheduled", _fake_scheduled)
    monkeypatch.setattr(sched, "_execute", _fake_execute)
    task = asyncio.create_task(sched._loop())
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert calls == [1]


@pytest.mark.asyncio
async def test_prune_scheduled_jobs_keeps_recent(monkeypatch):
    """定时记录按 kind 只保留最近 N 条，库里和内存字典一起清。"""
    from test.store_fakes import FakeJobStore
    from web.backend.job_store import JobStore

    fake = FakeJobStore().install(monkeypatch)
    store = JobStore()
    for i in range(5):
        jid = f"id{i}"
        fake.jobs[jid] = {
            "id": jid, "kind": "scheduler:trading/intraday", "status": "ok",
            "created_at": f"2026-12-18T0{i}:00:00+00:00",
            "params": {"trigger": "scheduled"},
        }
        job = store.create("scheduler:trading/intraday", params={"trigger": "scheduled"})
        store._jobs.pop(job.id, None)  # 换成与内存仓储对齐的固定 id
        job.id = jid
        store._jobs[jid] = job

    await store._prune_scheduled("scheduler:trading/intraday", keep=2)
    # created_at 倒序：id4 id3 保留，id2 id1 id0 被裁
    assert fake.deleted_batches == [["id2", "id1", "id0"]]
    assert set(fake.jobs) == {"id3", "id4"}
    assert set(store._jobs) == {"id3", "id4"}


# ---------- 9:30 首拍核对 9:15 委托是否进柜台 ----------
def _intraday_0930_stub(monkeypatch, *, check_result, positions=None):
    intraday = _load("intraday_0930")
    from web.backend.job_scripts.intraday_0930 import _IntradayDayGuards

    monkeypatch.setattr(intraday, "_intraday_book", None)
    monkeypatch.setattr(intraday, "_intraday_book_day", "")
    monkeypatch.setattr(intraday, "_guards", _IntradayDayGuards())
    monkeypatch.setattr(intraday, "_load_guard_state", lambda day: None)
    monkeypatch.setattr(intraday, "_save_guard_state", lambda day: None)
    monkeypatch.setattr(intraday, "_load_env", lambda: None)
    monkeypatch.setattr(
        intraday, "load_shadow_for_calendar_day",
        lambda day, **kw: ({"trade_date": day, "holdings": [{"code": "600000", "weight": 1.0}]}, None),
    )
    ex = FakeExecutor(
        positions=positions or [{"code": "600000", "volume": 1000,
                                 "can_use_volume": 1000, "cost_price": 10.0}],
        prices={"600000": 12.0},
    )
    monkeypatch.setattr(intraday, "_new_executor", lambda: ex)
    calls = []

    async def _check(executor, day):
        calls.append(day)
        return dict(check_result)

    monkeypatch.setattr(intraday, "check_morning_orders_reached_broker", _check)
    buy_calls: list = []

    async def _buy_fill(executor, day, now=None):
        buy_calls.append(day)
        return {
            "status": "skipped",
            "pending_buys": 0,
            "submitted": 0,
            "reused": 0,
            "failed": 0,
            "error": "无待补",
        }

    monkeypatch.setattr(intraday, "submit_deferred_morning_buys", _buy_fill)
    return intraday, calls, buy_calls


def test_morning_deferred_buys_filters_created_parents():
    from web.backend.job_scripts import morning_deferred_buys as mdb

    docs = [
        {
            "order_id": "20261217-511260-B",
            "status": "created",
            "direction": "buy",
            "stock_code": "511260",
            "volume": 100,
        },
        {
            "order_id": "20261217-511090-S",
            "status": "created",
            "direction": "sell",
            "stock_code": "511090",
            "volume": 100,
        },
        {
            "order_id": "20261217-511260-B_B0",
            "status": "created",
            "direction": "buy",
            "stock_code": "511260",
            "volume": 20,
        },
        {
            "order_id": "INTRADAY-2026-12-17-0001-600000",
            "status": "created",
            "direction": "sell",
            "stock_code": "600000",
            "volume": 100,
        },
    ]
    pending = mdb.list_pending_morning_buy_orders(docs, "2026-12-17")
    assert len(pending) == 1
    assert pending[0]["order_id"] == "20261217-511260-B"


def test_deferred_buy_resubmit_window():
    """补发窗口 09:25~11:30（9:25 首批预埋、9:30 第二批）；窗口结束判定用于终局告警。"""
    from datetime import datetime
    from web.backend.job_scripts.morning_deferred_buys import (
        in_preopen_batch, in_resubmit_window, resubmit_window_ended,
    )

    assert in_resubmit_window(datetime(2026, 12, 17, 9, 25))
    assert in_resubmit_window(datetime(2026, 12, 17, 9, 30))
    assert in_resubmit_window(datetime(2026, 12, 17, 10, 3))
    assert not in_resubmit_window(datetime(2026, 12, 17, 9, 24))
    assert not in_resubmit_window(datetime(2026, 12, 17, 11, 30))
    # 9:25~9:30 静默期首批，不含 9:30
    assert in_preopen_batch(datetime(2026, 12, 17, 9, 25))
    assert in_preopen_batch(datetime(2026, 12, 17, 9, 29))
    assert not in_preopen_batch(datetime(2026, 12, 17, 9, 30))
    assert resubmit_window_ended(datetime(2026, 12, 17, 11, 30))
    assert not resubmit_window_ended(datetime(2026, 12, 17, 11, 29))


def test_deferred_buy_sort_by_weight_desc():
    """现金只够部分时按影子账权重从大到小报单；无权重退化按金额。"""
    from web.backend.job_scripts.morning_deferred_buys import sort_pending_by_weight

    docs = [
        {"stock_code": "511090", "volume": 100, "price": 100.0},  # 权重 0.2
        {"stock_code": "511260", "volume": 100, "price": 100.0},  # 权重 0.5
        {"stock_code": "600000", "volume": 100, "price": 100.0},  # 无权重，金额 10000
    ]
    weights = {"511090": 0.2, "511260": 0.5}
    ordered = sort_pending_by_weight(docs, weights)
    assert [d["stock_code"] for d in ordered] == ["511260", "511090", "600000"]


def test_deferred_buy_exhausted_hard_failures():
    """硬失败累计达上限即停止重试。"""
    from web.backend.job_scripts.morning_deferred_buys import exhausted_hard_failures

    doc = {"status": "failed", "xt_order_id": None, "deferred_attempts": 3}
    assert exhausted_hard_failures(doc)
    assert not exhausted_hard_failures({**doc, "deferred_attempts": 2})
    # 有柜台单号的不算硬失败
    assert not exhausted_hard_failures({**doc, "xt_order_id": "xt-1"})


@pytest.mark.asyncio
async def test_deferred_buy_window_end_alerts_and_stops(monkeypatch):
    """窗口结束后仍 created 的买单：明确告警并标记 unresolved，不再提交。"""
    from datetime import datetime
    from web.backend.job_scripts import morning_deferred_buys as mdb

    class Exec:
        async def query_all_orders(self):
            return [{
                "order_id": "20261217-511260-B", "status": "created",
                "direction": "buy", "stock_code": "511260", "volume": 100,
            }]

    sent = []
    async def _fake_alert(text):
        sent.append(text)
        return True

    import zstock.monitor_management.alerts as alerts
    monkeypatch.setattr(mdb, "_alert_resubmit_issue", _fake_alert)
    out = await mdb.submit_deferred_morning_buys(
        Exec(), "2026-12-17", now=datetime(2026, 12, 17, 11, 35)
    )
    assert out["status"] == "unresolved"
    assert out["in_window"] is False
    assert out["order_ids"] == ["20261217-511260-B"]
    assert len(sent) == 1 and "未了结" in sent[0]


@pytest.mark.asyncio
async def test_morning_deferred_buys_submit_uses_twap(monkeypatch):
    from web.backend.job_scripts.morning_deferred_buys import submit_deferred_morning_buys

    class Exec:
        async def query_all_orders(self):
            return [
                {
                    "order_id": "20261217-511260-B",
                    "status": "created",
                    "direction": "buy",
                    "stock_code": "511260",
                    "volume": 100,
                    "price_type": "limit",
                    "price": 100.0,
                }
            ]

    calls = []

    class FakeStrategy:
        def __init__(self, **kw):
            calls.append(kw)

        async def execute_with_strategy(self, orders, executor, strategy=None):
            calls.append((len(orders), strategy))
            return {"submitted": 1, "reused": 0, "deferred": 0, "failed": 0}

    monkeypatch.setattr(
        "zstock.order_management.timing.ExecutionStrategy",
        FakeStrategy,
    )
    out = await submit_deferred_morning_buys(Exec(), "2026-12-17")
    assert out["status"] == "ok" and out["pending_buys"] == 1 and out["submitted"] == 1


# ---------- 补发买单模块分支覆盖（整链路覆盖率补强） ----------
from test.store_fakes import FakeOrderStore


class _FakeDBForDeferred(FakeOrderStore):
    """补发买单用例的内存订单库（仓储语义 FakeOrderStore）。

    构造参数 ``{order_id: 文档字段}``；通过 ``.install(monkeypatch)`` 挂到
    ``zstock.data_management.stores.order_store`` 上，记录 ``update_calls``。
    """

    def __init__(self, docs=None):
        super().__init__()
        for oid, doc in (docs or {}).items():
            body = dict(doc or {})
            body.setdefault("order_id", oid)
            self.orders[str(oid)] = body


class _FakeExecForDeferred:
    def __init__(self, db=None, orders=None, orders_error=None, db_error=None):
        self._db_obj = db or _FakeDBForDeferred()
        self._orders = orders or []
        self._orders_error = orders_error
        self._db_error = db_error

    def _db(self):
        if self._db_error:
            raise self._db_error
        return self._db_obj

    async def query_all_orders(self):
        if self._orders_error:
            raise self._orders_error
        return self._orders


def test_deferred_buy_pure_helpers_edges():
    from web.backend.job_scripts import morning_deferred_buys as mdb

    # 非当天前缀 → False
    assert mdb.is_morning_rebalance_order_id("20261218-600000-B", "2026-12-17") is False
    # now=None 的三个窗口判定分支
    assert mdb.in_resubmit_window(None) is False
    assert mdb.in_preopen_batch(None) is False
    assert mdb.resubmit_window_ended(None) is False
    # 金额转换异常 → 0.0
    assert mdb._order_cost({"volume": "bad", "price": "bad"}) == 0.0
    # 次数转换异常 → 不算硬失败
    assert mdb.exhausted_hard_failures(
        {"status": "failed", "xt_order_id": None, "deferred_attempts": "bad"}
    ) is False
    # list_pending：非 dict / 状态不可补发 / 非 created 带柜台单号 → 全过滤
    docs = [
        "not-a-dict",
        {"order_id": "20261217-600000-B", "status": "pending", "direction": "buy"},
        {"order_id": "20261217-511260-B", "status": "cancel_failed",
         "xt_order_id": "xt-1", "direction": "buy"},
        {"order_id": "20261217-511090-B", "status": "created", "direction": "buy"},
    ]
    pending = mdb.list_pending_morning_buy_orders(docs, "2026-12-17")
    assert [d["order_id"] for d in pending] == ["20261217-511090-B"]


def test_deferred_buy_load_weights_branches(monkeypatch):
    from web.backend.job_scripts import morning_deferred_buys as mdb
    import web.backend.job_scripts._base as base

    monkeypatch.setattr(base, "load_shadow_for_calendar_day", lambda day: ({}, "缺失"))
    assert mdb.load_shadow_weights("2026-12-17") == {}
    monkeypatch.setattr(
        base, "load_shadow_for_calendar_day",
        lambda day: ({"holdings": [{"code": "600000", "weight": "bad"}]}, None),
    )
    assert mdb.load_shadow_weights("2026-12-17") == {}

    def _boom(day):
        raise RuntimeError("db down")

    monkeypatch.setattr(base, "load_shadow_for_calendar_day", _boom)
    assert mdb.load_shadow_weights("2026-12-17") == {}


@pytest.mark.asyncio
async def test_deferred_buy_reset_and_bump_db_paths(monkeypatch):
    from web.backend.job_scripts import morning_deferred_buys as mdb
    from zstock.data_management.stores import order_store

    # reset：空 oid / 读库异常 / 文档不存在
    assert await mdb.reset_deferred_buy_for_resubmit(_FakeExecForDeferred(), "") is False
    db = _FakeDBForDeferred().install(monkeypatch)

    async def _read_boom(oid):
        raise RuntimeError("no db")

    monkeypatch.setattr(order_store, "get_order", _read_boom)
    assert await mdb.reset_deferred_buy_for_resubmit(_FakeExecForDeferred(), "oid") is False
    monkeypatch.setattr(order_store, "get_order", db.get_order)
    assert await mdb.reset_deferred_buy_for_resubmit(_FakeExecForDeferred(), "oid") is False

    # reset：已 created / 状态不可重置 / 正常重置
    db.orders["oid"] = {"order_id": "oid", "status": "created"}
    assert await mdb.reset_deferred_buy_for_resubmit(_FakeExecForDeferred(), "oid") is True
    db.orders["oid"] = {"order_id": "oid", "status": "filled"}
    assert await mdb.reset_deferred_buy_for_resubmit(_FakeExecForDeferred(), "oid") is False
    db.orders["oid"] = {"order_id": "oid", "status": "failed", "xt_order_id": "xt-1",
                        "claimed_at": "x"}
    assert await mdb.reset_deferred_buy_for_resubmit(_FakeExecForDeferred(), "oid") is True
    patch = db.update_calls[-1][2]
    assert patch["status"] == "created" and patch["xt_order_id"] is None
    assert db.orders["oid"]["status"] == "created"

    # bump：空 oid / 文档不存在 / 次数转换异常 / 硬失败各自独立 +1 / 读库异常
    db.orders.clear()
    await mdb._bump_deferred_attempt(_FakeExecForDeferred(), "")
    await mdb._bump_deferred_attempt(_FakeExecForDeferred(), "oid")
    db.orders["oid"] = {"order_id": "oid", "deferred_attempts": "bad"}
    await mdb._bump_deferred_attempt(_FakeExecForDeferred(), "oid", failed=True)
    patch = db.update_calls[-1][2]
    assert patch["deferred_attempts"] == 1
    assert patch["last_hard_failure"] == 1
    await mdb._bump_deferred_attempt(_FakeExecForDeferred(), "oid", failed=True)
    patch2 = db.update_calls[-1][2]
    assert patch2["deferred_attempts"] == 2 and patch2["last_hard_failure"] == 2
    monkeypatch.setattr(order_store, "get_order", _read_boom)
    await mdb._bump_deferred_attempt(_FakeExecForDeferred(), "oid")


@pytest.mark.asyncio
async def test_deferred_buy_alert_failure_is_nonfatal(monkeypatch):
    from web.backend.job_scripts import morning_deferred_buys as mdb
    import zstock.monitor_management.alerts as alerts

    async def _boom(content):
        raise RuntimeError("wecom down")

    monkeypatch.setattr(alerts, "send_alert_async", _boom)
    await mdb._alert_resubmit_issue("test")  # 告警失败不影响主流程


@pytest.mark.asyncio
async def test_deferred_buy_query_all_orders_error(monkeypatch):
    from web.backend.job_scripts import morning_deferred_buys as mdb

    ex = _FakeExecForDeferred(orders_error=RuntimeError("订单表不可读"))
    out = await mdb.submit_deferred_morning_buys(ex, "2026-12-17")
    assert out["status"] == "error" and "读取本地订单失败" in out["error"]
    assert out["submitted"] == 0


@pytest.mark.asyncio
async def test_deferred_buy_window_skips_and_no_pending(monkeypatch):
    from datetime import datetime
    from web.backend.job_scripts import morning_deferred_buys as mdb

    # 窗口外（9:20，未到 11:30）→ skipped
    out = await mdb.submit_deferred_morning_buys(
        _FakeExecForDeferred(), "2026-12-17", now=datetime(2026, 12, 17, 9, 20)
    )
    assert out["status"] == "skipped" and "不在" in out["error"]
    # 窗口内但无待补单 → skipped
    out = await mdb.submit_deferred_morning_buys(
        _FakeExecForDeferred(), "2026-12-17", now=datetime(2026, 12, 17, 10, 0)
    )
    assert out["status"] == "skipped" and "无" in out["error"]


@pytest.mark.asyncio
async def test_deferred_buy_exhausted_branches(monkeypatch):
    from datetime import datetime
    from web.backend.job_scripts import morning_deferred_buys as mdb

    sent = []

    async def _alert(text):
        sent.append(text)

    monkeypatch.setattr(mdb, "_alert_resubmit_issue", _alert)
    mdb._hard_failure_alert_day = ""
    hard = {"order_id": "20261217-600000-B", "status": "failed", "xt_order_id": None,
            "deferred_attempts": 3, "direction": "buy", "stock_code": "600000", "volume": 100}
    # 全部硬失败达上限 → unresolved + 每日一次告警
    out = await mdb.submit_deferred_morning_buys(
        _FakeExecForDeferred(orders=[hard]), "2026-12-17", now=datetime(2026, 12, 17, 10, 0)
    )
    assert out["status"] == "unresolved"
    assert out["exhausted_order_ids"] == ["20261217-600000-B"]
    assert len(sent) == 1 and "硬失败" in sent[0]
    # 同一天第二次不再告警
    await mdb.submit_deferred_morning_buys(
        _FakeExecForDeferred(orders=[hard]), "2026-12-17", now=datetime(2026, 12, 17, 10, 1)
    )
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_deferred_buy_execution_branches(monkeypatch):
    from datetime import datetime
    from web.backend.job_scripts import morning_deferred_buys as mdb
    import web.backend.job_scripts._base as base

    pending = [{"order_id": "20261217-600000-B", "status": "created", "direction": "buy",
                "stock_code": "600000", "volume": 100, "price": 10.0}]

    class Strategy:
        def __init__(self, report, raises=None):
            self.report = report
            self.raises = raises

        async def execute_with_strategy(self, orders, executor, strategy=None):
            if self.raises:
                raise self.raises
            return self.report

    def _use(report=None, raises=None):
        monkeypatch.setattr(
            base, "execution_strategy_for_shadow_live",
            lambda **kw: Strategy(report if report is not None else {}, raises),
        )

    # 执行抛异常 → error
    _use(raises=RuntimeError("strategy boom"))
    out = await mdb.submit_deferred_morning_buys(
        _FakeExecForDeferred(orders=pending), "2026-12-17", now=datetime(2026, 12, 17, 10, 0)
    )
    assert out["status"] == "error" and "补发执行失败" in out["error"]

    # 非 created 候选先 reset（文档不存在 → error 但不阻断）→ 仍正常提交
    stale = [{**pending[0], "status": "failed"}]
    _use(report={"submitted": 1})
    out = await mdb.submit_deferred_morning_buys(
        _FakeExecForDeferred(orders=stale), "2026-12-17", now=datetime(2026, 12, 17, 10, 0)
    )
    assert out["status"] == "ok" and out["submitted"] == 1

    # failed>0 → error（无成功）；failure_details 含 code → 累计次数（硬失败措辞）
    _use(report={"submitted": 0, "reused": 0, "deferred": 0, "failed": 1,
                 "failure_details": ["600000 未提交/拒绝"]})
    db = _FakeDBForDeferred(
        {"20261217-600000-B": {"deferred_attempts": 0}}
    ).install(monkeypatch)
    out = await mdb.submit_deferred_morning_buys(
        _FakeExecForDeferred(db, orders=pending), "2026-12-17",
        now=datetime(2026, 12, 17, 10, 0),
    )
    assert out["status"] == "error" and out["failed"] == 1
    assert db.update_calls[-1][2].get("last_hard_failure") == 1

    # deferred>0 → partial
    _use(report={"submitted": 0, "reused": 0, "deferred": 2, "failed": 0})
    out = await mdb.submit_deferred_morning_buys(
        _FakeExecForDeferred(orders=pending), "2026-12-17", now=datetime(2026, 12, 17, 10, 0)
    )
    assert out["status"] == "partial" and out["deferred"] == 2


@pytest.mark.asyncio
async def test_intraday_first_tick_checks_morning_orders_and_alerts_once(monkeypatch):
    """9:30 首拍核对；缺口告警走 alert_session 聚合成一条，当天只做一次。"""
    from zstock.monitor_management import alerts

    check = {"status": "ok", "trade_date": "2026-12-17", "morning_orders": 2,
             "broker_orders": 0, "landed": [], "attempts": 3,
             "missing": ["20261217-601939-S", "20261217-512800-S"], "error": None}
    intraday, calls, buy_calls = _intraday_0930_stub(monkeypatch, check_result=check)
    sent = []

    async def _fake_send(content):
        sent.append(content)
        return True

    monkeypatch.setattr(alerts, "_send", _fake_send)
    async with alerts.alert_session("9:30盘中任务 (intraday)"):
        r1 = await intraday._run_async(now=datetime(2026, 12, 17, 9, 30, 5))
        await alerts.flush_current()
        # 同一天 9:31 下一拍不再核对、不再告警
        r2 = await intraday._run_async(now=datetime(2026, 12, 17, 9, 31, 5))
        await alerts.flush_current()

    # 9:15 委托未进柜台属于业务失败，顶层状态必须体现 error（子结果保留缺失单号）
    assert r1["status"] == "error" and "委托未进柜台" in r1["error"]
    assert r2["status"] == "ok"
    assert r1["morning_broker_check"]["missing"] == check["missing"]
    assert r2["morning_broker_check"] is None
    assert calls == ["2026-12-17"]
    assert buy_calls == ["2026-12-17"]
    assert intraday._guards.morning_check_day == "2026-12-17"
    assert intraday._guards.morning_buy_complete_day == "2026-12-17"
    assert r1["morning_deferred_buys"]["status"] == "skipped"
    assert len(sent) == 1
    assert "9:15 委托未进柜台" in sent[0]
    assert "20261217-601939-S" in sent[0]


@pytest.mark.asyncio
async def test_intraday_check_catches_up_after_window_and_runs_once(monkeypatch):
    """2026-12-21 修复：9:30~9:36 窗口错过（重启/停摆）后，10:03 首次能跑也要补做
    一次 9:15 委托进柜台核对；完成后当天后续拍不再重复核对。"""
    intraday, calls, _buy = _intraday_0930_stub(
        monkeypatch, check_result={"status": "ok", "missing": []}
    )
    await intraday._run_async(now=datetime(2026, 12, 17, 10, 3, 0))
    assert calls == ["2026-12-17"]  # 窗口外补做
    assert intraday._guards.morning_check_day == "2026-12-17"
    assert _buy == ["2026-12-17"]  # 补发窗口内仍正常补发
    await intraday._run_async(now=datetime(2026, 12, 17, 10, 4, 0))
    assert calls == ["2026-12-17"]  # 每天只做一次


@pytest.mark.asyncio
async def test_intraday_check_error_alerts_and_retries_next_tick(monkeypatch):
    """核对失败（桥不可用）收敛成告警，且不打「当天已完成」标记，下一拍可重试。"""
    from zstock.monitor_management import alerts

    check = {"status": "error", "missing": [], "error": "查询券商委托失败: 连接断开"}
    intraday, calls, buy_calls = _intraday_0930_stub(monkeypatch, check_result=check)
    sent = []

    async def _fake_send(content):
        sent.append(content)
        return True

    monkeypatch.setattr(alerts, "_send", _fake_send)
    async with alerts.alert_session("9:30盘中任务 (intraday)"):
        r1 = await intraday._run_async(now=datetime(2026, 12, 17, 9, 30, 5))
        await alerts.flush_current()
    # 核对失败仍继续执行浮盈保护，但顶层状态必须透传为 error（不能显示 ok）
    assert r1["status"] == "error" and "9:30 委托进柜台核对失败" in r1["error"]
    assert intraday._guards.morning_check_day == ""
    assert calls == ["2026-12-17"]
    assert buy_calls == ["2026-12-17"]
    assert len(sent) == 1 and "9:15 委托核对失败" in sent[0]


# ---------- 午盘/盘尾：提交统计、单号续号、撤单在途分离 ----------
def test_rows_from_docs_separates_cancel_flow():
    """pending_cancel / cancel_failed 不再当可撤挂委托，单独回传计数。"""
    base = _load("_base")
    today = datetime.now().strftime("%Y-%m-%d")
    docs = [
        {"order_id": "P1", "code": "600000", "status": "pending",
         "volume": 100, "submitted_at": f"{today}T01:00:00+00:00"},
        {"order_id": "P2", "code": "600001", "status": "partial",
         "volume": 100, "submitted_at": f"{today}T01:00:00+00:00"},
        {"order_id": "C1", "code": "600002", "status": "pending_cancel",
         "volume": 100, "submitted_at": f"{today}T01:00:00+00:00"},
        {"order_id": "C2", "code": "600003", "status": "cancel_failed",
         "volume": 100, "submitted_at": f"{today}T01:00:00+00:00"},
        {"order_id": "C3", "code": "600004", "status": "cancelled",
         "volume": 100, "submitted_at": f"{today}T01:00:00+00:00"},
    ]
    stats = {}
    skipped_rows = []
    rows = base._rows_from_docs(docs, stats=stats, skipped_rows=skipped_rows)
    assert {r["order_id"] for r in rows} == {"P1", "P2"}
    assert stats == {"pending_cancel": 1, "cancel_failed": 1}
    assert {r["order_id"] for r in skipped_rows} == {"C1", "C2"}
    assert {r["status"] for r in skipped_rows} == {"pending_cancel", "cancel_failed"}
    assert "xt_order_id" in skipped_rows[0] and "submitted_at" in skipped_rows[0]
    # 不传 stats/skipped_rows 时行为兼容旧调用方
    assert len(base._rows_from_docs(docs)) == 2


def test_classify_submit_three_states(monkeypatch):
    """复用已有桥序号不能算新提交。"""
    base = _load("_base")
    from zstock.order_management import broker

    monkeypatch.setattr(broker, "last_submit_was_reused", lambda: False)
    assert base.classify_submit(123) == "submitted"
    assert base.classify_submit(None) == "failed"
    monkeypatch.setattr(broker, "last_submit_was_reused", lambda: True)
    assert base.classify_submit(-1) == "reused"


def test_next_noon_seq_continues_from_existing_ids():
    noon = _load("noon_1400")
    day = datetime.now().strftime("%Y-%m-%d")
    docs = [
        {"order_id": f"NOON-{day}-0001-600000"},
        {"order_id": f"NOON-{day}-0040-600001"},
        {"order_id": "INTRADAY-anything-9999"},
        {"order_id": f"NOON-2020-01-01-9999-600002"},
    ]
    assert noon._next_noon_seq(docs, day) == 41
    assert noon._next_noon_seq([], day) == 1


@pytest.mark.asyncio
async def test_noon_resubmit_ids_continue_and_count_reused(monkeypatch):
    """库里已有 0001~0040 时本轮从 0041 起；复用不再虚报 resubmitted。"""
    noon = _load("noon_1400")
    today = datetime.now().strftime("%Y-%m-%d")
    orders = [
        {"order_id": f"NOON-{today}-0040-600000", "code": "600000",
         "direction": "buy", "volume": 100, "filled_volume": 0,
         "status": "pending", "submitted_at": f"{today}T01:00:00+00:00"},
        {"order_id": "A1", "code": "600111", "direction": "buy",
         "volume": 200, "filled_volume": 0, "status": "pending",
         "submitted_at": f"{today}T01:00:00+00:00"},
    ]
    ex = FakeExecutor(orders=orders, prices={"600000": 10.0, "600111": 20.0},
                      submit_reused=True)
    monkeypatch.setattr(noon, "_new_executor", lambda: ex)
    monkeypatch.setattr(noon, "_load_env", lambda: None)

    result = await noon._run_async()
    assert result["status"] == "ok"
    assert result["resubmitted"] == 0
    assert result["resubmitted_reused"] == 2
    assert [o.order_id for o in ex.submitted] == [
        f"NOON-{today}-0041-600000", f"NOON-{today}-0042-600111",
    ]


@pytest.mark.asyncio
async def test_noon_resubmit_direct_branch_coverage(monkeypatch):
    """直接测 run_noon_resubmit_async 的分支：poll 异常/cancel 失败/缺现价/提交失败/
    get_quote_map 分支/外层异常。注入 executor，绕开 CLI 包装。"""
    from web.backend.job_scripts import noon_resubmit as nr

    today = datetime.now().strftime("%Y-%m-%d")

    def _row(oid, code, *, status="pending"):
        return {"order_id": oid, "code": code, "direction": "buy", "side": "buy",
                "volume": 100, "filled_volume": 0, "status": status,
                "submitted_at": f"{today}T01:00:00+00:00"}

    # 1) poll 异常 → 记日志继续；cancel 失败 → 跳过重挂；缺现价 → resubmit_skipped
    ex = FakeExecutor(
        orders=[_row("R1", "600000"), _row("R2", "600111")],
        prices={"600000": 10.0},  # 600111 无现价
        poll_error=RuntimeError("poll down"), cancel_ok=False,
    )
    out = await nr.run_noon_resubmit_async(ex, write_report=False)
    assert out["status"] == "error" and "撤单失败" in (out["error"] or "")
    # R1 撤单失败；R2 缺现价→本轮不撤不挂（安全修复），不计入 cancel_failed
    assert out["cancel_failed"] == 1 and out["resubmit_skipped"] == 1
    assert out["resubmitted"] == 0
    assert ex.cancelled == ["R1"]  # R2 不应被撤
    assert "600000" not in [getattr(o, "stock_code", "") for o in ex.submitted]

    # 2) cancel 成功 + 缺现价 → no_quote 跳过（262-269）
    ex2 = FakeExecutor(orders=[_row("R3", "600000")], prices={})
    out2 = await nr.run_noon_resubmit_async(ex2, write_report=False)
    assert out2["status"] == "ok" and out2["resubmit_skipped"] == 1

    # 3) submit_order 抛异常 → 外层收口 error（337-340）
    ex3 = FakeExecutor(orders=[_row("R4", "600000")], prices={"600000": 10.0},
                       submit_error=RuntimeError("submit down"))
    out3 = await nr.run_noon_resubmit_async(ex3, write_report=False)
    assert out3["status"] == "error" and "submit down" in out3["error"]

    # 4) get_quote_map 存在且可调用 → 走 253 分支
    class QuoteExec(FakeExecutor):
        def get_quote_map(self, codes):
            return {c: {"lastPrice": 10.0, "highLimit": 11.0, "lowLimit": 9.0} for c in codes}

    ex4 = QuoteExec(orders=[_row("R5", "600000")])
    out4 = await nr.run_noon_resubmit_async(ex4, write_report=False)
    assert out4["status"] == "ok" and out4["resubmitted"] == 1


@pytest.mark.asyncio
async def test_noon_limit_price_sell_and_io_errors(monkeypatch):
    """_noon_limit_price sell 分支、报告 error 行/写异常、json 序列化异常兜底。"""
    from web.backend.job_scripts import noon_resubmit as nr

    # sell 分支（152）
    sell_px = nr._noon_limit_price("sell", 10.0)
    assert sell_px > 10.0
    buy_px = nr._noon_limit_price("buy", 10.0)
    assert buy_px < 10.0

    # 报告正文含 error 行（97）
    now = datetime(2026, 12, 17, 14, 0)
    text = nr._noon_report_text(now, {"status": "error", "error": "boom"}, [], {}, 1)
    assert "错误：boom" in text

    # _log_noon_details 的 json 序列化异常 → repr 兜底（77-78）
    class _UnJSON:
        def __str__(self):
            return "unjson"

    nr._log_noon_details([{"bad": _UnJSON()}])  # 不抛即可


@pytest.mark.asyncio
async def test_noon_skips_cancel_flow_rows(monkeypatch):
    """撤单在途/失败的单不重复撤、不重挂，只计入单独统计。"""
    noon = _load("noon_1400")
    today = datetime.now().strftime("%Y-%m-%d")
    orders = [
        {"order_id": "C1", "code": "600000", "status": "pending_cancel",
         "volume": 100, "submitted_at": f"{today}T01:00:00+00:00"},
        {"order_id": "C2", "code": "600001", "status": "cancel_failed",
         "volume": 100, "submitted_at": f"{today}T01:00:00+00:00"},
    ]
    ex = FakeExecutor(orders=orders, prices={"600000": 10.0})
    monkeypatch.setattr(noon, "_new_executor", lambda: ex)
    monkeypatch.setattr(noon, "_load_env", lambda: None)

    result = await noon._run_async()
    assert result["cancel_flow_skipped"] == 2
    assert result["cancelled"] == 0 and result["resubmitted"] == 0
    assert not ex.cancelled and not ex.submitted


@pytest.mark.asyncio
async def test_tail_reused_not_counted_as_new_buy(monkeypatch):
    """盘尾重跑命中幂等守卫时 status=ok，但不虚报 bond_volume。"""
    tail = _load("tail_1456")
    ex = FakeExecutor(orders=[], prices={"511090": 110.0}, cash=1100000.0,
                      submit_reused=True)
    monkeypatch.setattr(tail, "_new_executor", lambda: ex)
    monkeypatch.setattr(tail, "_load_env", lambda: None)

    result = await tail._run_async()
    assert result["status"] == "ok"
    assert result["bond_volume"] == 0
    assert len(ex.submitted) == 1


@pytest.mark.asyncio
async def test_noon_closeout_logs_every_order(monkeypatch, caplog):
    """收口不能只报数字：逐笔明细分类别打印，并落一份完整 JSON。"""
    noon = _load("noon_1400")
    today = datetime.now().strftime("%Y-%m-%d")
    orders = [
        {"order_id": "C1", "code": "600000", "status": "pending_cancel",
         "direction": "buy", "volume": 100, "filled_volume": 0,
         "xt_order_id": -7, "submitted_at": f"{today}T01:00:00+00:00"},
        {"order_id": "A1", "code": "600111", "status": "pending",
         "direction": "buy", "volume": 200, "filled_volume": 50,
         "price": 19.9, "xt_order_id": -12,
         "submitted_at": f"{today}T01:00:00+00:00"},
    ]
    ex = FakeExecutor(orders=orders, prices={"600111": 20.0})
    monkeypatch.setattr(noon, "_new_executor", lambda: ex)
    monkeypatch.setattr(noon, "_load_env", lambda: None)

    with caplog.at_level("INFO"):
        result = await noon._run_async()

    assert result["status"] == "ok"
    assert "午盘收口明细[撤单在途跳过] 1 笔" in caplog.text
    assert "order_id=C1" in caplog.text
    assert "午盘收口明细[撤单请求] 1 笔" in caplog.text
    assert "order_id=A1" in caplog.text
    assert "午盘收口明细[新挂] 1 笔" in caplog.text
    assert "午盘撤挂收口汇总" in caplog.text
    json_line = next(m for m in caplog.messages if "午盘收口明细JSON:" in m)
    payload = json.loads(json_line.split("午盘收口明细JSON: ", 1)[1])
    assert {d["action"] for d in payload} == {
        "cancel_flow_skipped", "cancel_requested", "resubmitted",
    }
    resub = next(d for d in payload if d["action"] == "resubmitted")
    assert resub["code"] == "600111" and resub["volume"] == 150
    assert resub["price"] and resub["last_price"] == 20.0
    assert resub["xt_order_id"] == 123


@pytest.mark.asyncio
async def test_tail_logs_cancel_details(monkeypatch, caplog):
    """盘尾同样把撤单在途/失败与逐笔撤单结果打出来。"""
    tail = _load("tail_1456")
    today = datetime.now().strftime("%Y-%m-%d")
    orders = [
        {"order_id": "C1", "code": "600000", "status": "cancel_failed",
         "volume": 100, "submitted_at": f"{today}T01:00:00+00:00"},
        {"order_id": "A1", "code": "600111", "status": "pending",
         "volume": 200, "submitted_at": f"{today}T01:00:00+00:00"},
    ]
    ex = FakeExecutor(orders=orders, prices={"511090": 110.0}, cash=100.0)
    monkeypatch.setattr(tail, "_new_executor", lambda: ex)
    monkeypatch.setattr(tail, "_load_env", lambda: None)

    with caplog.at_level("INFO"):
        result = await tail._run_async()

    assert result["cancel_flow_skipped"] == 1
    assert "盘尾撤单明细 #01 result=skip order_id=C1" in caplog.text
    assert "result=cancel_requested order_id=A1" in caplog.text


def test_trading_status_exposes_each_tasks_own_report(monkeypatch):
    """早盘不再挂 8:00 盘前报告；每个任务各挂自己最近一份报告。"""
    from web.backend.routers import jobs

    class FakeSched:
        log_name = "trading_morning"
        last_log_file = None

        def status(self):
            return {"enabled": True, "status": "Ready", "schedule": "09:15"}

    monkeypatch.setattr(jobs, "_trading_scheduler", lambda key: FakeSched())
    monkeypatch.setattr(jobs, "_tail_trading_logs", lambda *a, **k: [])
    monkeypatch.setattr(jobs, "_pick_trading_log_file", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "_latest_premarket_report", lambda: "# 盘前报告样例")
    monkeypatch.setattr(
        jobs, "_latest_task_report", lambda key: f"# {key} 最近一份报告"
    )

    expect = {
        "morning": "# morning 最近一份报告",
        "intraday": "# intraday 最近一份报告",
        "noon": "# noon 最近一份报告",
        "tail": "# tail 最近一份报告",
        "postmarket": "# postmarket 最近一份报告",
    }
    for key, text in expect.items():
        assert jobs._trading_status(key)["latest_report"] == text
    assert expect["morning"] != "# 盘前报告样例"  # 早盘不能再错挂盘前体检报告


@pytest.mark.asyncio
async def test_all_six_trading_plus_reports_use_same_report_reader(monkeypatch):
    """交易/任务状态接口走 _latest_task_report（含独立存档的 noon 报告 key）。"""
    from web.backend.routers import jobs

    seen: list = []
    monkeypatch.setattr(
        jobs, "_latest_task_report", lambda key: seen.append(key) or f"# {key} 报告"
    )
    monkeypatch.setattr(jobs, "_tail_logs", lambda *a, **k: [])
    monkeypatch.setattr(jobs, "_tail_premarket_logs", lambda *a, **k: [])
    monkeypatch.setattr(jobs, "_tail_trading_logs", lambda *a, **k: [])
    monkeypatch.setattr(jobs, "_pick_trading_log_file", lambda *a, **k: None)
    monkeypatch.setattr(jobs, "_pick_nightly_log_path", lambda: None)
    monkeypatch.setattr(jobs, "_pick_premarket_log_path", lambda: None)
    monkeypatch.setattr(jobs, "_trading_scheduler", lambda key: type(
        "FakeSched", (), {"log_name": "x", "last_log_file": None,
                          "status": lambda self: {}}
    )())
    monkeypatch.setattr(jobs, "_scheduler", lambda: type(
        "FakeSched", (), {"status": lambda self: {}}
    )())
    monkeypatch.setattr(jobs, "_premarket_scheduler", lambda: type(
        "FakeSched", (), {"status": lambda self: {}}
    )())

    assert (await jobs.nightly_status())["latest_report"] == "# nightly 报告"
    assert (await jobs.premarket_status())["latest_report"] == "# premarket 报告"
    for key in ("morning", "intraday", "tail", "postmarket"):
        assert jobs._trading_status(key)["latest_report"] == f"# {key} 报告"
    assert set(seen) == set(jobs._TASK_REPORT_KEYS) - {"noon"}


def test_latest_task_report_falls_back_to_legacy_sources(monkeypatch):
    """统一目录还没产出时，盘前/夜跑回退各自历史来源，其它任务返回空。"""
    from web.backend.routers import jobs

    monkeypatch.setattr(jobs, "_latest_premarket_report", lambda: "# 盘前体检")
    monkeypatch.setattr(jobs, "_latest_nightly_report", lambda: "── 夜跑日志 ──")
    assert jobs._latest_task_report("premarket") == "# 盘前体检"
    assert jobs._latest_task_report("nightly") == "── 夜跑日志 ──"
    assert jobs._latest_task_report("intraday") == ""


@pytest.mark.asyncio
async def test_morning_writes_own_report(monkeypatch, tmp_path):
    """早盘报告写的是早盘自己的收口（目标/提交/复用/调仓结果），不是盘前体检。"""
    from web.backend.routers import jobs

    morning = _load("morning_0927")
    base = _load("_base")

    class FakePipeline:
        def __init__(self, **kwargs):
            pass

        async def execute_full_pipeline(self, target_positions, trade_date, strategy=None):
            return {"status": "success",
                    "statistics": {"orders_submitted": 2, "orders_reused": 1}}

    monkeypatch.setattr(
        "zstock.order_management.pipeline.OrderManagementPipeline", FakePipeline
    )
    monkeypatch.setattr(
        "zstock.monitor_management.collectors.calendar_today",
        lambda ref=None: "2026-12-17",
    )
    monkeypatch.setattr(
        "zstock.monitor_management.collectors.load_shadow_payload_for_date",
        lambda d: {
            "trade_date": "2026-12-17",
            "signal_trade_date": "2026-12-16",
            "market_grade": "red", "book_state": "defense", "regime": "reversal",
            "holdings": [{"code": "511090", "weight": 0.5},
                         {"code": "511260", "weight": 0.5}],
        } if d == "2026-12-17" else {},
    )

    seen_before = []

    async def _market_day(*args, **kwargs):
        seen_before.append(args)
        return "2026-12-16"

    monkeypatch.setattr(morning, "_latest_market_day", _market_day)
    monkeypatch.setattr(morning, "_new_executor", lambda: FakeExecutor())

    result = await morning._run_async("2026-12-17")
    # 实时定时跑口径不变量：新鲜度校验仍按"全库最大行情日"（before 传空串），
    # 下单决策与改动前完全一致；按执行日截断只在补跑路径生效。
    assert seen_before == [("",)]
    assert result["status"] == "ok"
    assert base.task_report_path("morning", "2026-12-17").is_file()
    text = jobs._latest_task_report("morning")
    assert text.startswith("# 9:15 早盘任务报告")
    assert "执行收口" in text
    assert "新提交委托 2" in text and "复用已有委托 1" in text
    assert "全市场最新行情日：2026-12-16" in text
    assert "511090 50.00%" in text
    assert "511090: unchanged" in text
    assert "各标的调仓结果" in text
    # 盘前体检报告是另一个任务的产物，早盘报告里只作为「去哪看」的说明出现
    assert "## 1. 当天影子账调仓目标" not in text


def test_latest_task_report_picks_newest_md(tmp_path, monkeypatch):
    """后端读报告与任务写报告同目录，且按交易日取最新一份。"""
    from web.backend.routers import jobs

    base = _load("_base")
    out = base.OUTPUT_ROOT / "noon"
    out.mkdir(parents=True)
    (out / "2026-12-16.md").write_text("# 旧报告", encoding="utf-8")
    (out / "2026-12-17.md").write_text("# 今日午盘", encoding="utf-8")
    (out / "scheduler_state.json").write_text("{}", encoding="utf-8")
    assert jobs._latest_task_report("noon") == "# 今日午盘"
    assert jobs._latest_task_report("tail") == ""


@pytest.mark.asyncio
async def test_noon_writes_report_with_every_detail(monkeypatch):
    """午盘收口落一份报告：收口汇总 + 逐笔明细，且同日重跑覆盖。"""
    from web.backend.routers import jobs

    noon = _load("noon_1400")
    base = _load("_base")
    today = datetime.now().strftime("%Y-%m-%d")
    orders = [
        {"order_id": "C1", "code": "600000", "status": "pending_cancel",
         "direction": "buy", "volume": 100, "filled_volume": 0,
         "submitted_at": f"{today}T01:00:00+00:00"},
        {"order_id": "A1", "code": "600111", "status": "pending",
         "direction": "buy", "volume": 200, "filled_volume": 50,
         "price": 19.9, "submitted_at": f"{today}T01:00:00+00:00"},
    ]
    ex = FakeExecutor(orders=orders, prices={"600111": 20.0})
    monkeypatch.setattr(noon, "_new_executor", lambda: ex)
    monkeypatch.setattr(noon, "_load_env", lambda: None)

    result = await noon._run_async()
    assert result["status"] == "ok"
    path = base.task_report_path("noon", today)
    assert path.is_file()
    text = jobs._latest_task_report("noon")
    assert "14:00 午盘撤挂报告" in text
    assert "收口汇总" in text
    assert "撤单请求 1" in text and "新挂 1" in text
    assert "撤单在途跳过" in text
    assert "order_id=C1" in text and "order_id=A1" in text
    assert "逐笔明细（共" in text
    # 同日重跑覆盖，不追加旧运行明细
    await noon._run_async()
    assert len(path.read_text(encoding="utf-8").split("收口汇总")) == 2


@pytest.mark.asyncio
async def test_tail_writes_report_on_no_cash_and_error(monkeypatch):
    """盘尾无现金/无现价提前 return 也要有报告，不能显示「暂无报告」。"""
    from web.backend.routers import jobs

    tail = _load("tail_1456")
    base = _load("_base")
    today = datetime.now().strftime("%Y-%m-%d")
    ex = FakeExecutor(prices={"511090": 110.0}, cash=0.0)
    monkeypatch.setattr(tail, "_new_executor", lambda: ex)
    monkeypatch.setattr(tail, "_load_env", lambda: None)

    result = await tail._run_async()
    assert result["status"] == "no_orders"
    text = jobs._latest_task_report("tail")
    assert "盘尾避险报告" in text and "已并入盘中任务" in text
    assert "资金与国债买单" in text
    assert "无需买入" in text
    assert "撤单明细" in text

    ex2 = FakeExecutor(prices={}, cash=100000.0)
    monkeypatch.setattr(tail, "_new_executor", lambda: ex2)
    result = await tail._run_async()
    assert result["status"] == "error"
    text = jobs._latest_task_report("tail")
    assert "未取得国债现价" in text
    assert base.task_report_path("tail", today).is_file()


@pytest.mark.asyncio
async def test_intraday_writes_own_report(monkeypatch):
    """盘中报告=最近一拍收口，与其它 6 个任务同一套落盘/读取。"""
    from web.backend.routers import jobs

    intraday, _, __ = _intraday_0930_stub(
        monkeypatch,
        check_result={"status": "ok", "morning_orders": 1, "broker_orders": 1,
                      "landed": ["x"], "missing": [], "attempts": 1},
    )
    base = _load("_base")
    result = await intraday._run_async(now=datetime(2026, 12, 17, 9, 30))
    assert result["status"] == "ok"
    assert base.task_report_path("intraday", "2026-12-17").is_file()
    text = jobs._latest_task_report("intraday")
    assert text.startswith("# 9:30~14:55 盘中任务报告")
    assert "本拍时间：2026-12-17 09:30:00" in text
    assert "本拍收口" in text and "影子账目标代码：600000" in text
    assert "9:15 委托进柜台核对" in text
    assert "早盘推迟买单补发" in text
    assert "本拍风控卖出订单" in text


def test_premarket_syncs_report_to_common_dir(monkeypatch, tmp_path):
    """盘前任务收口把体检报告同步进统一目录（历史文件仍在原处）。"""
    from web.backend.routers import jobs

    import zstock.monitor_management.script.premarket_review as pr

    pm = _load("premarket_0800")
    day = datetime.now().strftime("%Y-%m-%d")
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / f"{day}.md").write_text("# 盘前体检 样例", encoding="utf-8")
    monkeypatch.setattr(pr, "OUTPUT_DIR", legacy)
    monkeypatch.setattr(pr, "run", lambda: {"status": "ok"})
    assert pm.run() == {"status": "ok"}
    assert jobs._latest_task_report("premarket") == "# 盘前体检 样例"


def test_nightly_writes_report_to_common_dir(monkeypatch, tmp_path):
    """夜跑收口把流水线日志摘要落进统一目录，7 个任务口径一致。"""
    from web.backend.routers import jobs

    nightly = _load("nightly_2000")
    log = tmp_path / "nightly.log"
    log.write_text(
        "\n".join(["流水线起始", *[f"step {i}" for i in range(6)], "每晚流水线结束"]),
        encoding="utf-8",
    )
    sched = nightly.scheduler
    monkeypatch.setattr(sched, "last_log_file", str(log))
    monkeypatch.setattr(sched, "last_status", "ok")
    monkeypatch.setattr(sched, "last_message", "完成")
    sched._write_report()
    text = jobs._latest_task_report("nightly")
    assert text.startswith("# 20:00 夜间计算任务报告")
    assert "执行状态：ok" in text and "每晚流水线结束" in text


# ---------- 早盘集合竞价并入盘中首拍 ----------
def test_should_run_morning_auction_guard():
    from datetime import datetime
    from web.backend.job_scripts.morning_auction import should_run_morning_auction

    day = "2026-12-17"
    assert should_run_morning_auction(datetime(2026, 12, 17, 9, 15), done_day="")
    assert should_run_morning_auction(datetime(2026, 12, 17, 9, 24), done_day="")
    assert not should_run_morning_auction(datetime(2026, 12, 17, 9, 14), done_day="")
    assert not should_run_morning_auction(datetime(2026, 12, 17, 9, 25), done_day="")
    assert not should_run_morning_auction(datetime(2026, 12, 17, 9, 15), done_day=day)


@pytest.mark.asyncio
async def test_run_morning_auction_async_delegates_with_flags(monkeypatch):
    """run_morning_auction_async 透传 executor/poll_reports=False/submit_to_broker。"""
    from web.backend.job_scripts import morning_auction
    import web.backend.job_scripts.morning_0927 as m0927

    captured = {}

    async def _fake_run(
        day, *, executor, poll_reports, submit_to_broker,
        push_wecom=True, auction_wide_price=None, buy_cap_at_open=False,
    ):
        captured.update(
            day=day, executor=executor, poll_reports=poll_reports,
            submit_to_broker=submit_to_broker, push_wecom=push_wecom,
            auction_wide_price=auction_wide_price, buy_cap_at_open=buy_cap_at_open,
        )
        return {"status": "ok"}

    monkeypatch.setattr(m0927, "_run_async", _fake_run)
    ex = object()
    out = await morning_auction.run_morning_auction_async(
        "2026-12-17", executor=ex, submit_to_broker=False
    )
    assert out == {"status": "ok"}
    assert captured == {
        "day": "2026-12-17", "executor": ex,
        "poll_reports": False, "submit_to_broker": False,
        "push_wecom": True, "auction_wide_price": None, "buy_cap_at_open": False,
    }


@pytest.mark.asyncio
async def test_intraday_first_tick_9_15_runs_auction_and_skips_profit_sell(monkeypatch):
    """9:15 首拍触发集合竞价报单（每天一次），9:30 前不跑浮盈保护卖出。"""
    intraday, _calls, _buy_calls = _intraday_0930_stub(
        monkeypatch, check_result={"status": "skipped", "missing": []},
        positions=[{"code": "600000", "volume": 1000, "can_use_volume": 1000, "cost_price": 10.0}],
    )
    auction_calls: list = []

    async def _auction(day, *, executor, now=None):
        auction_calls.append((day, now))
        return {"status": "ok", "target_count": 1, "orders_submitted": 1,
                "orders_reused": 0, "orders_deferred": 0, "error": None}

    monkeypatch.setattr(intraday, "run_morning_auction_async", _auction)
    monkeypatch.setattr(intraday, "should_run_morning_auction",
                        lambda now, *, done_day: done_day != now.strftime("%Y-%m-%d"))

    r1 = await intraday._run_async(now=datetime(2026, 12, 17, 9, 15))
    assert r1["status"] == "ok"
    assert len(auction_calls) == 1  # 9:15 首拍触发集合竞价报单
    assert r1["morning_auction"]["status"] == "ok"
    assert r1["morning_auction"]["target_count"] == 1
    assert r1["orders"] == []  # 9:30 前跳过浮盈保护卖出

    # 同一天 9:16 再拍：守卫收口，不再重复报单
    r2 = await intraday._run_async(now=datetime(2026, 12, 17, 9, 16))
    assert len(auction_calls) == 1
    assert r2["status"] == "ok"


@pytest.mark.asyncio
async def test_intraday_9_25_preopen_and_9_30_second_resubmit_batches(monkeypatch):
    """9:25 首批预埋、9:30 第二批补发，各触发一次；靠守卫去重不重复。"""
    intraday, _calls, _buy_calls = _intraday_0930_stub(
        monkeypatch, check_result={"status": "skipped", "missing": []},
    )
    monkeypatch.setattr(intraday, "should_run_morning_auction", lambda now, *, done_day: False)

    batches: list = []

    async def _buy(executor, day, now=None):
        batches.append((now.hour if now else None, now.minute if now else None))
        return {"status": "skipped", "pending_buys": 0, "submitted": 0,
                "reused": 0, "failed": 0, "error": "无待补"}

    monkeypatch.setattr(intraday, "submit_deferred_morning_buys", _buy)

    r1 = await intraday._run_async(now=datetime(2026, 12, 17, 9, 25))
    assert r1["status"] == "ok"
    assert (9, 25) in batches
    assert "9:25" in r1.get("morning_deferred_batch", "")

    # 9:26 再拍：静默期首批已做，Skipped 收口，不再补发
    n_before = len(batches)
    await intraday._run_async(now=datetime(2026, 12, 17, 9, 26))
    assert len(batches) == n_before

    # 9:30 第二批：in_window 分支每拍尝试
    r3 = await intraday._run_async(now=datetime(2026, 12, 17, 9, 30))
    assert (9, 30) in batches
    assert "9:30" in r3.get("morning_deferred_batch", "")


@pytest.mark.asyncio
async def test_intraday_9_25_preopen_partial_retries_next_tick(monkeypatch):
    """9:25 首批 partial 不收口，回款刷新后下一拍继续预埋；成功才停。"""
    intraday, _calls, _buy_calls = _intraday_0930_stub(
        monkeypatch, check_result={"status": "skipped", "missing": []},
    )
    monkeypatch.setattr(intraday, "should_run_morning_auction", lambda now, *, done_day: False)

    batches: list = []
    results = iter([
        {"status": "partial", "pending_buys": 1, "submitted": 0,
         "reused": 0, "failed": 0, "error": "回款未刷新"},
        {"status": "ok", "pending_buys": 1, "submitted": 1,
         "reused": 0, "failed": 0, "error": None},
    ])

    async def _buy(executor, day, now=None):
        batches.append((now.hour, now.minute))
        return next(results)

    monkeypatch.setattr(intraday, "submit_deferred_morning_buys", _buy)

    r1 = await intraday._run_async(now=datetime(2026, 12, 17, 9, 25))
    assert r1["morning_deferred_buys"]["status"] == "partial"
    assert r1.get("morning_deferred_batch") == "9:25 首批预埋"
    assert (9, 25) in batches

    # 9:26 再拍：首批 partial 未收口，继续预埋（不等到 9:30）
    r2 = await intraday._run_async(now=datetime(2026, 12, 17, 9, 26))
    assert r2["morning_deferred_buys"]["status"] == "ok"
    assert (9, 26) in batches

    # 成功后守卫收口：9:27 不再重复首批
    n_before = len(batches)
    await intraday._run_async(now=datetime(2026, 12, 17, 9, 27))
    assert len(batches) == n_before


@pytest.mark.asyncio
async def test_intraday_9_25_preopen_partial_does_not_alert(monkeypatch):
    """静默期首拍 partial 不逐拍告警，避免刷屏；错误终局仍告警。"""
    intraday, _calls, _buy_calls = _intraday_0930_stub(
        monkeypatch, check_result={"status": "skipped", "missing": []},
    )
    monkeypatch.setattr(intraday, "should_run_morning_auction", lambda now, *, done_day: False)

    async def _buy(executor, day, now=None):
        return {"status": "partial", "pending_buys": 1, "submitted": 0,
                "reused": 0, "failed": 0, "error": "回款未刷新"}

    monkeypatch.setattr(intraday, "submit_deferred_morning_buys", _buy)

    alerts: list = []

    async def _alert(content):
        alerts.append(content)

    import zstock.monitor_management.alerts as alerts_mod
    monkeypatch.setattr(alerts_mod, "send_alert_async", _alert, raising=False)

    await intraday._run_async(now=datetime(2026, 12, 17, 9, 25))
    await intraday._run_async(now=datetime(2026, 12, 17, 9, 26))
    assert alerts == []  # 静默期逐拍重试不告警

    # 9:30 批次首次未完成告警按批次标注
    await intraday._run_async(now=datetime(2026, 12, 17, 9, 30))
    assert len(alerts) == 1 and "9:30 第二批" in alerts[0]

    # 之后窗口内每拍仍重试，但不再逐拍告警（错误终局另由 11:30 告警收口）
    await intraday._run_async(now=datetime(2026, 12, 17, 9, 31))
    await intraday._run_async(now=datetime(2026, 12, 17, 9, 32))
    assert len(alerts) == 1


@pytest.mark.asyncio
async def test_intraday_resubmit_typeerror_is_not_swallowed(monkeypatch):
    """补发内部 TypeError 不再被「无 now 兜底调用」吞掉，避免绕过补发窗口。"""
    intraday, _calls, _buy_calls = _intraday_0930_stub(
        monkeypatch, check_result={"status": "skipped", "missing": []},
    )
    monkeypatch.setattr(intraday, "should_run_morning_auction", lambda now, *, done_day: False)
    calls: list = []

    async def _buy(executor, day, now=None):
        calls.append(now)
        raise TypeError("模拟补发内部类型错误")

    monkeypatch.setattr(intraday, "submit_deferred_morning_buys", _buy)

    r = await intraday._run_async(now=datetime(2026, 12, 17, 9, 25))
    assert r["status"] == "error"
    assert calls == [datetime(2026, 12, 17, 9, 25)]  # 只调一次且带当拍时间


@pytest.mark.asyncio
async def test_intraday_resubmit_guard_closes_after_window_end(monkeypatch):
    """11:30 窗口结束后外层守卫收口，后续拍不再全量查订单表。"""
    intraday, _calls, _buy_calls = _intraday_0930_stub(
        monkeypatch, check_result={"status": "skipped", "missing": []},
    )
    monkeypatch.setattr(intraday, "should_run_morning_auction", lambda now, *, done_day: False)

    ex = intraday._new_executor()
    queries: list = []

    async def _counted():
        queries.append(1)
        return []

    monkeypatch.setattr(ex, "query_all_orders", _counted)

    async def _buy(executor, day, now=None):
        return {"status": "partial", "pending_buys": 1, "submitted": 0,
                "reused": 0, "failed": 0, "error": "现金未刷新"}

    monkeypatch.setattr(intraday, "submit_deferred_morning_buys", _buy)

    async def _noop_alert(content):
        return False

    import zstock.monitor_management.alerts as alerts_mod
    monkeypatch.setattr(alerts_mod, "send_alert_async", _noop_alert, raising=False)

    # 11:29 窗口内 partial：守卫未收口，本拍查一次订单
    await intraday._run_async(now=datetime(2026, 12, 17, 11, 29))
    assert len(queries) == 1

    # 11:30 终局拍：本拍仍可跑终局分支，但守卫就此收口
    await intraday._run_async(now=datetime(2026, 12, 17, 11, 30))
    assert intraday._guards.morning_buy_complete_day == "2026-12-17"
    n = len(queries)

    # 之后到收盘只剩浮盈保护，不再查订单表
    await intraday._run_async(now=datetime(2026, 12, 17, 13, 30))
    await intraday._run_async(now=datetime(2026, 12, 17, 13, 31))
    assert len(queries) == n


# ==========================================================================
# 9:15~14:55 盘中任务 UT 重设计（行覆盖 >90%）
#
# 边界：QMT 桥 / 外部 IO 全部打桩，真跑的只有时间窗口守卫、按日守卫状态机、
# 文案函数、IntradayBook 与 Order 构造。桩记录调用次数与参数，断言调用契约
# 而不只是 result["status"]。
# ==========================================================================
class _TickCtx:
    """一拍的桩观测点：告警、报告、各内核调用与 executor 调用序列。"""

    def __init__(self):
        self.alerts: list = []
        self.reports: list = []
        self.auctions: list = []
        self.checks: list = []
        self.buys: list = []
        self.noons: list = []
        self.tails: list = []
        self.seq: list = []


_ALL_TICK_GUARDS = ("_intraday_book", "_intraday_book_day")


def _tick_stub(monkeypatch, *, ex=None, shadow=None, shadow_error=None,
               check=None, auction=None, buy=None, noon=None, tail=None,
               report_error=None, alert_error=None):
    """盘中任务统一桩，返回 (intraday, ex, ctx)。

    noon/tail 的 run_*_async 在 _run_async 内局部导入，桩必须打在源模块上；
    其余内核是 intraday 顶层绑定，打在 intraday 上（勿重导入绕过 monkeypatch）。
    """
    import zstock.monitor_management.alerts as alerts_mod
    import zstock.order_management.broker as broker_mod

    intraday = _load("intraday_0930")
    ctx = _TickCtx()
    ex = ex or FakeExecutor(
        positions=[{"code": "600000", "volume": 1000,
                    "can_use_volume": 1000, "cost_price": 10.0}],
        prices={"600000": 12.0},
    )
    ex.seq = ctx.seq
    for name in _ALL_TICK_GUARDS:
        monkeypatch.setattr(intraday, name, None if name == "_intraday_book" else "")
    from web.backend.job_scripts.intraday_0930 import _IntradayDayGuards
    monkeypatch.setattr(intraday, "_guards", _IntradayDayGuards())
    monkeypatch.setattr(intraday, "_load_guard_state", lambda day: None)
    monkeypatch.setattr(intraday, "_save_guard_state", lambda day: None)
    monkeypatch.setattr(intraday, "_load_env", lambda: None)
    monkeypatch.setattr(intraday, "_new_executor", lambda: ex)
    monkeypatch.setattr(intraday, "log_payload", lambda *a, **kw: None)
    monkeypatch.setattr(
        intraday, "load_shadow_for_calendar_day",
        lambda day, **kw: (
            shadow if shadow is not None else
            {"trade_date": day, "holdings": [{"code": "600000", "weight": 1.0}]},
            shadow_error,
        ),
    )

    # QMT 桥防逃逸哨兵：任何用例绕过桩触达真实执行器立即失败。
    def _no_qmt(*a, **kw):
        raise AssertionError("UT 不应触达真实 QMT 桥 XtQuantExecutor")

    monkeypatch.setattr(broker_mod, "XtQuantExecutor", _no_qmt, raising=False)

    def _no_db(factory):
        raise AssertionError("_run_async 不应走 run() 的隔离 DB 包装")

    monkeypatch.setattr(intraday, "run_async_with_isolated_db", _no_db)

    async def _auction(day, *, executor, now=None, submit_to_broker=True):
        ctx.auctions.append((day, now, executor, submit_to_broker))
        return dict(auction or {"status": "ok", "target_count": 1,
                                "orders_submitted": 1, "orders_reused": 0,
                                "orders_deferred": 0, "error": None})

    async def _check(executor, day):
        ctx.checks.append((executor, day))
        return dict(check if check is not None else {"status": "skipped", "missing": []})

    async def _buy(executor, day, now=None):
        ctx.buys.append((executor, day, now))
        return dict(buy if buy is not None else
                    {"status": "skipped", "pending_buys": 0, "submitted": 0,
                     "reused": 0, "failed": 0, "error": "无待补"})

    async def _noon(executor, now=None, poll_reports=None):
        ctx.noons.append((executor, now, poll_reports))
        return dict(noon or {"status": "ok", "cancelled": 1, "resubmitted": 1,
                             "resubmit_failed": 0, "resubmit_skipped": 0})

    async def _tail(executor, now=None, poll_reports=None):
        ctx.tails.append((executor, now, poll_reports))
        return dict(tail or {"status": "ok", "cancelled": 2, "cancel_failed": 0,
                             "cancel_flow_skipped": 0, "cash": 12345.67,
                             "bond_code": "511090", "bond_volume": 100})

    async def _alert(content):
        if alert_error:
            raise alert_error
        ctx.alerts.append(content)
        return False

    def _report(key, day, text):
        if report_error:
            raise report_error
        ctx.reports.append((key, day, text))
        return None

    monkeypatch.setattr(intraday, "run_morning_auction_async", _auction)
    monkeypatch.setattr(intraday, "check_morning_orders_reached_broker", _check)
    monkeypatch.setattr(intraday, "submit_deferred_morning_buys", _buy)
    # noon 的 run_*_async 在 _run_async 内局部导入 → 桩打在源模块；
    # tail 的 run_tail_hedge_async 是 intraday 顶层绑定 → 桩打在 intraday。
    monkeypatch.setattr(_load("noon_resubmit"), "run_noon_resubmit_async", _noon)
    monkeypatch.setattr(intraday, "run_tail_hedge_async", _tail)
    monkeypatch.setattr(alerts_mod, "send_alert_async", _alert, raising=False)
    monkeypatch.setattr(intraday, "write_task_report", _report)
    return intraday, ex, ctx


def _full_result():
    """报告文案用的「全字段 result」，覆盖 _intraday_report_text 所有可选段。"""
    return {
        "task": "intraday", "trade_date": "2026-12-18", "status": "ok",
        "sells": 1, "orders_submitted": 1,
        "actions": [{"code": "600000", "volume": 100, "price": 12.0, "reason": "止盈"}],
        "orders": [{"order_id": "INTRADAY-2026-12-18-0001-600000",
                    "stock_code": "600000", "direction": "sell", "volume": 100,
                    "price": 12.0, "xt_order_id": 123, "reason": "止盈",
                    "submit_error": "桥拒绝"}],
        "morning_auction": {"status": "ok", "target_count": 2,
                            "orders_submitted": 2, "orders_reused": 1,
                            "orders_deferred": 1, "error": "部分推迟"},
        "morning_broker_check": {"status": "ok", "morning_orders": 2,
                                 "landed": ["a", "b"], "missing": [],
                                 "broker_orders": 2, "attempts": 1},
        "morning_deferred_buys": {"status": "partial", "pending_buys": 1,
                                  "submitted": 1, "reused": 0, "failed": 1},
        "morning_deferred_batch": "9:30 第二批",
        "noon_resubmit": {"status": "ok", "cancelled": 1, "resubmitted": 1,
                          "resubmit_failed": 0, "resubmit_skipped": 0},
        "tail_hedge": {"status": "ok", "cancelled": 2, "cancel_failed": 0,
                       "cancel_flow_skipped": 0, "cash": 12345.67,
                       "bond_code": "511090", "bond_volume": 100,
                       "message": "已避险", "error": "撤单失败1笔"},
        "error": "本拍异常说明",
    }


# ---------- 文案函数：_morning_buy_complete_alert / _morning_check_alert ----------
def test_tick_buy_alert_error_branch():
    from web.backend.job_scripts.intraday_0930 import _morning_buy_complete_alert

    msg = _morning_buy_complete_alert("2026-12-18", {"status": "error", "error": "桥不可用"}, "9:30 第二批")
    assert "【早盘买单补发失败】" in msg and "桥不可用" in msg and "9:30 第二批" in msg
    assert "未知" in _morning_buy_complete_alert("2026-12-18", {"status": "error"}, "手动补发")


def test_tick_buy_alert_unfinished_branch():
    from web.backend.job_scripts.intraday_0930 import _morning_buy_complete_alert

    buy = {"status": "partial", "pending_buys": 9, "submitted": 2, "reused": 1,
           "failed": 3, "order_ids": [f"ID{i}" for i in range(10)]}
    msg = _morning_buy_complete_alert("2026-12-18", buy, "9:30 批次续补")
    assert "【早盘买单补发未完成】" in msg and "待补 9 只" in msg
    assert "仍失败 3" in msg and "ID5" in msg and "ID6" not in msg  # order_id 截断 6 个
    assert "9:30 批次续补" in msg
    # failed>0 但 status 不是 partial 也走未完成分支
    assert "未完成" in _morning_buy_complete_alert(
        "2026-12-18", {"status": "unresolved", "failed": 2, "order_ids": []}, "手动补发"
    )


@pytest.mark.parametrize("buy", [
    {"status": "ok"}, {"status": "skipped"},
    {"status": "unresolved", "failed": 0},
    {"status": "other", "failed": 0, "order_ids": ["ID0"]},
])
def test_tick_buy_alert_returns_none(buy):
    from web.backend.job_scripts.intraday_0930 import _morning_buy_complete_alert

    assert _morning_buy_complete_alert("2026-12-18", buy, "9:25 首批预埋") is None


def test_tick_buy_alert_partial_without_failed_still_alerts():
    """status=partial 是独立于 failed>0 的告警条件。"""
    from web.backend.job_scripts.intraday_0930 import _morning_buy_complete_alert

    msg = _morning_buy_complete_alert(
        "2026-12-18", {"status": "partial", "failed": 0, "order_ids": []}, "9:25 首批预埋"
    )
    assert "【早盘买单补发未完成】" in msg


def test_tick_check_alert_error_and_missing_branches():
    from web.backend.job_scripts.intraday_0930 import _morning_check_alert

    err = _morning_check_alert("2026-12-18", {"status": "error", "error": "桥日志不可读"})
    assert "【9:15 委托核对失败】" in err and "桥日志不可读" in err
    assert r"logs\http_bridge\2026-12-18.log" in err and "ORDER_QUEUED" in err

    missing = [f"20261218-{i}-buy" for i in range(12)]
    ok = _morning_check_alert("2026-12-18", {
        "status": "ok", "morning_orders": 12, "missing": missing,
        "broker_orders": 0, "attempts": 3,
    })
    assert "【9:15 委托未进柜台】" in ok and "12 笔委托" in ok
    assert "12 笔在 9:30" in ok and "查了 3 次" in ok
    assert "20261218-7-buy" in ok and "20261218-8-buy…" not in ok
    assert "…" in ok and "14:00 本任务内午盘撤挂" in ok


# ---------- 报告文案：_intraday_report_text / _write_intraday_report ----------
def test_tick_report_text_all_sections():
    from web.backend.job_scripts.intraday_0930 import _intraday_report_text

    text = _intraday_report_text(datetime(2026, 12, 18, 10, 0), _full_result(), ["600000", "511090"])
    assert "# 9:30~14:55 盘中任务报告 · 2026-12-18" in text
    assert "本拍时间：2026-12-18 10:00:00" in text and "执行状态：ok" in text
    assert "风控卖出动作 1 / 提交委托 1" in text
    assert "影子账目标代码：600000, 511090" in text
    assert "9:15 集合竞价报单：status=ok 目标=2 新提交=2 复用=1 推迟=1" in text
    assert "说明：部分推迟" in text
    assert "9:15 委托进柜台核对：status=ok 早盘委托=2 落柜台=2 缺口=0 券商委托=2 查询次数=1" in text
    assert "早盘推迟买单补发（9:30 第二批）：status=partial 待补=1 新提交=1 复用=0 失败=1" in text
    assert "14:00 午盘撤挂：status=ok 撤单=1 新挂=1 挂单失败=0 缺现价跳过=0" in text
    assert "14:55 盘尾避险：status=ok 撤单=2 撤单失败=0 在途跳过=0" in text
    assert "可用现金=12345.67" in text and "511090 x100" in text
    assert "说明：已避险" in text and "错误：撤单失败1笔" in text
    assert "错误：本拍异常说明" in text
    assert "## 本拍风控卖出订单（1 笔）" in text
    assert "submit_error=桥拒绝" in text
    assert "最近一拍的结果（同日覆盖）" in text


def test_tick_report_text_minimal_and_default_batch():
    from web.backend.job_scripts.intraday_0930 import _intraday_report_text

    text = _intraday_report_text(datetime(2026, 12, 18, 9, 20), {}, [])
    assert "执行状态：None" in text and "影子账目标代码：-" in text
    assert "（本拍无风控卖出订单）" in text
    assert "9:15 集合竞价报单" not in text
    # 有补发结果但没传批次标签时用默认区间
    text2 = _intraday_report_text(
        datetime(2026, 12, 18, 9, 30),
        {"morning_deferred_buys": {"status": "skipped"}}, [],
    )
    assert "早盘推迟买单补发（9:25~11:30）" in text2


@pytest.mark.asyncio
async def test_tick_write_report_swallows_report_text_error(monkeypatch):
    """报告文案自身抛错（tail.cash 非数值）被 _write_intraday_report 吞掉。"""
    intraday, _ex, ctx = _tick_stub(monkeypatch)
    result = _full_result()
    result["tail_hedge"]["cash"] = "不是数字"
    intraday._write_intraday_report(datetime(2026, 12, 18, 14, 55), result, [])
    assert ctx.reports == []  # 没写出报告，但没抛异常


@pytest.mark.asyncio
async def test_tick_write_report_swallows_write_error(monkeypatch):
    intraday, _ex, ctx = _tick_stub(monkeypatch, report_error=OSError("磁盘满"))
    intraday._write_intraday_report(datetime(2026, 12, 18, 10, 0), {"status": "ok"}, [])
    assert ctx.reports == []


# ---------- run() 包装 / main() ----------
def test_tick_run_wrapper_uses_isolated_db_and_event_source(monkeypatch):
    """run() 只做 _load_env → event_source → 隔离 DB 包装，不直接跑协程。"""
    import zstock.monitor_management.event_log as event_log

    intraday, _ex, _ctx = _tick_stub(monkeypatch)
    calls: list = []
    monkeypatch.setattr(intraday, "_load_env", lambda: calls.append("env"))

    class _CM:
        def __enter__(self):
            calls.append("enter")
            return self

        def __exit__(self, *a):
            calls.append("exit")
            return False

    monkeypatch.setattr(event_log, "event_source",
                        lambda name: (calls.append(name), _CM())[1])
    monkeypatch.setattr(
        intraday, "run_async_with_isolated_db",
        lambda factory: (calls.append("db"), "RET")[1],
    )
    assert intraday.run(now=datetime(2026, 12, 18, 10, 0)) == "RET"
    assert calls == ["env", "trading_intraday", "enter", "db", "exit"]


def test_tick_main_passes_scheduler_and_description(monkeypatch):
    intraday = _load("intraday_0930")
    seen: dict = {}

    def _standalone(sched, description, argv=None):
        seen.update(sched=sched, description=description, argv=argv)
        return 0

    monkeypatch.setattr(intraday, "run_standalone", _standalone)
    assert intraday.main(["--run-once"]) == 0
    assert seen["sched"] is intraday.scheduler
    assert seen["argv"] == ["--run-once"]
    assert "9:15" in seen["description"] and "14:55" in seen["description"]


# ---------- 异常与降级路径 ----------
@pytest.mark.asyncio
async def test_tick_poll_error_continues_with_old_state(monkeypatch):
    ex = FakeExecutor(poll_error=RuntimeError("桥回报不可用"))
    intraday, ex, _ctx = _tick_stub(monkeypatch, ex=ex)
    r = await intraday._run_async(now=datetime(2026, 12, 18, 10, 0))
    assert r["status"] == "ok"
    assert ex.polled == 1
    # 每拍固定动作顺序：先 poll 回报（影子账/行情异常也要扫回报）→ 持仓同步 → 行情 → 后续守卫/下单
    assert ex.seq[:3] == ["poll", "get_positions", "get_price_map"]
    assert ex.seq.index("poll") < ex.seq.index("query_all_orders")


@pytest.mark.parametrize("auction", [
    {"status": "error", "error": "桥未就绪"},
    {"status": "skipped", "error": "影子账校验未过"},
    {"status": "no_orders", "error": "无目标"},
])
@pytest.mark.asyncio
async def test_tick_auction_non_ok_retries_next_tick(monkeypatch, auction):
    """集合竞价守卫只认 status=ok；其它状态窗口内下一拍重试。"""
    intraday, _ex, ctx = _tick_stub(monkeypatch, auction=auction)
    r1 = await intraday._run_async(now=datetime(2026, 12, 18, 9, 15))
    assert r1["morning_auction"]["status"] == auction["status"]
    assert intraday._guards.morning_auction_day == ""
    await intraday._run_async(now=datetime(2026, 12, 18, 9, 16))
    assert len(ctx.auctions) == 2
    assert ctx.auctions[0][2] is ctx.auctions[1][2]  # 复用同一 executor
    assert ctx.auctions[1][1] == datetime(2026, 12, 18, 9, 16)


@pytest.mark.asyncio
async def test_tick_auction_ok_closes_guard(monkeypatch):
    intraday, _ex, ctx = _tick_stub(monkeypatch)
    await intraday._run_async(now=datetime(2026, 12, 18, 9, 15))
    assert intraday._guards.morning_auction_day == "2026-12-18"
    await intraday._run_async(now=datetime(2026, 12, 18, 9, 16))
    assert len(ctx.auctions) == 1


@pytest.mark.asyncio
async def test_tick_query_all_orders_error_skips_resubmit(monkeypatch):
    ex = FakeExecutor(orders_error=RuntimeError("本地订单表不可读"))
    intraday, _ex, ctx = _tick_stub(monkeypatch, ex=ex)
    r = await intraday._run_async(now=datetime(2026, 12, 18, 9, 30))
    # 2026-12-21 修复：补发读取订单失败是任务级错误，不能仍汇总成 ok
    assert r["status"] == "error"
    assert "读取本地订单失败" in (r.get("error") or "")
    assert r["morning_deferred_buys"]["status"] == "error"
    assert "读取本地订单失败" in r["morning_deferred_buys"]["error"]
    assert ctx.buys == []  # 跳过补发，不误报单
    assert len(ctx.reports) == 1  # finally 仍落报告


@pytest.mark.asyncio
async def test_tick_invalid_actions_are_skipped(monkeypatch):
    """on_prices 返回无效动作时不生成订单（code 空 / volume<=0 / price<=0）。"""
    from web.backend.job_scripts.intraday_book import IntradayBook

    intraday, ex, _ctx = _tick_stub(monkeypatch)
    monkeypatch.setattr(IntradayBook, "on_prices", lambda self, now, prices: [
        {"code": "", "volume": 100, "price": 12.0, "reason": "空代码"},
        {"code": "600000", "volume": 0, "price": 12.0, "reason": "零数量"},
        {"code": "600000", "volume": 100, "price": 0.0, "reason": "零价格"},
    ])
    r = await intraday._run_async(now=datetime(2026, 12, 18, 10, 0))
    assert r["status"] == "ok" and r["orders"] == [] and r["sells"] == 0
    assert ex.submitted == []


@pytest.mark.asyncio
async def test_tick_submit_order_error_marks_result_error(monkeypatch, caplog):
    """提交异常 raise → 外层 except 收口；汇总赋值被跳过，明细只留在日志里。"""
    from web.backend.job_scripts.intraday_book import IntradayBook

    ex = FakeExecutor(submit_error=RuntimeError("桥拒单"))
    intraday, ex, ctx = _tick_stub(monkeypatch, ex=ex)
    monkeypatch.setattr(IntradayBook, "on_prices", lambda self, now, prices: [
        {"code": "600000", "volume": 100, "price": 12.0, "reason": "止盈"},
    ])
    with caplog.at_level("INFO"):
        r = await intraday._run_async(now=datetime(2026, 12, 18, 10, 0))
    assert r["status"] == "error" and "桥拒单" in r["error"]
    assert r["orders"] == []  # 汇总在循环后赋值，异常时未写入；明细只在日志
    assert "盘中订单 INTRADAY-2026-12-18-0001-600000 提交失败" in caplog.text
    assert len(ctx.reports) == 1  # finally 仍落报告
    assert "（本拍无风控卖出订单）" in ctx.reports[0][2]


@pytest.mark.asyncio
async def test_tick_valid_action_builds_order_and_submits(monkeypatch):
    """有效动作 → Order 构造 → 提交成功 → 汇总字段。"""
    from web.backend.job_scripts.intraday_book import IntradayBook

    intraday, ex, _ctx = _tick_stub(monkeypatch)
    monkeypatch.setattr(IntradayBook, "on_prices", lambda self, now, prices: [
        {"code": "600000", "volume": 100, "price": 12.0, "reason": "止盈"},
        {"code": "600001", "volume": 200, "price": 8.5, "reason": "止损"},
    ])
    r = await intraday._run_async(now=datetime(2026, 12, 18, 10, 0))
    assert r["status"] == "ok" and r["sells"] == 2 and r["orders_submitted"] == 2
    assert [d["order_id"] for d in r["orders"]] == [
        "INTRADAY-2026-12-18-0001-600000", "INTRADAY-2026-12-18-0002-600001",
    ]
    assert all(d["direction"] == "sell" and d["price_type"] == "limit" for d in r["orders"])
    assert all(d["xt_order_id"] == 123 for d in r["orders"])
    assert [o.stock_code for o in ex.submitted] == ["600000", "600001"]


@pytest.mark.asyncio
async def test_tick_does_not_sell_when_protection_is_off(monkeypatch):
    from web.backend.job_scripts import intraday_book

    intraday, ex, _ctx = _tick_stub(monkeypatch)
    monkeypatch.setattr(intraday_book, "protection_enabled", lambda: False)
    monkeypatch.setattr(intraday_book.IntradayBook, "on_prices", lambda self, now, prices: [
        {"code": "600000", "volume": 100, "price": 12.0, "reason": "止盈"},
    ])
    r = await intraday._run_async(now=datetime(2026, 12, 18, 10, 0))
    assert r["status"] == "ok" and r["sells"] == 0 and ex.submitted == []


# ---------- 11:30 窗口结束：终局告警与守卫收口 ----------
@pytest.mark.asyncio
async def test_tick_window_end_terminal_alert_marks_unresolved_day(monkeypatch):
    """≥11:30 仍有 pending：本拍跑一次终局补发 + 终局告警，并置终局守卫。"""
    mdb = _load("morning_deferred_buys")
    monkeypatch.setattr(mdb, "list_pending_morning_buy_orders",
                        lambda docs, day: [{"order_id": "X"}])
    intraday, _ex, ctx = _tick_stub(
        monkeypatch,
        buy={"status": "partial", "pending_buys": 1, "submitted": 0,
             "reused": 0, "failed": 1, "order_ids": ["X"]},
    )
    r = await intraday._run_async(now=datetime(2026, 12, 18, 11, 30))
    assert len(ctx.buys) == 1 and ctx.buys[0][2] == datetime(2026, 12, 18, 11, 30)
    assert r["morning_deferred_batch"] == "手动补发"
    assert intraday._guards.morning_buy_complete_day == "2026-12-18"  # window_ended 直接收口
    assert intraday._guards.morning_buy_unresolved_alert_day == "2026-12-18"
    assert len(ctx.alerts) == 1 and "order_id：X" in ctx.alerts[0]


@pytest.mark.asyncio
async def test_tick_window_end_alert_day_suppresses_second_attempt(monkeypatch):
    """终局告警已发过 → 即使外层守卫未收口也不再补发/告警。"""
    mdb = _load("morning_deferred_buys")
    monkeypatch.setattr(mdb, "list_pending_morning_buy_orders",
                        lambda docs, day: [{"order_id": "X"}])
    intraday, _ex, ctx = _tick_stub(monkeypatch)
    intraday._guards.morning_buy_unresolved_alert_day = "2026-12-18"
    await intraday._run_async(now=datetime(2026, 12, 18, 11, 31))
    assert ctx.buys == [] and ctx.alerts == []
    assert intraday._guards.morning_buy_complete_day == "2026-12-18"


# ---------- 14:00 午盘撤挂 ----------
@pytest.mark.asyncio
async def test_tick_noon_ok_closes_guard(monkeypatch):
    intraday, ex, ctx = _tick_stub(monkeypatch)
    r = await intraday._run_async(now=datetime(2026, 12, 18, 14, 0))
    assert r["noon_resubmit"]["status"] == "ok"
    assert intraday._guards.noon_resubmit_day == "2026-12-18"
    assert ctx.noons[0][0] is ex
    assert ctx.noons[0][1] == datetime(2026, 12, 18, 14, 0)
    assert ctx.noons[0][2] is False  # poll_reports=False，不重复 poll
    assert "14:00 午盘撤挂" in ctx.reports[0][2]
    await intraday._run_async(now=datetime(2026, 12, 18, 14, 1))
    assert len(ctx.noons) == 1


@pytest.mark.asyncio
async def test_tick_noon_error_retries_next_tick(monkeypatch):
    intraday, _ex, ctx = _tick_stub(monkeypatch, noon={"status": "error", "error": "撤挂失败"})
    await intraday._run_async(now=datetime(2026, 12, 18, 14, 0))
    await intraday._run_async(now=datetime(2026, 12, 18, 14, 1))
    assert intraday._guards.noon_resubmit_day == ""
    assert len(ctx.noons) == 2


# ---------- 14:55 盘尾避险 ----------
@pytest.mark.parametrize("status", ["ok", "no_orders"])
@pytest.mark.asyncio
async def test_tick_tail_ok_or_no_orders_closes_guard(monkeypatch, status):
    intraday, ex, ctx = _tick_stub(monkeypatch, tail={"status": status})
    r = await intraday._run_async(now=datetime(2026, 12, 18, 14, 55))
    assert r["tail_hedge"]["status"] == status
    assert intraday._guards.tail_hedge_day == "2026-12-18"
    assert ctx.tails[0][0] is ex and ctx.tails[0][2] is False
    assert "14:55 盘尾避险" in ctx.reports[0][2]
    # 顶层概要供 JobScheduler._summarize
    assert r["bond_volume"] == 0 and "cancelled" in r and "cancel_flow_skipped" in r
    await intraday._run_async(now=datetime(2026, 12, 18, 14, 56))
    assert len(ctx.tails) == 1


@pytest.mark.asyncio
async def test_tick_tail_error_message_and_no_guard(monkeypatch):
    intraday, _ex, ctx = _tick_stub(
        monkeypatch, tail={"status": "error", "error": "买国债失败"},
    )
    r = await intraday._run_async(now=datetime(2026, 12, 18, 14, 55))
    assert intraday._guards.tail_hedge_day == ""  # error 不收口（当日已无下拍）
    assert "盘尾避险失败：买国债失败" in r["message"]
    assert "失败 1 步" in r["message"]
    assert len(r["failed_steps"]) == 1
    assert r["failed_steps"][0]["step"] == "14:55"
    assert "买国债失败" in r["failed_steps"][0]["reason"]
    assert "14:55 盘尾避险：status=error" in ctx.reports[0][2]
    assert "错误：买国债失败" in ctx.reports[0][2]


@pytest.mark.asyncio
async def test_tick_tail_message_is_forwarded_to_result(monkeypatch):
    intraday, _ex, _ctx = _tick_stub(
        monkeypatch,
        tail={"status": "ok", "cancelled": 3, "cancel_failed": 1,
              "cancel_flow_skipped": 2, "cash": 5000.0, "bond_code": "511090",
              "bond_volume": 50, "message": "现金不足，仅部分避险"},
    )
    r = await intraday._run_async(now=datetime(2026, 12, 18, 14, 55))
    assert r["message"] == "现金不足，仅部分避险"
    assert r["bond_volume"] == 50 and r["cancelled"] == 3
    assert r["cancel_flow_skipped"] == 2


@pytest.mark.asyncio
async def test_tick_tail_runs_after_current_tick_sells(monkeypatch):
    """盘尾避险放在当拍风控卖单提交之后，才能把未成交卖单一并撤掉。"""
    from web.backend.job_scripts.intraday_book import IntradayBook

    intraday, ex, _ctx = _tick_stub(monkeypatch)
    monkeypatch.setattr(IntradayBook, "on_prices", lambda self, now, prices: [
        {"code": "600000", "volume": 100, "price": 12.0, "reason": "止盈"},
    ])
    seen: dict = {}

    async def _tail(executor, now=None, poll_reports=None):
        seen["submitted_at_tail"] = list(executor.submitted)
        return {"status": "ok", "cancelled": 1, "cancel_failed": 0,
                "cancel_flow_skipped": 0, "cash": 1000.0,
                "bond_code": "511090", "bond_volume": 10}

    monkeypatch.setattr(intraday, "run_tail_hedge_async", _tail)
    await intraday._run_async(now=datetime(2026, 12, 18, 14, 55))
    assert len(seen["submitted_at_tail"]) == 1
    assert ex.submitted == seen["submitted_at_tail"]


# ---------- 设计兑现：告警聚合 / 时间口径 / 输入构造 / 跨日 / result 契约 ----------
@pytest.mark.asyncio
async def test_tick_alerts_merge_into_one_wecom_message(monkeypatch):
    """同一拍 check + buy 两条告警经 alert_session 缓冲，flush 后合并成一条企微。

    口径：mock send_alert_async 收集的是「告警产生次数」，不是「企微推送条数」。
    """
    import zstock.monitor_management.alerts as alerts_mod

    real_send_alert = alerts_mod.send_alert_async
    intraday, _ex, _ctx = _tick_stub(
        monkeypatch,
        check={"status": "ok", "missing": ["20261218-600000-sell"],
               "morning_orders": 1, "broker_orders": 0, "attempts": 2},
        buy={"status": "partial", "pending_buys": 1, "submitted": 0,
             "reused": 0, "failed": 1, "order_ids": ["ID1"]},
    )
    monkeypatch.setattr(alerts_mod, "send_alert_async", real_send_alert)
    sent: list = []

    async def _fake_send(content):
        sent.append(content)
        return True

    monkeypatch.setattr(alerts_mod, "_send", _fake_send)
    async with alerts_mod.alert_session("ZStockIntradayRisk"):
        await intraday._run_async(now=datetime(2026, 12, 18, 9, 30))
        await alerts_mod.flush_current()
    assert len(sent) == 1
    assert "任务异常汇总（2 条）" in sent[0]
    assert "【9:15 委托未进柜台】" in sent[0]
    assert "【早盘买单补发未完成】" in sent[0]


@pytest.mark.parametrize("now,expected_batch,on_prices_called", [
    (datetime(2026, 12, 18, 9, 24, 59), None, False),
    (datetime(2026, 12, 18, 9, 29, 59), "9:25 首批预埋", False),
    (datetime(2026, 12, 18, 9, 30, 0), "9:30 第二批", True),
])
@pytest.mark.asyncio
async def test_tick_second_level_time_boundaries(monkeypatch, now, expected_batch, on_prices_called):
    """竞价窗口/浮盈保护用秒级 time，补发窗口用分钟精度，两种口径不能混。"""
    from web.backend.job_scripts.intraday_book import IntradayBook

    intraday, _ex, _ctx = _tick_stub(monkeypatch)
    calls: list = []
    monkeypatch.setattr(IntradayBook, "on_prices",
                        lambda self, n, p: calls.append(n) or [])
    r = await intraday._run_async(now=now)
    assert r.get("morning_deferred_batch") == expected_batch
    assert bool(calls) == on_prices_called


@pytest.mark.parametrize("now,expected", [
    (datetime(2026, 12, 18, 9, 25), "9:25 首批预埋"),
    (datetime(2026, 12, 18, 9, 30), "9:30 第二批"),
    (datetime(2026, 12, 18, 9, 31), "9:30 批次续补"),
])
@pytest.mark.asyncio
async def test_tick_batch_label_matrix(monkeypatch, now, expected):
    intraday, _ex, _ctx = _tick_stub(monkeypatch)
    r = await intraday._run_async(now=now)
    assert r["morning_deferred_batch"] == expected


@pytest.mark.asyncio
async def test_tick_input_codes_normalized_deduped_and_cost_fallback(monkeypatch):
    """codes = 持仓代码 + 目标代码，归一化后去重排序；成本缺时用现价兜底。"""
    from web.backend.job_scripts.intraday_book import IntradayBook

    ex = FakeExecutor(
        positions=[
            {"code": "600000.SH", "volume": 100, "can_use_volume": 100},
            {"code": "000001", "volume": 50, "can_use_volume": 50, "cost_price": 9.0},
        ],
        prices={"600000": 12.0, "000001": 9.5, "511090": 100.0},
    )
    intraday, ex, _ctx = _tick_stub(
        monkeypatch, ex=ex,
        shadow={"trade_date": "2026-12-18",
                "holdings": [{"code": "600000"}, {"code": "511090"}]},
    )
    synced: list = []
    monkeypatch.setattr(
        IntradayBook, "sync",
        lambda self, code, volume, can_use, cost: synced.append((code, volume, can_use, cost)),
    )
    opened: list = []
    monkeypatch.setattr(IntradayBook, "on_open",
                        lambda self, prices, day: opened.append(day))
    codes_seen: list = []
    orig_get_price_map = ex.get_price_map

    def _price_map(codes):
        codes_seen.append(list(codes))
        return orig_get_price_map(codes)

    monkeypatch.setattr(ex, "get_price_map", _price_map)
    await intraday._run_async(now=datetime(2026, 12, 18, 9, 20))
    assert codes_seen[0] == sorted(set(codes_seen[0]))
    assert set(codes_seen[0]) == {"000001", "511090", "600000"}
    assert ("600000", 100, 100, 12.0) in synced  # 无 cost_price，用 prices 兜底
    assert ("000001", 50, 50, 9.0) in synced
    assert opened == ["2026-12-18"]


@pytest.mark.asyncio
async def test_tick_guards_reset_on_new_trade_day(monkeypatch):
    """按日守卫按 day 字符串判定：同日不重置，跨日全部重置并重建账本。"""
    intraday, _ex, ctx = _tick_stub(monkeypatch)
    await intraday._run_async(now=datetime(2026, 12, 18, 9, 15))
    assert intraday._guards.morning_auction_day == "2026-12-18"
    first_book = intraday._intraday_book
    await intraday._run_async(now=datetime(2026, 12, 21, 9, 15))
    assert intraday._guards.morning_auction_day == "2026-12-21"
    assert intraday._intraday_book is not first_book
    assert intraday._intraday_book_day == "2026-12-21"
    assert len(ctx.auctions) == 2


@pytest.mark.asyncio
async def test_tick_result_contract_on_shadow_missing(monkeypatch):
    """影子账缺失提前 return：12 个固定键齐全、子结果为 None、仍落报告。"""
    intraday, _ex, ctx = _tick_stub(monkeypatch)
    monkeypatch.setattr(
        intraday, "load_shadow_for_calendar_day",
        lambda day, **kw: ({}, f"缺少当天（{day}）的影子账快照"),
    )
    r = await intraday._run_async(now=datetime(2026, 12, 18, 10, 0))
    assert r["status"] == "error" and "缺少当天" in r["error"]
    for key in ("morning_auction", "morning_broker_check",
                "morning_deferred_buys", "noon_resubmit", "tail_hedge"):
        assert r[key] is None
    for key in ("task", "trade_date", "sells", "orders_submitted",
                "actions", "orders", "error"):
        assert key in r
    assert "morning_deferred_batch" not in r
    assert len(ctx.reports) == 1 and "执行状态：error" in ctx.reports[0][2]


@pytest.mark.asyncio
async def test_latest_market_day_excludes_execution_day_for_backfill(monkeypatch):
    """补跑历史交易日时，行情库通常已经有执行日当天乃至之后的行情；
    新鲜度校验只能比"执行日开盘前可得的最新行情日"（严格早于执行日），
    否则 signal_trade_date 必然被判成过旧，早盘报单整批被拒、当日无订单。
    """
    from zstock.data_management.stores import market_store

    morning = _load("morning_0927")
    calls = []

    async def _latest(period="D", before=None):
        calls.append({"period": period, "before": before})
        return "2026-12-17"

    monkeypatch.setattr(market_store, "latest_trade_date", _latest)

    assert await morning._latest_market_day("2026-12-18") == "2026-12-17"
    assert calls[-1] == {"period": "D", "before": "2026-12-18"}

    # 不传 before（实时运行 / CLI）仍是原来的"全库最大行情日"口径。
    assert await morning._latest_market_day() == "2026-12-17"
    assert calls[-1] == {"period": "D", "before": None}


@pytest.mark.asyncio
async def test_morning_market_day_scope_only_changes_for_backfill(monkeypatch):
    """定时任务核心不变量：实时路径调用 _latest_market_day 不传 before（原口径）；
    只有补跑（submit_to_broker=False）才传执行日标签。调度器无参调用 run()，
    默认 submit_to_broker=True，行情日新鲜度校验与本次改动前完全一致。"""
    from zstock.data_management.stores import market_store

    morning = _load("morning_0927")

    async def _latest(period="D", before=None):
        return "2026-12-17"

    monkeypatch.setattr(market_store, "latest_trade_date", _latest)
    calls = []

    real = morning._latest_market_day

    async def _spy(before: str = ""):
        calls.append(before)
        return await real(before)

    monkeypatch.setattr(morning, "_latest_market_day", _spy)
    assert await morning._latest_market_day("2026-12-18") == "2026-12-17"
    assert await morning._latest_market_day() == "2026-12-17"
    assert calls == ["2026-12-18", ""]
    # run() 无参 → _run_async 默认 submit_to_broker=True → 传空串（原口径）
    assert inspect.signature(morning._run_async).parameters["submit_to_broker"].default is True


def test_postmarket_backfill_bounds_health_logs_to_trade_date(tmp_path, monkeypatch):
    """补跑历史交易日时，系统日志必须按目标自然日过滤；不能用
    datetime.now()-lookback 窗口（会读到运行当天日志、漏掉目标日全天）。
    定时/立即跑（day=None）仍保持原 lookback 窗口口径，实时行为不变。
    """
    pm = _load("postmarket_1800")
    monkeypatch.setattr(pm, "sync_stockdb_data", lambda day=None: {"ok": True, "noop_verified": True})
    monkeypatch.setattr(pm, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(pm, "collect_task_states", lambda day=None: {})
    monkeypatch.setattr(pm, "collect_today_orders", lambda day=None: {
        "available": True, "total": 0, "by_status": {}, "by_direction": {},
        "bond_bought": 0, "items": [],
    })
    monkeypatch.setattr(pm, "collect_shadow_snapshot", lambda day=None: {
        "available": True, "trade_date": "2026-12-18", "holdings": [], "error": None,
    })
    seen = []

    def _health(**kw):
        seen.append(kw)
        return {"web_backend_errors": {"available": True, "lines": []},
                "qmt_bridge": {"available": True, "events": []}}

    monkeypatch.setattr("zstock.monitor_management.collectors.collect_system_health", _health)
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_news",
                        lambda **kw: {"available": True, "items": []})
    monkeypatch.setattr(pm, "_load_config", lambda: {
        "risk_alert_threshold": "medium", "news_limit": 20, "log_lookback_hours": 12,
    })

    now = datetime(2026, 12, 18, 18, 0)
    pm._run_collected(now, use_llm=False, push=False, day="2026-12-18")
    assert seen[-1] == {"log_date": "2026-12-18"}
    # prompt/reports 的时间戳也按目标交易日，不写运行当天。
    prompt = json.loads((tmp_path / "2026-12-18.json").read_text(encoding="utf-8"))["prompt"]
    assert prompt.startswith("# 盘后复盘 2026-12-18 18:00")

    seen.clear()
    pm._run_collected(now, use_llm=False, push=False)
    assert seen[-1] == {"lookback_hours": 12}


def test_postmarket_build_prompt_honours_as_of():
    """盘后 prompt 标题可用 as_of 覆盖，补跑时不显示 datetime.now()。"""
    pm = _load("postmarket_1800")
    prompt = pm.build_prompt(
        {}, {"available": True, "total": 0},
        {"web_backend_errors": {"available": True, "lines": []}},
        {"available": True, "items": []},
        as_of=datetime(2026, 12, 18, 18, 0),
    )
    assert prompt.startswith("# 盘后复盘 2026-12-18 18:00")


def test_postmarket_backfill_skips_realtime_news_and_marks_state_snapshot(tmp_path, monkeypatch):
    """补跑历史日时实时快讯要跳过并写成口径声明（不是故障），调度状态
    要标注为单份最新快照；定时/立即跑仍正常抓取快讯（backfill=False）。
    """
    pm = _load("postmarket_1800")
    monkeypatch.setattr(pm, "sync_stockdb_data", lambda day=None: {"ok": True, "noop_verified": True})
    monkeypatch.setattr(pm, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(pm, "collect_task_states", lambda day=None: {})
    monkeypatch.setattr(pm, "collect_today_orders", lambda day=None: {
        "available": True, "total": 0, "by_status": {}, "by_direction": {},
        "bond_bought": 0, "items": [],
    })
    monkeypatch.setattr(pm, "collect_shadow_snapshot", lambda day=None: {
        "available": True, "trade_date": "2026-12-18", "holdings": [], "error": None,
    })
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_system_health",
                        lambda **kw: {"web_backend_errors": {"available": True, "lines": []},
                                      "qmt_bridge": {"available": True, "events": []}})
    news_calls = []

    def _news(**kw):
        news_calls.append(kw)
        return {"available": False, "skipped": True, "items": [],
                "error": "补跑历史日不采集实时快讯（akshare 仅提供最新快讯，避免前视偏差）"}

    monkeypatch.setattr("zstock.monitor_management.collectors.collect_news", _news)
    monkeypatch.setattr(pm, "_load_config", lambda: {
        "risk_alert_threshold": "medium", "news_limit": 20, "log_lookback_hours": 12,
    })

    now = datetime(2026, 12, 18, 18, 0)
    pm._run_collected(now, use_llm=False, push=False, day="2026-12-18")
    assert news_calls[-1]["backfill"] is True
    prompt = json.loads((tmp_path / "2026-12-18.json").read_text(encoding="utf-8"))["prompt"]
    assert "补跑历史日不采集实时快讯" in prompt
    assert "⚠️ 拿不到新闻" not in prompt
    assert "调度状态文件为单份最新快照" in prompt

    news_calls.clear()
    pm._run_collected(now, use_llm=False, push=False)
    assert news_calls[-1]["backfill"] is False


# ---------- 补跑跳过 QMT 报单（只影响手动补跑，不动定时/立即跑） ----------
def test_tick_skip_qmt_orders_is_opt_in_and_scheduler_uses_default(monkeypatch):
    """定时调度器与「立即跑」都无参调用 run()，默认必须是 False。"""
    import inspect

    intraday = _load("intraday_0930")
    assert inspect.signature(intraday.run).parameters["skip_qmt_orders"].default is False
    assert inspect.signature(intraday._run_async).parameters["skip_qmt_orders"].default is False
    assert intraday.scheduler._executor is intraday.run


@pytest.mark.asyncio
async def test_tick_default_path_runs_auction(monkeypatch):
    """默认路径（定时/立即跑）在 9:15 照常触发集合竞价报单，护栏不能被绕过。"""
    intraday, ex, ctx = _tick_stub(monkeypatch)
    r = await intraday._run_async(now=datetime(2026, 12, 17, 9, 15))
    assert r["status"] == "ok"
    assert r["qmt_orders_skipped"] is False
    assert len(ctx.auctions) == 1
    assert r["morning_auction"]["status"] == "ok"


@pytest.mark.asyncio
async def test_tick_backfill_skips_every_qmt_order_path(monkeypatch):
    """补跑模式在 9:15 / 14:00 / 14:55 各窗口都不报单、不撤单、不发核对告警，
    但读持仓/行情、轮询回报与落报告仍按原样执行。9:15 唯一变化：集合竞价以
    dry-run 方式生成订单并落库（submit_to_broker=False），绝不向 QMT 报单。"""
    intraday, ex, ctx = _tick_stub(monkeypatch)
    for at in (datetime(2026, 12, 17, 9, 15),
               datetime(2026, 12, 17, 14, 0),
               datetime(2026, 12, 17, 14, 55)):
        r = await intraday._run_async(now=at, skip_qmt_orders=True)
        assert r["status"] == "ok"
        assert r["qmt_orders_skipped"] is True
        # 风控卖出单仍不生成；集合竞价单由 dry-run 管线落库（桩里不计入 applied）
        assert r["orders_submitted"] == 0 and r["orders"] == []
        assert "跳过全部 QMT 报单" in r["message"]
    # 9:15 集合竞价走 dry-run（只落库不报单）；其它 QMT 路径全部跳过
    assert len(ctx.auctions) == 1 and ctx.auctions[0][0] == "2026-12-17"
    assert ctx.auctions[0][3] is False  # submit_to_broker=False
    assert ctx.checks == []
    assert ctx.buys == [] and ctx.noons == [] and ctx.tails == []
    assert ctx.alerts == []
    assert ex.submitted == [] and ex.cancelled == []
    assert "submit_order" not in ctx.seq and "cancel_order" not in ctx.seq
    # 读取类调用保留：补跑仍按目标日影子账算决策并留痕
    assert "get_positions" in ctx.seq and "get_price_map" in ctx.seq
    assert "poll" in ctx.seq
    assert len(ctx.reports) == 3


@pytest.mark.asyncio
async def test_tick_backfill_with_risk_sell_actions_still_no_orders(monkeypatch, caplog):
    """补跑模式即便 on_prices 给出有效风控卖出动作，也只留决策日志、绝不报单。"""
    from web.backend.job_scripts.intraday_book import IntradayBook

    intraday, ex, ctx = _tick_stub(monkeypatch)
    monkeypatch.setattr(IntradayBook, "on_prices", lambda self, now, prices: [
        {"code": "600000", "volume": 100, "price": 12.0, "reason": "止盈"},
    ])
    with caplog.at_level("INFO"):
        r = await intraday._run_async(
            now=datetime(2026, 12, 17, 10, 0), skip_qmt_orders=True
        )
    assert r["status"] == "ok"
    assert r["sells"] == 0 and r["orders"] == []
    assert ex.submitted == [] and "submit_order" not in ctx.seq
    assert "补跑模式：跳过 1 个风控卖出动作的 QMT 报单" in caplog.text


@pytest.mark.asyncio
async def test_tick_backfill_auction_reports_generated_orders(monkeypatch):
    """补跑 9:15：dry-run 集合竞价返回的 orders_generated 要带进 result 与报告，
    即使 QMT 一笔没报，也要看得出 MongoDB 里生成了几笔订单。"""
    intraday, ex, ctx = _tick_stub(monkeypatch, auction={
        "status": "ok", "target_count": 2, "orders_submitted": 0,
        "orders_reused": 0, "orders_deferred": 0, "orders_generated": 2,
        "submission_skipped": True, "qmt_submitted": False,
        "qmt_skip_note": "补跑模式：订单已落库，跳过 QMT 报单", "error": None,
    })
    r = await intraday._run_async(
        now=datetime(2026, 12, 17, 9, 15), skip_qmt_orders=True
    )
    assert r["status"] == "ok" and r["orders_generated"] == 2
    assert "已生成并落库 2 笔订单" in r["message"]
    assert ctx.auctions[0][3] is False
    assert ex.submitted == []  # 没有任何真实 QMT 委托
    report = ctx.reports[0][2]
    assert "生成=2" in report and "qmt_submitted=false" in report


# ---------- 2026-12-21 补发逻辑硬缺陷回归 ----------
def test_deferred_buy_exhausted_created_hard_failures():
    """created 订单也受硬失败上限约束；等回款的 deferred 次数不算硬失败。"""
    from web.backend.job_scripts.morning_deferred_buys import exhausted_hard_failures

    doc = {"status": "created", "xt_order_id": None, "deferred_attempts": 9,
           "last_hard_failure": 3}
    assert exhausted_hard_failures(doc)
    assert not exhausted_hard_failures({**doc, "last_hard_failure": 2})
    assert not exhausted_hard_failures(
        {"status": "created", "xt_order_id": None, "deferred_attempts": 9,
         "last_hard_failure": 0}
    )


def test_deferred_buy_cash_wait_not_hard_failure_text():
    from web.backend.job_scripts.morning_deferred_buys import _is_hard_failure_text

    assert not _is_hard_failure_text(
        "511260 买单推迟：第 1 批约需 356060 元，可用现金 8065 元（等待卖单回款）"
    )
    assert not _is_hard_failure_text(
        "511260 买单未提交：第 1 批约需 356060 元，账户可用现金仅 8065 元"
        "（卖单回款可能尚未到账或已被冻结）"
    )
    assert _is_hard_failure_text("600000 未提交/拒绝")


@pytest.mark.asyncio
async def test_deferred_buy_cash_wait_is_partial_not_hard(monkeypatch):
    from datetime import datetime
    from web.backend.job_scripts import morning_deferred_buys as mdb
    import web.backend.job_scripts._base as base

    pending = [{"order_id": "20261221-511260-B", "status": "created", "direction": "buy",
                "stock_code": "511260", "volume": 2600, "price": 136.9}]

    class Strategy:
        async def execute_with_strategy(self, orders, executor, strategy=None):
            return {"submitted": 0, "reused": 0, "deferred": 1, "failed": 0,
                    "failure_details": ["511260 买单推迟：第 1 批约需 356k 元，可用现金 8065 元"]}

    monkeypatch.setattr(base, "execution_strategy_for_shadow_live", lambda **kw: Strategy())
    db = _FakeDBForDeferred(
        {"20261221-511260-B": {"deferred_attempts": 0}}
    ).install(monkeypatch)
    out = await mdb.submit_deferred_morning_buys(
        _FakeExecForDeferred(db, orders=pending), "2026-12-21",
        now=datetime(2026, 12, 21, 10, 16),
    )
    assert out["status"] == "partial" and out["deferred"] == 1
    patch = db.update_calls[-1][2]
    assert patch.get("deferred_attempts") == 1
    assert "last_hard_failure" not in patch


@pytest.mark.asyncio
async def test_tick_window_end_retries_if_submit_raises(monkeypatch):
    """11:30 终局补发抛异常时不能提前置 complete_day，下一拍还要能再试。"""
    mdb = _load("morning_deferred_buys")
    monkeypatch.setattr(mdb, "list_pending_morning_buy_orders",
                        lambda docs, day: [{"order_id": "X"}])
    intraday, _ex, ctx = _tick_stub(monkeypatch)

    async def _boom(executor, day, now=None):
        raise RuntimeError("补发异常")

    monkeypatch.setattr(intraday, "submit_deferred_morning_buys", _boom)
    r = await intraday._run_async(now=datetime(2026, 12, 18, 11, 30))
    assert r["status"] == "error" and "补发异常" in r["error"]
    assert intraday._guards.morning_buy_complete_day == ""
    assert intraday._guards.morning_buy_unresolved_alert_day == ""
    # 下一拍补发恢复：仍会尝试并收口
    ctx2 = ctx
    async def _ok(executor, day, now=None):
        ctx2.buys.append((executor, day, now))
        return {"status": "unresolved", "pending_buys": 1, "submitted": 0,
                "reused": 0, "failed": 0, "order_ids": ["X"], "error": "窗口结束"}
    monkeypatch.setattr(intraday, "submit_deferred_morning_buys", _ok)
    r2 = await intraday._run_async(now=datetime(2026, 12, 18, 11, 31))
    assert r2["morning_deferred_buys"]["status"] == "unresolved"
    assert intraday._guards.morning_buy_complete_day == "2026-12-18"
    assert len(ctx.buys) == 1


def test_morning_broker_check_excludes_deferred_created_buy():
    """9:15 现金不足推迟的 created 买单不应被 9:30 核对误报为未进柜台。"""
    from web.backend.job_scripts.morning_broker_check import _morning_order_ids

    docs = [
        {"order_id": "20261221-511090-S", "status": "pending", "xt_order_id": -1},
        {"order_id": "20261221-511260-B", "status": "created"},
    ]
    assert _morning_order_ids(docs, "2026-12-21") == ["20261221-511090-S"]


# ---------- 2026-12-21 改动行覆盖率补强 ----------
def test_intraday_guard_state_path_uses_output_root():
    intraday = _load("intraday_0930")
    from web.backend.job_scripts import _base

    path = intraday._guard_state_path("2026-12-21")
    assert path == _base.OUTPUT_ROOT / "intraday" / "guards_2026-12-21.json"


def test_intraday_guard_state_roundtrip(tmp_path, monkeypatch):
    """守卫状态落盘/恢复：只持久化当天的已收口日期，其它日期过滤为空。"""
    from web.backend.job_scripts.intraday_0930 import _IntradayDayGuards

    intraday = _load("intraday_0930")
    day = "2026-12-21"
    path = tmp_path / f"guards_{day}.json"
    monkeypatch.setattr(intraday, "_guard_state_path", lambda d: path)
    monkeypatch.setattr(intraday, "_guards", _IntradayDayGuards())
    intraday._guards.morning_check_day = day
    intraday._guards.morning_buy_925_day = day
    intraday._guards.morning_buy_complete_day = "2026-12-20"  # 非当天 → 不保存

    intraday._save_guard_state(day)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["morning_check_day"] == day
    assert payload["morning_buy_925_day"] == day
    assert payload["morning_buy_complete_day"] == ""

    monkeypatch.setattr(intraday, "_guards", _IntradayDayGuards())
    intraday._load_guard_state(day)
    assert intraday._guards.morning_check_day == day
    assert intraday._guards.morning_buy_925_day == day
    assert intraday._guards.morning_buy_complete_day == ""

    # 缺键 / 空值不覆盖当前值
    path.write_text(
        json.dumps({"noon_resubmit_day": "", "tail_hedge_day": day}),
        encoding="utf-8",
    )
    intraday._load_guard_state(day)
    assert intraday._guards.tail_hedge_day == day
    assert intraday._guards.noon_resubmit_day == ""


def test_intraday_guard_state_clears_stale_day_on_new_calendar_day(monkeypatch, tmp_path):
    intraday = _load("intraday_0930")
    intraday._guards.morning_auction_day = "2026-12-20"
    missing = tmp_path / "nope.json"
    monkeypatch.setattr(intraday, "_guard_state_path", lambda d: missing)
    intraday._load_guard_state("2026-12-21")
    assert intraday._guards.morning_auction_day == ""


def test_intraday_guard_state_ignores_bad_files_and_save_failure(
    tmp_path, monkeypatch, caplog
):
    from web.backend.job_scripts.intraday_0930 import _IntradayDayGuards

    intraday = _load("intraday_0930")
    day = "2026-12-21"
    path = tmp_path / "guards.json"
    monkeypatch.setattr(intraday, "_guard_state_path", lambda d: path)
    monkeypatch.setattr(intraday, "_guards", _IntradayDayGuards())

    path.write_text("{bad json", encoding="utf-8")
    intraday._load_guard_state(day)  # 损坏 JSON 忽略
    path.write_text(json.dumps(["not", "dict"]), encoding="utf-8")
    intraday._load_guard_state(day)  # 非 dict 忽略
    assert intraday._guards.morning_check_day == ""

    def _boom(d):
        raise OSError("disk full")

    monkeypatch.setattr(intraday, "_guard_state_path", _boom)
    with caplog.at_level("WARNING"):
        intraday._save_guard_state(day)  # 写失败只告警，不抛
    assert "守卫状态保存失败" in caplog.text


def test_deferred_buy_helper_edges_for_coverage():
    from web.backend.job_scripts.morning_deferred_buys import (
        _is_hard_failure_text,
        exhausted_hard_failures,
    )

    assert not exhausted_hard_failures(
        {"status": "created", "xt_order_id": None, "last_hard_failure": "bad"}
    )
    assert not exhausted_hard_failures(
        {"status": "pending", "xt_order_id": None, "last_hard_failure": 9}
    )
    assert exhausted_hard_failures(
        {"status": "failed", "xt_order_id": None, "last_hard_failure": 3}
    )
    assert exhausted_hard_failures(
        {"status": "failed", "xt_order_id": None, "deferred_attempts": 4}
    )
    assert not exhausted_hard_failures(
        {"status": "failed", "xt_order_id": None, "deferred_attempts": 2}
    )
    assert not exhausted_hard_failures(
        {"status": "failed", "xt_order_id": None,
         "last_hard_failure": None, "deferred_attempts": "bad"}
    )
    assert _is_hard_failure_text("") is False
    assert _is_hard_failure_text("511260 买单未提交：账户可用现金仅 8065 元") is False
    assert _is_hard_failure_text("600000 柜台拒绝") is True


@pytest.mark.asyncio
async def test_deferred_submit_resets_failed_parent_before_resubmit(monkeypatch):
    from datetime import datetime
    from web.backend.job_scripts import morning_deferred_buys as mdb
    import web.backend.job_scripts._base as base

    pending = [{"order_id": "20261221-511260-B", "status": "failed",
                "direction": "buy", "stock_code": "511260",
                "volume": 100, "price": 136.9}]

    class Strategy:
        async def execute_with_strategy(self, orders, executor, strategy=None):
            return {"submitted": 1, "reused": 0, "deferred": 0, "failed": 0,
                    "failure_details": []}

    monkeypatch.setattr(base, "execution_strategy_for_shadow_live", lambda **kw: Strategy())
    db = _FakeDBForDeferred(
        {"20261221-511260-B": {"status": "failed"}}
    ).install(monkeypatch)
    out = await mdb.submit_deferred_morning_buys(
        _FakeExecForDeferred(db, orders=pending), "2026-12-21",
        now=datetime(2026, 12, 21, 10, 16),
    )
    assert out["status"] == "ok"
    assert db.orders["20261221-511260-B"]["status"] == "created"
    assert any(
        fields.get("status") == "created"
        for _m, _oid, fields in db.update_calls
    )


def test_read_tail_web_backend_only_task_logger_lines(tmp_path):
    """logs/web_backend/<日期>.log 兜底预览不能把复盘正文里的「夜跑/盘前」字样当成任务日志。"""
    from web.backend.routers import jobs

    log = tmp_path / "web_backend" / "2026-12-21.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        "\n".join([
            '2026-12-21 18:00:05 INFO web.backend.job_scripts.postmarket_1800: '
            '"summary": "夜间计算任务未运行，8:00盘前体检失败"',
            "2026-12-21 20:00:01 INFO zstock.data_management.script.nightly_pipeline: "
            "每晚流水线开始",
            "2026-12-21 20:00:02 INFO web.backend.job_scripts._base: "
            "20:00夜间计算任务执行结束 status=ok",
        ]),
        encoding="utf-8",
    )
    lines = jobs._read_tail(log, 10)
    assert len(lines) == 2
    assert all("postmarket_1800" not in ln for ln in lines)
    assert any("每晚流水线开始" in ln for ln in lines)


def test_nightly_load_preserves_running_state_when_other_process_holds_lock(
    tmp_path, monkeypatch
):
    """import/CLI 进程读到 running 且夜跑锁仍被存活进程持有时，不能改写 state。"""
    from web.backend.job_scripts import nightly_2000

    state = tmp_path / "scheduler_state.json"
    original = {
        "enabled": True,
        "task_name": "ZStockNightlyPipeline",
        "hour": 20,
        "minute": 0,
        "last_run": "2026-12-21 20:00:00",
        "last_status": "running",
        "last_message": "nightly_pipeline 执行中",
        "next_run": "2026-12-21 20:00:00",
    }
    state.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", state)
    monkeypatch.setattr(
        nightly_2000.NightlyScheduler, "_other_process_running",
        staticmethod(lambda: True),
    )
    sched = nightly_2000.NightlyScheduler()
    # 本进程不以 running=True 永久占位（否则另一进程结束后定时循环被永久挡住）
    assert sched.running is False
    assert sched._live_elsewhere is True
    assert sched.status()["status"] == "Running"
    assert json.loads(state.read_text(encoding="utf-8")) == original


def test_nightly_load_resets_running_when_no_live_lock(tmp_path, monkeypatch):
    from web.backend.job_scripts import nightly_2000

    state = tmp_path / "scheduler_state.json"
    state.write_text(json.dumps({
        "enabled": True, "hour": 20, "minute": 0,
        "last_run": "2026-12-21 20:00:00", "last_status": "running",
        "last_message": "nightly_pipeline 执行中",
        "next_run": "2026-12-21 20:00:00",
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", state)
    monkeypatch.setattr(
        nightly_2000.NightlyScheduler, "_other_process_running",
        staticmethod(lambda: False),
    )
    sched = nightly_2000.NightlyScheduler()
    assert sched.last_status == "error"
    assert "中断" in sched.last_message


# ---------- 2026-12-21 补发买单：资金腿失败止损 + 未提交单不参与撤挂 ----------
def test_funding_source_state_classification():
    from web.backend.job_scripts import morning_deferred_buys as mdb

    day = "2026-12-21"
    assert mdb.funding_source_state([], day) == "none"
    assert mdb.funding_source_state([
        {"order_id": "20261221-511090-S", "direction": "sell", "status": "rejected",
         "xt_order_id": -1},
    ], day) == "dead"
    assert mdb.funding_source_state([
        {"order_id": "20261221-511090-S", "direction": "sell", "status": "pending",
         "xt_order_id": -1},
        {"order_id": "20261221-511260-S", "direction": "sell", "status": "rejected"},
    ], day) == "live"
    assert mdb.funding_source_state([
        {"order_id": "20261221-511090-S", "direction": "sell", "status": "filled",
         "xt_order_id": 123},
    ], day) == "filled"
    # 别的交易日的卖单不算今天回款来源
    assert mdb.funding_source_state([
        {"order_id": "20261218-511090-S", "direction": "sell", "status": "pending",
         "xt_order_id": -1, "created_at": "2026-12-18T09:15:00+08:00"},
    ], day) == "none"


@pytest.mark.asyncio
async def test_deferred_buy_dead_funding_sell_marks_failed_and_stops(monkeypatch):
    """卖单已拒单、无在途卖单回款时：买单不能每拍空等现金，直接标失败并告警一次。"""
    from datetime import datetime
    from web.backend.job_scripts import morning_deferred_buys as mdb
    import web.backend.job_scripts._base as base

    day = "2026-12-21"
    pending_buy = {"order_id": "20261221-511260-B", "status": "created",
                   "direction": "buy", "stock_code": "511260",
                   "volume": 2600, "price": 136.9,
                   "created_at": "2026-12-21T09:15:03+08:00"}
    dead_sell = {"order_id": "20261221-511090-S", "status": "rejected",
                 "direction": "sell", "stock_code": "511090",
                 "volume": 2900, "price": 123.96, "xt_order_id": -1,
                 "created_at": "2026-12-21T09:15:03+08:00"}

    class Strategy:
        async def execute_with_strategy(self, orders, executor, strategy=None):
            return {"submitted": 0, "reused": 0, "deferred": 1, "failed": 0,
                    "failure_details": [
                        "511260 买单推迟：第 1 批约需 356060 元，可用现金 8065 元"
                    ]}

    sent = []

    async def _alert(text):
        sent.append(text)

    monkeypatch.setattr(mdb, "_alert_resubmit_issue", _alert)
    monkeypatch.setattr(base, "execution_strategy_for_shadow_live",
                        lambda **kw: Strategy())
    monkeypatch.setattr(mdb, "load_shadow_weights", lambda d: {})
    mdb._unfunded_alert_day = ""
    db = _FakeDBForDeferred({
        "20261221-511260-B": {"status": "created", "deferred_attempts": 0},
    }).install(monkeypatch)
    ex = _FakeExecForDeferred(db, orders=[pending_buy, dead_sell])
    out = await mdb.submit_deferred_morning_buys(
        ex, day, now=datetime(2026, 12, 21, 10, 16)
    )
    assert out["status"] == "unresolved"
    assert out["unfunded_order_ids"] == ["20261221-511260-B"]
    assert "20261221-511260-B" in out["exhausted_order_ids"]
    patch = db.update_calls[-1][2]
    assert patch["status"] == "failed" and patch["funding_failed"] is True
    assert "无在途卖单回款" in patch["rejection_reason"]
    assert patch["deferred_attempts"] == 1
    assert len(sent) == 1 and "无资金补发" in sent[0]

    # 库里已标 funding_failed：下一拍不再捞它重试，也不再重复告警
    pending_buy["status"] = "failed"
    pending_buy["funding_failed"] = True
    out2 = await mdb.submit_deferred_morning_buys(
        ex, day, now=datetime(2026, 12, 21, 10, 17)
    )
    assert out2["status"] == "skipped"
    assert len(sent) == 1


def test_rows_from_docs_skips_unsubmitted_created_and_failed():
    """从未提交到券商的 created/failed 买单（无 xt_order_id）不参与午盘/盘尾撤挂。"""
    base = _load("_base")
    today = datetime.now().strftime("%Y-%m-%d")
    docs = [
        {"order_id": "U1", "code": "511260", "status": "created", "volume": 2600,
         "direction": "buy", "xt_order_id": None,
         "created_at": f"{today}T09:15:03+08:00"},
        {"order_id": "U2", "code": "511260", "status": "failed", "volume": 2600,
         "direction": "buy", "funding_failed": True, "xt_order_id": None,
         "created_at": f"{today}T09:15:03+08:00"},
        {"order_id": "P1", "code": "511090", "status": "pending", "volume": 100,
         "direction": "sell", "xt_order_id": -1,
         "created_at": f"{today}T09:15:03+08:00"},
    ]
    rows = base._rows_from_docs(docs)
    assert [r["order_id"] for r in rows] == ["P1"]


# ---------- 2026-12-21 review 修复：资金腿判定 / 补跑状态隔离 / 夜跑收口 ----------
def test_funding_source_state_not_dead_on_uncertain_or_partial_sell():
    """cancel_failed / submitting / submit_unknown / 部分成交都不能判成 dead。"""
    from web.backend.job_scripts import morning_deferred_buys as mdb

    day = "2026-12-21"
    base_sell = {"order_id": "20261221-511090-S", "direction": "sell"}
    # 撤单失败：卖单可能仍在场继续成交，不能终止补发买单
    assert mdb.funding_source_state(
        [{**base_sell, "status": "cancel_failed", "xt_order_id": 11}], day
    ) == "live"
    # 提交中/提交结果未知：可能已到 QMT，即使没有 xt_order_id 也要算在途
    assert mdb.funding_source_state(
        [{**base_sell, "status": "submitting"}], day
    ) == "live"
    assert mdb.funding_source_state(
        [{**base_sell, "status": "submit_unknown"}], day
    ) == "live"
    # 顶层退回 created 但委托台账里是 submit_unknown → 仍可能成交
    assert mdb.funding_source_state(
        [{**base_sell, "status": "created",
          "commissions": [{"status": "submit_unknown", "xt_order_id": None}]}], day
    ) == "live"
    # 已部分成交后撤单：有回款可能，至少算 filled 而不是 dead
    assert mdb.funding_source_state(
        [{**base_sell, "status": "cancelled", "filled_volume": 100}], day
    ) == "filled"
    assert mdb.funding_source_state(
        [{**base_sell, "status": "rejected",
          "commissions": [{"status": "filled", "filled_volume": 100}]}], day
    ) == "filled"
    # 委托台账里还有在途卖单，顶层却是 rejected → live 优先
    assert mdb.funding_source_state(
        [{**base_sell, "status": "rejected",
          "commissions": [{"status": "pending", "xt_order_id": -1}]}], day
    ) == "live"
    # 全部拒单/撤单/失败且无成交 → dead
    assert mdb.funding_source_state([
        {"order_id": "20261221-511090-S", "direction": "sell", "status": "rejected"},
        {"order_id": "20261221-511260-S", "direction": "sell", "status": "cancelled"},
    ], day) == "dead"
    # 仅 created（未提交）或未知状态：无法判断，不能判 dead
    assert mdb.funding_source_state(
        [{**base_sell, "status": "created"}], day
    ) == "none"
    assert mdb.funding_source_state(
        [{**base_sell, "status": "weird_status"}], day
    ) == "none"


@pytest.mark.asyncio
async def test_funding_source_state_live_sell_prevents_buy_marked_failed(monkeypatch):
    """卖单撤单失败（仍在场）时，现金不足买单只能继续等，不能标 funding_failed。"""
    from datetime import datetime
    from web.backend.job_scripts import morning_deferred_buys as mdb
    import web.backend.job_scripts._base as base

    day = "2026-12-21"
    pending_buy = {"order_id": "20261221-511260-B", "status": "created",
                   "direction": "buy", "stock_code": "511260",
                   "volume": 2600, "price": 136.9,
                   "created_at": "2026-12-21T09:15:03+08:00"}
    live_sell = {"order_id": "20261221-511090-S", "status": "cancel_failed",
                 "direction": "sell", "stock_code": "511090",
                 "volume": 2900, "price": 123.96, "xt_order_id": 11,
                 "created_at": "2026-12-21T09:15:03+08:00"}

    class Strategy:
        async def execute_with_strategy(self, orders, executor, strategy=None):
            return {"submitted": 0, "reused": 0, "deferred": 1, "failed": 0,
                    "failure_details": [
                        "511260 买单推迟：第 1 批约需 356060 元，可用现金 8065 元"
                    ]}

    async def _alert(text):
        return None

    monkeypatch.setattr(mdb, "_alert_resubmit_issue", _alert)
    monkeypatch.setattr(base, "execution_strategy_for_shadow_live",
                        lambda **kw: Strategy())
    monkeypatch.setattr(mdb, "load_shadow_weights", lambda d: {})
    db = _FakeDBForDeferred({
        "20261221-511260-B": {"status": "created", "deferred_attempts": 0},
    }).install(monkeypatch)
    ex = _FakeExecForDeferred(db, orders=[pending_buy, live_sell])
    out = await mdb.submit_deferred_morning_buys(
        ex, day, now=datetime(2026, 12, 21, 10, 16)
    )
    assert out["status"] == "partial"
    assert out["unfunded_order_ids"] == []
    patch = db.update_calls[-1][2]
    assert "funding_failed" not in patch and patch["deferred_attempts"] == 1
    assert all(
        (fields or {}).get("status") != "failed"
        for _m, _oid, fields in db.update_calls
    )


def test_intraday_backfill_isolates_live_guards_and_book(monkeypatch):
    """补跑（skip_qmt_orders=True）用独立守卫/账本，结束后原样恢复实盘状态。"""
    import web.backend.job_scripts.intraday_0930 as intraday
    from web.backend.job_scripts.intraday_0930 import _IntradayDayGuards

    live_guards = _IntradayDayGuards(morning_auction_day="2026-12-21",
                                     noon_resubmit_day="2026-12-21")
    live_book = object()
    monkeypatch.setattr(intraday, "_guards", live_guards)
    monkeypatch.setattr(intraday, "_intraday_book", live_book)
    monkeypatch.setattr(intraday, "_intraday_book_day", "2026-12-21")
    monkeypatch.setattr(intraday, "_load_env", lambda: None)
    # 恢复流程只在 live 路径读写守卫文件
    monkeypatch.setattr(intraday, "_load_guard_state",
                        lambda day: (_ for _ in ()).throw(AssertionError("backfill 不应读守卫文件")))
    monkeypatch.setattr(intraday, "_save_guard_state",
                        lambda day: (_ for _ in ()).throw(AssertionError("backfill 不应写守卫文件")))

    seen = {}

    def _fake_isolated(factory):
        seen["guards"] = intraday._guards
        seen["book"] = intraday._intraday_book
        seen["book_day"] = intraday._intraday_book_day
        # 模拟补跑过程改写独立状态
        intraday._guards.morning_auction_day = "2026-12-17"
        intraday._intraday_book = object()
        intraday._intraday_book_day = "2026-12-17"
        return {"status": "ok"}

    monkeypatch.setattr(intraday, "run_async_with_isolated_db", _fake_isolated)
    out = intraday.run(now=datetime(2026, 12, 17, 9, 15), skip_qmt_orders=True)
    assert out == {"status": "ok"}
    assert seen["guards"] is not live_guards and seen["book"] is None
    assert seen["book_day"] == ""
    # 实盘状态未被补跑污染
    assert intraday._guards is live_guards
    assert intraday._guards.morning_auction_day == "2026-12-21"
    assert intraday._intraday_book is live_book
    assert intraday._intraday_book_day == "2026-12-21"


def test_intraday_run_skips_when_another_run_holds_lock(monkeypatch):
    import web.backend.job_scripts.intraday_0930 as intraday

    monkeypatch.setattr(intraday, "_RUN_LOCK_TIMEOUT_SECONDS", 0.05)
    assert intraday._RUN_LOCK.acquire(blocking=False)
    try:
        out = intraday.run(now=datetime(2026, 12, 21, 10, 0))
        assert out["status"] == "skipped" and out["task"] == "intraday"
        assert "已有实例在执行" in out["error"]
        # 锁超时代表本拍漏跑，必须被调度收口判为失败而不是成功
        from web.backend.job_result import scheduler_execution_ok
        assert scheduler_execution_ok(out) is False
        out2 = intraday.run(now=datetime(2026, 12, 17, 9, 15), skip_qmt_orders=True)
        assert out2["status"] == "skipped" and out2["qmt_orders_skipped"] is True
        assert scheduler_execution_ok(out2) is False
    finally:
        intraday._RUN_LOCK.release()
    # 锁已释放，可正常再次获取
    assert intraday._RUN_LOCK.acquire(blocking=False)
    intraday._RUN_LOCK.release()


def test_intraday_run_releases_lock_on_exception(monkeypatch):
    import web.backend.job_scripts.intraday_0930 as intraday

    monkeypatch.setattr(intraday, "_load_env", lambda: None)
    monkeypatch.setattr(intraday, "_load_guard_state", lambda day: None)
    monkeypatch.setattr(intraday, "_save_guard_state", lambda day: None)
    monkeypatch.setattr(intraday, "run_async_with_isolated_db",
                        lambda factory: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        intraday.run(now=datetime(2026, 12, 21, 10, 0))
    assert intraday._RUN_LOCK.acquire(blocking=False)
    intraday._RUN_LOCK.release()


def test_finalize_intraday_status_noon_partial_only_ok_before_last_tick():
    import web.backend.job_scripts.intraday_0930 as intraday

    def _res(status="partial"):
        return {"status": "error", "error": "x",
                "noon_resubmit": {"status": status, "error": "撤单未确认"}}

    r1400 = _res()
    intraday._finalize_intraday_status(r1400, now=datetime(2026, 12, 18, 14, 0))
    assert r1400["status"] == "partial" and "撤单未确认" in r1400["error"]

    r1455 = _res()
    intraday._finalize_intraday_status(r1455, now=datetime(2026, 12, 18, 14, 55))
    assert r1455["status"] == "error"
    assert "已无后续拍次" in r1455["error"] and "撤单未确认" in r1455["error"]

    r_none = _res()
    intraday._finalize_intraday_status(r_none)
    assert r_none["status"] == "partial"

    ok = _res("ok")
    intraday._finalize_intraday_status(ok, now=datetime(2026, 12, 18, 14, 0))
    assert ok["status"] == "ok" and ok["error"] is None


def test_nightly_status_refreshes_after_other_process_finishes(tmp_path, monkeypatch):
    """另一进程结束并写好最终状态后，本进程应恢复 Ready 且能继续调度。"""
    from web.backend.job_scripts import nightly_2000

    state = tmp_path / "scheduler_state.json"
    state.write_text(json.dumps({
        "enabled": True, "hour": 20, "minute": 0,
        "last_run": "2026-12-21 20:00:00", "last_status": "running",
        "last_message": "nightly_pipeline 执行中",
        "next_run": "2026-12-21 20:00:00",
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", state)
    flag = {"running": True}
    monkeypatch.setattr(
        nightly_2000.NightlyScheduler, "_other_process_running",
        staticmethod(lambda: flag["running"]),
    )
    sched = nightly_2000.NightlyScheduler()
    assert sched.status()["status"] == "Running"

    # 另一进程正常收口：落盘 ok / 下一交易日 20:00
    flag["running"] = False
    state.write_text(json.dumps({
        "enabled": True, "hour": 20, "minute": 0,
        "last_run": "2026-12-21 20:05:00", "last_status": "ok",
        "last_message": "完成", "next_run": "2026-12-22 20:00:00",
    }, ensure_ascii=False), encoding="utf-8")
    info = sched.status()
    assert info["status"] == "Ready"
    assert info["last_status"] == "ok" and info["last_message"] == "完成"
    assert sched._live_elsewhere is False and sched.running is False
    # state 已按新状态刷新落盘
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["last_status"] == "ok" and saved["next_run"]


@pytest.mark.asyncio
async def test_nightly_execute_scheduled_does_not_double_run(tmp_path, monkeypatch):
    from web.backend.job_scripts import nightly_2000

    state = tmp_path / "scheduler_state.json"
    state.write_text(json.dumps({
        "enabled": True, "hour": 20, "minute": 0,
        "last_run": "", "last_status": None, "last_message": "",
        "next_run": "2026-12-21 20:00:00",
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", state)
    flag = {"running": True}
    monkeypatch.setattr(
        nightly_2000.NightlyScheduler, "_other_process_running",
        staticmethod(lambda: flag["running"]),
    )
    sched = nightly_2000.NightlyScheduler()
    called = []
    monkeypatch.setattr(nightly_2000.JobScheduler, "_execute_scheduled",
                        lambda self: _async_append(called))
    await sched._execute_scheduled()
    assert called == [] and sched._live_elsewhere is True
    # 锁释放后本轮只刷新状态、不执行（下一轮按新 next_run 判断）
    flag["running"] = False
    await sched._execute_scheduled()
    assert called == [] and sched._live_elsewhere is False


async def _async_append(called):
    called.append(1)


@pytest.mark.asyncio
async def test_nightly_run_now_rejects_when_other_process_running(tmp_path, monkeypatch):
    from web.backend.job_scripts import nightly_2000

    state = tmp_path / "scheduler_state.json"
    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", state)
    monkeypatch.setattr(
        nightly_2000.NightlyScheduler, "_other_process_running",
        staticmethod(lambda: True),
    )
    sched = nightly_2000.NightlyScheduler()
    out = await sched.run_now()
    assert out["accepted"] is False and "已在执行中" in out["message"]


@pytest.mark.asyncio
async def test_nightly_run_now_background_error_cleans_up(tmp_path, monkeypatch):
    from web.backend.job_scripts import nightly_2000

    state = tmp_path / "scheduler_state.json"
    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", state)
    monkeypatch.setattr(nightly_2000, "run_async_with_isolated_db",
                        lambda factory: (_ for _ in ()).throw(RuntimeError("失败")))
    monkeypatch.setattr(
        nightly_2000.NightlyScheduler, "_other_process_running",
        staticmethod(lambda: False),
    )
    sched = nightly_2000.NightlyScheduler()
    out = await sched.run_now(background=True)
    assert out["accepted"] is True
    # 提交后收口信号已被清掉，stop() 必须等后台任务结束
    await sched._bg_task
    assert sched.running is False
    assert sched.last_status == "error" and "失败" in sched.last_message
    assert sched._exec_done_event.is_set()


@pytest.mark.asyncio
async def test_nightly_execute_finalizes_state_before_alert_io(tmp_path, monkeypatch):
    """企微告警卡住不能把 running 粘住：状态收口/落盘/唤醒 stop 必须先完成。"""
    from web.backend.job_scripts import nightly_2000
    import zstock.monitor_management.alerts as alerts_mod

    state = tmp_path / "scheduler_state.json"
    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", state)
    monkeypatch.setattr(nightly_2000, "_ALERT_SEND_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(
        nightly_2000.NightlyScheduler, "_other_process_running",
        staticmethod(lambda: False),
    )
    monkeypatch.setattr("zstock.common.logging_setup.attach_file_log",
                        lambda name: tmp_path / f"{name}.log")

    async def _fake_run_nightly(args):
        return 1

    class _Args:
        errors = ["步骤失败"]

    monkeypatch.setattr("zstock.data_management.script.nightly_pipeline._parse_args",
                        lambda argv: _Args())
    monkeypatch.setattr("zstock.data_management.script.nightly_pipeline.run_nightly",
                        _fake_run_nightly)

    blocker = asyncio.Event()

    async def _hang_alert(content):
        await blocker.wait()

    async def _hang_flush():
        await blocker.wait()

    monkeypatch.setattr(alerts_mod, "send_alert_async", _hang_alert)
    monkeypatch.setattr(alerts_mod, "flush_current", _hang_flush)

    sched = nightly_2000.NightlyScheduler()
    sched._exec_done_event.clear()
    out = await asyncio.wait_for(sched._execute(claimed=True), timeout=3)
    assert out is None
    assert sched.running is False
    assert sched.last_status == "error"
    assert sched._exec_done_event.is_set()
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["last_status"] == "error"
    assert "步骤失败" in saved["last_message"]
    assert "失败 1 步" in saved["last_message"]


def test_postmarket_sync_stockdb_data_reuses_nightly_update(monkeypatch):
    """盘后复盘同步 stockdb 必须复用夜跑入口，不能有第二份更新/入库逻辑。"""
    pm = _load("postmarket_1800")
    calls = []
    ohlcv_calls = []
    flow_calls = []
    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_stockdb_update_sync",
        lambda day=None: calls.append(day) or {"ok": True, "manifest_updated": True},
    )
    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_ohlcv_sync_sync",
        lambda start, end: ohlcv_calls.append((start, end)) or {"ohlcv_rows": 5200},
    )
    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_capital_flow_sync_sync",
        lambda start, end: flow_calls.append((start, end)) or 4800,
    )
    out = pm.sync_stockdb_data("2026-12-22")
    assert calls == ["2026-12-22"]
    assert ohlcv_calls == [("2026-12-22", "2026-12-22")]
    assert flow_calls == [("2026-12-22", "2026-12-22")]
    assert out["ok"] is True and out["manifest_updated"] is True
    assert out["ohlcv"] == {"ohlcv_rows": 5200}
    assert out["capital_flow"] == 4800

    def _boom(day=None):
        raise RuntimeError("数据更新.exe 启动失败")

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_stockdb_update_sync", _boom
    )
    err = pm.sync_stockdb_data("2026-12-22")
    assert err["ok"] is False and "启动失败" in err["error"]

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_stockdb_update_sync",
        lambda day=None: {"ok": True},
    )

    def _ohlcv_boom(start, end):
        raise RuntimeError("sync_ohlcv 存在 3 个失败批次")

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_ohlcv_sync_sync",
        _ohlcv_boom,
    )
    err2 = pm.sync_stockdb_data("2026-12-22")
    assert err2["ok"] is False and "失败批次" in err2["error"]

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_ohlcv_sync_sync",
        lambda start, end: {"ohlcv_rows": 5200},
    )

    def _flow_boom(start, end):
        raise RuntimeError("资金流同步失败")

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline.run_capital_flow_sync_sync",
        _flow_boom,
    )
    err3 = pm.sync_stockdb_data("2026-12-22")
    assert err3["ok"] is False and "资金流同步失败" in err3["error"]


def test_nightly_sync_wrappers_use_isolated_storage_session():
    """Web「立即跑」外层可能已注入连接池，同步包装必须开隔离会话（ContextVar 覆盖）。"""
    from zstock.data_management.db import connection as conn
    from zstock.data_management.script import nightly_pipeline as np

    sentinel = object()
    token = conn._pool_override.set(sentinel)
    try:
        seen = np._run_isolated(lambda: asyncio.sleep(0, result=conn.get_pool()))
        assert seen is not sentinel
        assert conn._pool_override.get() is sentinel
    finally:
        conn._pool_override.reset(token)


def test_postmarket_runs_stockdb_sync_as_last_step(tmp_path, monkeypatch, caplog):
    """18:00 盘后复盘最后一个动作是同步 stockdb；失败要记进 failed_steps 并把最终状态标 error。"""
    pm = _load("postmarket_1800")
    monkeypatch.setattr(pm, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr("web.backend.daily_trading_summary._SUMMARY_DIR", tmp_path / "daily_summary")
    monkeypatch.setattr(pm, "collect_task_states", lambda day=None: {})
    monkeypatch.setattr(pm, "collect_today_orders", lambda day=None: {"available": True, "total": 0,
        "by_status": {}, "by_direction": {}, "bond_bought": 0})
    monkeypatch.setattr(pm, "collect_shadow_snapshot", lambda day=None: {
        "available": True, "trade_date": "2026-12-22", "holdings": [], "error": None,
    })
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_system_health",
                        lambda **kw: {"web_backend_errors": {"available": True, "lines": []},
                                      "qmt_bridge": {"available": True, "events": []}})
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_news",
                        lambda **kw: {"available": True, "items": []})
    monkeypatch.setattr(pm, "_load_config", lambda: {"risk_alert_threshold": "medium",
        "news_limit": 20, "log_lookback_hours": 12})
    calls = []

    def _sync(day=None):
        calls.append(day)
        return {"ok": False, "error": "sync failed"}

    monkeypatch.setattr(pm, "sync_stockdb_data", _sync)
    # 单测不依赖本机 QMT 桥的实时资金字段（非交易时段可能返回 total_value=0）
    monkeypatch.setattr("web.backend.daily_trading_summary._actual_portfolio_weights",
                        lambda day: {"available": True, "weights": {},
                                     "cash": 1000.0, "total_value": 1000.0, "error": None})
    with caplog.at_level("INFO"):
        result = pm._run_collected(datetime(2026, 12, 22, 18, 0), use_llm=False, push=False)
    assert calls == ["2026-12-22"]
    assert result["status"] == "error"
    assert "stockdb 同步失败" in result["message"]
    assert len(result["failed_steps"]) == 1
    assert result["failed_steps"][0]["step"] == "第七步"
    assert "sync failed" in result["failed_steps"][0]["reason"]
    assert "失败 1 步" in result["error"]
    assert "第七步开始：stockdb 数据同步" in caplog.text
    assert caplog.text.index("第六步开始：启动 stockdb 本地服务") < caplog.text.index("第七步开始：stockdb 数据同步")


def test_postmarket_any_step_failure_marks_error_with_step_reason(tmp_path, monkeypatch):
    """任一步失败最终都记 error，并留下失败步骤与原因；不依赖失败的后续步骤继续。"""
    pm = _load("postmarket_1800")
    monkeypatch.setattr("web.backend.job_scripts._base.OUTPUT_ROOT", tmp_path / "output")
    monkeypatch.setattr(pm, "OUTPUT_DIR", tmp_path / "output/postmarket")
    monkeypatch.setattr("web.backend.daily_trading_summary._SUMMARY_DIR", tmp_path / "daily_summary")
    monkeypatch.setattr(pm, "collect_task_states", lambda day=None: {})
    monkeypatch.setattr(pm, "collect_today_orders", lambda day=None: {
        "available": True, "total": 0, "by_status": {}, "by_direction": {}, "bond_bought": 0,
    })
    monkeypatch.setattr(pm, "collect_shadow_snapshot", lambda day=None: {
        "available": True, "trade_date": "2026-12-23", "holdings": [], "error": None,
    })
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_system_health",
                        lambda **kw: {"available": True, "web_backend_errors": {"available": True, "lines": []},
                                      "qmt_bridge": {"available": True, "events": []}})
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_news",
                        lambda **kw: {"available": True, "items": []})
    monkeypatch.setattr(pm, "_load_config", lambda: {"risk_alert_threshold": "medium",
        "news_limit": 20, "log_lookback_hours": 12})
    monkeypatch.setattr(pm, "sync_stockdb_data", lambda day=None: {"ok": True})

    # 让 _actual_portfolio_weights 返回 QMT 桥不可用，但其余采集正常。
    monkeypatch.setattr("web.backend.daily_trading_summary._actual_portfolio_weights",
                        lambda day: {"available": False, "weights": {}, "cash": 0.0,
                                     "total_value": 0.0,
                                     "error": "QMT 桥不可用（QMTUtil.connect() 返回 False）"})
    import unittest.mock as mock
    import web.backend.daily_reconciliation as daily_mod
    import web.backend.order_reconciliation as order_mod
    import web.backend.shadow_rebalance as shadow_mod
    save_recon = mock.Mock(return_value={"available": True, "trade_date": "2026-12-23"})
    recon_orders = mock.Mock(return_value={"available": True, "total": 0})
    monkeypatch.setattr(daily_mod, "save_daily_reconciliation", save_recon)
    monkeypatch.setattr(order_mod, "reconcile_today_orders", recon_orders)
    monkeypatch.setattr(shadow_mod, "reconcile_shadow_rebalance",
                        mock.Mock(return_value={"available": True}))

    result = pm._run_collected(datetime(2026, 12, 23, 18, 0), use_llm=False, push=False)
    assert result["status"] == "error"
    assert "失败 1 步" in result["error"]
    assert len(result["failed_steps"]) == 1
    assert result["failed_steps"][0]["step"] == "第五步"
    assert "QMT 桥不可用" in result["failed_steps"][0]["reason"]
    # 实盘取数失败阻断组合级对账落库，但不依赖实盘账户的订单回写照常执行
    assert recon_orders.call_count == 1
    assert save_recon.call_count == 0
    assert "实盘账户取数失败" in result["reconciliation_skipped"]
    day = datetime(2026, 12, 23, 18, 0).strftime("%Y-%m-%d")
    md = (tmp_path / "output/postmarket" / f"{day}.md").read_text(encoding="utf-8")
    assert "失败步骤（1 步）" in md and "QMT 桥不可用" in md


# ---------- 四个定时任务：同一失败原则 / 同一收口做法 ----------
def test_four_schedulers_all_share_failed_steps_contract():
    """四个常驻定时任务的 _execute 都走公共 apply_scheduled_result，并以 failed_steps 收口。"""
    import inspect

    base = _load("_base")
    for name in ("premarket_0800", "intraday_0930", "postmarket_1800", "nightly_2000"):
        sched = _load(name).scheduler
        src = inspect.getsource(type(sched)._execute)
        assert "apply_scheduled_result" in src, name
        assert sched.state_path.is_file(), name
        base.apply_scheduled_result(sched, {
            "status": "ok",
            "failed_steps": [{"step": "第一步", "name": "采集", "reason": "桥不可用"}],
        })
        assert sched.last_status == "error"
        assert "失败 1 步：第一步 采集：桥不可用" == sched.last_message


@pytest.mark.asyncio
async def test_premarket_scheduler_status_uses_shared_failed_steps(tmp_path, monkeypatch):
    """盘前体检执行体输出 failed_steps 时，状态栏直接复用统一文案。"""
    from web.backend.job_scripts import premarket_0800

    sched = premarket_0800.scheduler
    monkeypatch.setattr(sched, "state_path", tmp_path / "state.json")
    monkeypatch.setattr(sched, "state_dir", tmp_path)
    monkeypatch.setattr("zstock.common.logging_setup.attach_file_log",
                        lambda name: tmp_path / f"{name}.log")
    monkeypatch.setattr(sched, "_executor", lambda: {
        "analysis": {"risk_level": "high"}, "pushed": True,
        "failed_steps": [
            {"step": "第三步", "name": "规则验证失败", "reason": "QMT HTTP 桥 ping: connect False"},
            {"step": "第四步", "name": "AI 分析", "reason": "HTTP 403"},
        ],
        "status": "error", "error": "失败 2 步",
    })
    await sched._execute()
    assert sched.last_status == "error"
    assert "失败 2 步" in sched.last_message
    assert "QMT HTTP 桥 ping" in sched.last_message and "HTTP 403" in sched.last_message


def test_premarket_review_records_failed_steps_in_result_and_report(tmp_path, monkeypatch):
    """盘前体检的规则/AI/推送失败都写入 failed_steps 与本地报告。"""
    from zstock.monitor_management.script import premarket_review as pr
    import zstock.monitor_management.llm_client as llm_client
    import zstock.monitor_management.wecom_sender as wecom_sender

    monkeypatch.setattr(pr, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(pr, "_load_config", lambda: {"news_limit": 20})
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_target_positions",
                        lambda **kw: {"available": True, "trade_date": "2026-12-23", "holdings": []})
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_system_health",
                        lambda **kw: {"available": True, "nightly_log_errors": {}})
    monkeypatch.setattr("zstock.monitor_management.collectors.collect_news",
                        lambda **kw: {"available": False, "error": "快讯超时"})

    async def _rules(*a, **kw):
        return {"checks": [{"status": "fail", "name": "qmt_ping",
                            "detail": "connect 返回 False"}]}

    monkeypatch.setattr("zstock.monitor_management.premarket_rules.evaluate_premarket_rules", _rules)
    monkeypatch.setattr(llm_client, "analyze",
                        lambda *a, **k: (_ for _ in ()).throw(llm_client.LLMUnavailable("无额度")))
    monkeypatch.setattr(wecom_sender, "send_markdown",
                        lambda content: (_ for _ in ()).throw(wecom_sender.WeComUnavailable("推送失败")))

    from datetime import datetime

    # 固定执行时刻，避免按当前系统日期生成报告文件导致测试跨天失效
    result = pr._run_collected(
        pr._load_config(), datetime(2026, 12, 23, 8, 0), use_llm=True, push=True
    )
    assert result["status"] == "error"
    steps = [(i["step"], i["name"]) for i in result["failed_steps"]]
    assert ("第四步", "收集数据·财经快讯") in steps
    assert ("第三步", "规则验证失败") in steps
    assert ("第四步", "AI 分析") in steps
    assert any("企微推送" in name for _, name in steps)
    assert "失败 4 步" in result["error"]
    md = (tmp_path / "2026-12-23.md").read_text(encoding="utf-8")
    assert "## 失败步骤（4 步）" in md and "快讯超时" in md and "无额度" in md


def test_intraday_finalize_collects_all_failed_steps():
    """盘中各子步骤失败统一进 failed_steps，含 14:55 无后续拍次的 partial。"""
    intraday = _load("intraday_0930")
    result = {
        "morning_auction": {"status": "error", "error": "竞价报单拒单"},
        "morning_broker_check": {"status": "error", "error": "查询券商委托失败"},
        "morning_deferred_buys": {"status": "unresolved", "error": "补发未收口"},
        "noon_resubmit": {"status": "error", "error": "撤单未确认"},
        "tail_hedge": {"status": "error", "error": "买国债失败"},
    }
    intraday._finalize_intraday_status(result, now=datetime(2026, 12, 23, 14, 55))
    assert result["status"] == "error"
    assert [i["step"] for i in result["failed_steps"]] == [
        "9:15", "9:30", "9:25/9:30", "14:00", "14:55",
    ]
    assert "失败 5 步" in result["error"]
    assert "买国债失败" in result["message"]

    # 14:55 最后一拍仍 partial 也按失败收口，并保留「已无后续拍次」原因
    partial = {"noon_resubmit": {"status": "partial", "error": "撤单未确认"}}
    intraday._finalize_intraday_status(partial, now=datetime(2026, 12, 23, 14, 55))
    assert partial["status"] == "error"
    assert "已无后续拍次" in partial["error"]
    assert len(partial["failed_steps"]) == 1


def test_next_intraday_minute_ends_with_1501_reconcile_tick():
    """14:55~14:59 盘尾避险窗口逐分钟一拍，末拍之后补 15:01 核对拍，再到下一交易日。"""
    from web.backend.job_scripts._base import JobScheduler

    sched = JobScheduler(
        key="intraday", task_name="T", cn_name="盘中任务",
        hour=9, minute=15, log_name="trading_intraday",
        interval_minutes=True, executor=lambda: {},
    )
    assert sched._next_intraday_minute(datetime(2026, 12, 25, 14, 55, 3)) == datetime(2026, 12, 25, 14, 56)
    assert sched._next_intraday_minute(datetime(2026, 12, 25, 14, 58, 3)) == datetime(2026, 12, 25, 14, 59)
    assert sched._next_intraday_minute(datetime(2026, 12, 25, 14, 59, 3)) == datetime(2026, 12, 25, 15, 1)
    assert sched._next_intraday_minute(datetime(2026, 12, 25, 15, 1, 5)) == datetime(2026, 12, 28, 9, 15)
    assert "15:01" in sched.status()["schedule"]
    assert "14:59" in sched.status()["schedule"]


@pytest.mark.asyncio
async def test_closing_reconcile_tick_only_polls_broker_reports(monkeypatch):
    """15:01 拍只读回报：不下单/不读行情/不覆盖当天盘中报告。"""
    from zstock.data_management import shadow_store

    intraday, ex, ctx = _tick_stub(monkeypatch)
    account = {"captured_at": "2026-12-25T15:01:02+08:00", "holdings": []}
    saved = []
    ex.account_snapshot = lambda: account
    monkeypatch.setattr(
        shadow_store, "patch_receipt", lambda day, fields: saved.append((day, fields)) or True
    )
    res = await intraday._run_async(now=datetime(2026, 12, 25, 15, 1, 2))
    assert saved == [("2026-12-25", {"broker_account": account})]
    assert res["status"] == "ok" and res["closing_reconcile"] is True
    assert ctx.seq == ["poll"]
    assert ex.submitted == [] and ctx.reports == []
    assert ctx.auctions == [] and ctx.noons == [] and ctx.tails == []


@pytest.mark.asyncio
async def test_poll_broker_reports_runs_even_if_shadow_snapshot_missing(monkeypatch):
    """影子账缺失提前返回前也已扫一次券商回报，避免委托状态静默滞留。"""
    intraday, ex, ctx = _tick_stub(monkeypatch, shadow={}, shadow_error="影子账缺失")
    res = await intraday._run_async(now=datetime(2026, 12, 25, 10, 30))
    assert res["error"] == "影子账缺失"
    assert ctx.seq[0] == "poll"
    assert "submit_order" not in ctx.seq


@pytest.mark.asyncio
async def test_closing_reconcile_tick_reports_poll_failure(monkeypatch):
    """15:01 回报轮询失败要留 error 状态，便于调度栏发现问题。"""
    intraday, _ex, ctx = _tick_stub(
        monkeypatch, ex=FakeExecutor(poll_error=RuntimeError("桥超时")),
    )
    res = await intraday._run_async(now=datetime(2026, 12, 25, 15, 1, 2))
    assert res["status"] == "error" and "轮询失败" in res["error"]
    assert ctx.reports == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_key,shadow_should_run", [
    ("lhb", True),
    ("ohlcv", False),
])
async def test_nightly_pipeline_records_failed_steps_and_dependency_gating(
    monkeypatch, fail_key, shadow_should_run
):
    """夜跑辅助步骤失败继续跑影子账；关键步骤失败阻断影子账；总体都记 error。"""
    import contextlib
    import unittest.mock as mock
    from zstock.data_management.script import nightly_pipeline as np

    @contextlib.contextmanager
    def _no_external_lock():
        yield True

    monkeypatch.setattr(
        "zstock.data_management.script.nightly_pipeline_lock.nightly_pipeline_locked",
        _no_external_lock,
    )

    async def _ok(*a, **kw):
        return {"ok": True}

    async def _ok_int(*a, **kw):
        return 1

    monkeypatch.setattr(np, "_run_stockdb_update", _ok)
    monkeypatch.setattr(np, "_run_ohlcv_sync", _ok)
    monkeypatch.setattr(np, "_run_capital_flow_sync", _ok_int)
    monkeypatch.setattr(np, "_run_lhb_sync", _ok)
    monkeypatch.setattr(np, "_run_precompute", _ok)
    shadow = mock.AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(np, "_run_shadow", shadow)
    monkeypatch.setattr("zstock.data_management.script.audit_db_completeness.quick_completeness_check",
                        _ok)
    monkeypatch.setattr("zstock.data_management.db.connection.close_storage",
                        lambda *a, **k: None)

    async def _boom(*a, **kw):
        raise RuntimeError(f"{fail_key} 崩了")

    monkeypatch.setattr(np, "_run_lhb_sync" if fail_key == "lhb" else "_run_ohlcv_sync", _boom)

    args = np._parse_args(["--skip-data-update"])
    code = await np.run_nightly(args)
    assert code == 1
    assert args.errors and f"{fail_key}: {fail_key} 崩了" in args.errors
    assert len(args.failed_steps) == 1
    item = args.failed_steps[0]
    assert fail_key in item["reason"]
    assert item["step"] == ("第五步" if fail_key == "lhb" else "第三步")
    assert shadow.call_count == (1 if shadow_should_run else 0)


@pytest.mark.asyncio
async def test_nightly_scheduler_status_uses_failed_steps(tmp_path, monkeypatch):
    """夜跑调度状态栏复用统一 failed_steps 文案（步骤 + 原因）。"""
    from web.backend.job_scripts import nightly_2000

    state = tmp_path / "scheduler_state.json"
    monkeypatch.setattr(nightly_2000, "NIGHTLY_STATE_PATH", state)
    monkeypatch.setattr(nightly_2000.NightlyScheduler, "_other_process_running",
                        staticmethod(lambda: False))
    monkeypatch.setattr("zstock.common.logging_setup.attach_file_log",
                        lambda name: tmp_path / f"{name}.log")
    (tmp_path / "nightly_2000.log").write_text("每晚流水线开始\n摘要: {}\n", encoding="utf-8")

    class _Args:
        errors = ["ohlcv: 批次 3 失败"]
        failed_steps = [{"step": "第三步", "name": "同步日线 OHLCV（stockdb → Mongo）", "reason": "批次 3 失败"}]

    async def _fake_run_nightly(args):
        args.errors = _Args.errors
        args.failed_steps = _Args.failed_steps
        return 1

    monkeypatch.setattr("zstock.data_management.script.nightly_pipeline._parse_args",
                        lambda argv: _Args())
    monkeypatch.setattr("zstock.data_management.script.nightly_pipeline.run_nightly",
                        _fake_run_nightly)
    import zstock.monitor_management.alerts as alerts_mod
    monkeypatch.setattr(alerts_mod, "send_alert_async", lambda content: asyncio.sleep(0))
    monkeypatch.setattr(alerts_mod, "flush_current", lambda: asyncio.sleep(0))

    sched = nightly_2000.NightlyScheduler()
    await sched._execute(claimed=True)
    assert sched.last_status == "error"
    assert sched.last_message == "失败 1 步：第三步 同步日线 OHLCV（stockdb → Mongo）：批次 3 失败"
    md = (tmp_path / "output/nightly" / f"{datetime.now().strftime('%Y-%m-%d')}.md").read_text(encoding="utf-8")
    assert "## 失败步骤（1 步）" in md and "批次 3 失败" in md
