"""不变量测试：给「必须永远成立的性质」各配一条会失败的用例。

与普通单测的区别：这里的期望值按**规格**独立写出来（表驱动/穷举组合），
不抄现有实现的输出；实现一旦被改坏或退回旧行为，用例必须变红。

覆盖三条红线：
1. 在途校验 fail-closed：非终态、空状态、未知状态、带券商委托号的单，除
   「确实从未报单的本地单」外一律拦截（状态 × 委托号 × 报单标记 × 来源全组合）。
2. 任务脚本的 async 路径禁止直接调用同步交易日历（只能走缓存或 to_thread）。
3. 订单账本完整性：全量订单数必须等于键集分页实际扫描条数，否则自检失败。
"""
import ast
import asyncio
import pathlib
import threading
import time

import pytest

from web.backend import daily_reconciliation as recon
from web.backend.job_scripts import intraday_0930 as it

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]

# 规格（不引用实现常量）：这三个是终态；其余含空串/未知状态都算非终态
TERMINAL_STATUSES = {"cancelled", "filled", "rejected"}


class _FakeBrokerExec:
    def __init__(self, docs):
        self.docs = docs

    async def poll_broker_reports(self):
        return {"orders_ok": 1}

    async def query_all_orders(self):
        return self.docs


@pytest.mark.parametrize(
    "status",
    ["", "created", "submitted", "accepted", "reported", "partial",
     "pending_cancel", "cancel_failed", "unknown_state",
     "filled", "cancelled", "rejected"],
)
@pytest.mark.parametrize("has_xt_id", [False, True])
@pytest.mark.parametrize("submitted_flag", [None, False, True])
@pytest.mark.parametrize("source", ["live", "backfill"])
def test_in_transit_guard_is_fail_closed(
    monkeypatch, status, has_xt_id, submitted_flag, source
):
    """枚举全组合：只有「确定从未报单」的单才允许放行清空。"""
    doc = {
        "order_id": "o",
        "status": status,
        "source": source,
        "created_at": "2026-12-25T09:20:00+08:00",
    }
    if has_xt_id:
        doc["xt_order_id"] = "XT-1"
    if submitted_flag is not None:
        doc["qmt_submitted"] = submitted_flag

    # 规格：终态放行；无任何券商痕迹且被显式标注未报单的本地单放行；其余一律拦截
    never_submitted = (
        not has_xt_id
        and submitted_flag is not True
        and (submitted_flag is False or source == "backfill")
    )
    created_local = status == "created" and not has_xt_id and submitted_flag is not True
    should_block = status not in TERMINAL_STATUSES and not (never_submitted or created_local)

    monkeypatch.setattr(it, "_new_executor", lambda: _FakeBrokerExec([doc]))
    monkeypatch.setattr(it, "run_async_with_isolated_db", lambda f: asyncio.run(f()))
    if should_block:
        with pytest.raises(RuntimeError):
            it.assert_no_active_broker_orders("2026-12-25")
    else:
        it.assert_no_active_broker_orders("2026-12-25")


def _async_direct_calls(path: pathlib.Path, func_name: str):
    """AST 找出 async 函数体内对 func_name 的直接函数调用。

    作为参数传给 to_thread 不算调用；async 函数里显式 def 出来丢给线程跑的
    同步函数（如预热线程 _pull）也不算事件循环内同步 IO。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    lines = []

    class _AsyncVisitor(ast.NodeVisitor):
        def __init__(self):
            self.in_async = 0
            self.nested_sync_def = 0

        def visit_AsyncFunctionDef(self, node):
            self.in_async += 1
            prev = self.nested_sync_def
            self.nested_sync_def = 0
            self.generic_visit(node)
            self.nested_sync_def = prev
            self.in_async -= 1

        def visit_FunctionDef(self, node):
            # 异步函数里再 def 出来的同步函数跑在线程/回调里，不算事件循环同步 IO
            self.nested_sync_def += 1
            self.generic_visit(node)
            self.nested_sync_def -= 1

        def visit_Call(self, node):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
            if name == func_name and self.in_async > 0 and self.nested_sync_def == 0:
                lines.append(node.lineno)
            self.generic_visit(node)

    _AsyncVisitor().visit(tree)
    return lines


def test_async_paths_never_call_sync_trading_calendar():
    """async 路径禁止直接调同步交易日历，统一走 trading_day_status_async。

    只扫 async 函数体内（含其内部普通代码块）的直接调用；异步函数里显式
    def 出来丢给线程跑的同步函数（如预热线程 _pull）不算。
    """
    offenders = {}
    scan_roots = [
        REPO_ROOT / "web" / "backend",
        REPO_ROOT / "zstock" / "data_management" / "script",
    ]
    for root in scan_roots:
        for path in sorted(root.rglob("*.py")):
            hits = _async_direct_calls(path, "trading_day_status")
            if hits:
                offenders[str(path.relative_to(REPO_ROOT))] = hits
    assert offenders == {}, f"async 路径同步查交易日历: {offenders}"


@pytest.mark.asyncio
async def test_trading_day_status_async_prefers_cache(monkeypatch):
    from zstock.common.utils import common_utils as cu

    monkeypatch.setattr(cu, "trading_day_status_cached", lambda day: False)

    def _boom(day):
        raise AssertionError("缓存命中时不应触发任何同步/线程查询")

    monkeypatch.setattr(cu, "trading_day_status", _boom)
    assert await cu.trading_day_status_async("2026-10-01") is False


@pytest.mark.asyncio
async def test_trading_day_status_async_cold_cache_is_bounded(monkeypatch):
    from zstock.common.utils import common_utils as cu

    monkeypatch.setattr(cu, "trading_day_status_cached", lambda day: None)
    monkeypatch.setattr(cu, "trading_day_status", lambda day: True)
    assert await cu.trading_day_status_async("2026-12-25") is True

    # 同步查询挂起时必须超时返回 None，不能把事件循环拖住
    monkeypatch.setattr(cu, "trading_day_status", lambda day: (time.sleep(0.5), True)[1])
    t0 = time.monotonic()
    assert await cu.trading_day_status_async("2026-12-25", timeout=0.05) is None
    assert time.monotonic() - t0 < 0.35


@pytest.mark.asyncio
async def test_warm_calendar_does_not_stack_threads(monkeypatch):
    """akshare 挂起时预热只留一个独立守护线程，下一次续期不叠加、也不占默认执行器。"""
    from web.backend.job_scripts import _base
    from zstock.common.utils import common_utils as cu

    gate = threading.Event()
    started = []

    def _hang(day):
        started.append(day)
        gate.wait(5.0)
        return True

    monkeypatch.setattr(cu, "trading_day_status", _hang)
    monkeypatch.setattr(_base, "_CALENDAR_WARM_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(_base, "_calendar_warm_at", -1e18)
    monkeypatch.setattr(_base, "_calendar_warm_thread", None)
    try:
        await _base.warm_trading_calendar(force=True)
        thread = _base._calendar_warm_thread
        assert thread is not None and thread.is_alive()
        assert thread.name == "trading-calendar-warm" and thread.daemon is True
        await _base.warm_trading_calendar(force=True)
        assert len(started) == 1, "上一次预热线程未返回时不得叠加新线程"
    finally:
        gate.set()
        thread = _base._calendar_warm_thread
        if thread is not None:
            thread.join(timeout=1.0)


class _OrderStoreStub:
    """订单仓储异步接口桩：``count_all_orders`` / ``page_orders`` 两条路径可分别注入。"""

    def __init__(self, docs, reported_total=None, count_error=None, scan_error=None):
        self.docs = list(docs)
        self.reported_total = len(self.docs) if reported_total is None else reported_total
        self.count_error = count_error
        self.scan_error = scan_error

    async def count_all_orders(self):
        if self.count_error is not None:
            raise self.count_error
        return self.reported_total

    async def all_orders(self):
        if self.scan_error is not None:
            raise self.scan_error
        return [dict(d) for d in self.docs]

    async def page_orders(self, after_created="", after_id="", limit=500):
        if self.scan_error is not None:
            raise self.scan_error
        rows = sorted(
            self.docs,
            key=lambda d: (str(d.get("created_at") or ""), str(d.get("order_id") or "")),
        )
        cursor = (str(after_created or ""), str(after_id or ""))
        rest = [
            dict(d) for d in rows
            if (str(d.get("created_at") or ""), str(d.get("order_id") or "")) > cursor
        ]
        return rest[: max(1, int(limit))]


def _install_order_store(monkeypatch, stub):
    from zstock.data_management.stores import order_store

    monkeypatch.setattr(order_store, "count_all_orders", stub.count_all_orders)
    monkeypatch.setattr(order_store, "all_orders", stub.all_orders)
    monkeypatch.setattr(order_store, "page_orders", stub.page_orders)


def test_order_scan_integrity_ok_when_counts_match(monkeypatch):
    _install_order_store(monkeypatch, _OrderStoreStub([{"order_id": f"o{i}"} for i in range(1, 8)]))
    out = asyncio.run(recon.check_order_scan_integrity())
    assert out == {"ok": True, "total": 7, "scanned": 7, "error": None}


def test_order_scan_integrity_flags_count_mismatch(monkeypatch):
    """全量计数比实际扫到的多：说明分页静默漏读了订单，自检必须失败。"""
    _install_order_store(
        monkeypatch,
        _OrderStoreStub([{"order_id": f"o{i}"} for i in range(1, 5)], reported_total=6),
    )
    out = asyncio.run(recon.check_order_scan_integrity())
    assert out["ok"] is False and out["total"] == 6 and out["scanned"] == 4
    assert "6" in out["error"] and "4" in out["error"]


def test_order_scan_integrity_flags_truncation(monkeypatch):
    """超过扫描上限：不允许把截断后的账本当作完整数据。"""
    _install_order_store(monkeypatch, _OrderStoreStub([{"order_id": f"o{i}"} for i in range(1, 8)]))
    out = asyncio.run(recon.check_order_scan_integrity(max_scan=4))
    assert out["ok"] is False and out["scanned"] == 7 and "上限" in out["error"]


def test_order_scan_integrity_flags_count_failure(monkeypatch):
    _install_order_store(
        monkeypatch,
        _OrderStoreStub([{"order_id": "o1"}], count_error=RuntimeError("pg down")),
    )
    out = asyncio.run(recon.check_order_scan_integrity())
    assert out["ok"] is False and "全量计数失败" in out["error"]
