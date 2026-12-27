"""web 层日内编排（OrderSessionRunner）测试。

从 zstock/order_management 迁来：run_session 整套日内会话编排已移到 web，
这里复用订单层的纸面 QMT / 真实截面夹具验证编排行为（浮盈保护、买回、
终止检查、默认行情源、开盘失败透传）。
"""
from __future__ import annotations

import importlib
import json
from pathlib import Path

import pandas as pd
import pytest

# 复用订单层的纸面 QMT / FakeDB / 持仓 helper（纯类，不是 fixture，不会重复注册）。
from test.zstock.order_management.test.conftest import (  # noqa: E402
    FakeQMT,
    FakeDB,
    make_position,
    _score_weighted_holdings,
)
from zstock.order_management.timing import ExecutionStrategy  # noqa: E402
from zstock.order_management.orders import OrderGenerator, TradeSettlement  # noqa: E402
from zstock.order_management.broker import XtQuantExecutor  # noqa: E402
from zstock.order_management.pipeline import OrderManagementPipeline  # noqa: E402
from web.backend.order_session import OrderSessionRunner  # noqa: E402

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_FIXTURES_DIR = _PROJECT_ROOT / "test" / "zstock" / "strategy_management" / "test" / "fixtures"
_PARAMS_PATH = _PROJECT_ROOT / "zstock" / "common" / "config" / "strategy_params.json"


# ---- 本文件自足的夹具（与订单层 conftest 同源，避免跨目录 pytest_plugins 冲突）----
@pytest.fixture(scope="session")
def _params():
    with open(_PARAMS_PATH, encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="session")
def _jan_signals():
    path = _FIXTURES_DIR / "score_signals_bundle.json"
    if not path.is_file():
        pytest.skip("缺少策略层真实截面夹具")
    with open(path, encoding="utf-8") as f:
        recs = (json.load(f).get("days") or {}).get("2024-01-02", {}).get("records") or []
    df = pd.DataFrame(recs)
    if df.empty:
        pytest.skip("2024-01-02 截面为空")
    return df


@pytest.fixture(scope="session")
def real_price_map(_jan_signals):
    path = _FIXTURES_DIR / "ohlcv_bundle.json"
    if not path.is_file():
        pytest.skip("缺少策略层 OHLCV 夹具")
    with open(path, encoding="utf-8") as f:
        by_code = (json.load(f).get("by_code") or {})
    out = {}
    for code in _jan_signals["code"].astype(str):
        rows = by_code.get(code) or []
        if not rows:
            continue
        df = pd.DataFrame(rows)
        day = df[df["trade_date"] == "2024-01-02"]
        row = day.iloc[0] if not day.empty else df.iloc[0]
        px = float(row["close"])
        if px > 0:
            out[code] = px
    if not out:
        pytest.skip("无法从真实 OHLCV 得到 2024-01-02 价格")
    return out


@pytest.fixture(scope="session")
def target_holdings(_jan_signals, _params):
    hdf = _score_weighted_holdings(
        _jan_signals,
        max_holdings=int(_params["final_score"]["top_k"]),
        max_weight_per_stock=float(_params["portfolio"]["max_weight_per_stock"]),
    )
    if hdf is None or hdf.empty:
        pytest.skip("加权持仓为空")
    return hdf


@pytest.fixture
def fake_db():
    return FakeDB()


@pytest.fixture(autouse=True)
def _offline_order_store(monkeypatch):
    """订单落库/抢占走内存 FakeOrderStore，禁止 UT 触碰真实 PG orders 表。"""
    from test.store_fakes import FakeOrderStore

    return FakeOrderStore().install(monkeypatch)


@pytest.fixture(scope="session")
def initial_capital(_params):
    return float(_params["backtest"]["initial_capital"])


def _pipe(price_map, fake_db, positions=None, capital=10_000_000):
    exe = XtQuantExecutor(
        qmt_util=FakeQMT(price_map, positions=positions or [], capital=capital),
    )
    exe._db_service = fake_db
    return OrderManagementPipeline(
        order_generator=OrderGenerator(),
        xtquant_executor=exe,
        trade_settlement=TradeSettlement(),
        execution_strategy=ExecutionStrategy(twap_interval_seconds=0, settle_poll_rounds=0),
        database_service=fake_db,
    )


@pytest.mark.asyncio
async def test_session_sells_on_profit_giveback_and_buys_back_at_close(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """浮盈保护端到端：先涨到激活线（不卖），再从峰值回撤够给回线才卖，14:50 买回。"""
    from datetime import datetime

    row = target_holdings.iloc[0]
    code = str(row["code"])
    lots = OrderGenerator().lots_from_positions(
        pd.DataFrame([{"code": code, "weight": float(row["weight"])}]),
        real_price_map,
        initial_capital,
    )
    vol = int(lots.iloc[0]["volume"])
    px = real_price_map[code]
    pipe = _pipe(
        real_price_map, fake_db,
        positions=[make_position(code, vol, px)], capital=initial_capital,
    )
    target = pd.DataFrame([{"code": code, "weight": float(row["weight"])}])

    async def _noop(_seconds):
        return None

    def _prices_at(now):
        if now == datetime(2024, 1, 2, 10, 0):
            return {code: px * 1.08}
        if now == datetime(2024, 1, 2, 10, 5):
            return {code: px * 1.02}
        return {code: px}

    out = await OrderSessionRunner(pipe).run(
        target,
        current_positions=pd.DataFrame([{"stock_code": code, "volume": vol}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
        clocks=[
            datetime(2024, 1, 2, 9, 30),
            datetime(2024, 1, 2, 10, 0),
            datetime(2024, 1, 2, 10, 5),
            datetime(2024, 1, 2, 14, 50),
        ],
        prices_at=_prices_at,
        sleeper=_noop,
    )
    sells = [a for a in out["intraday"] if a.get("action") == "sell" and a.get("code") == code]
    buys = [a for a in out["intraday"] if a.get("action") == "buy" and a.get("code") == code]
    assert sells
    assert sells[0]["reason"] == "盈利回撤"
    assert buys
    assert buys[0]["reason"] == "尾盘买回"
    assert out["open"]["status"] == "no_orders"


@pytest.mark.asyncio
async def test_run_session_checks_abort_between_ticks(
    monkeypatch, target_holdings, real_price_map, fake_db, initial_capital
):
    """tick 循环检查终止标记：第 2 次检查抛错，循环立即停。

    终止检查现在在 web 层 order_session._abort_checkpoint（zstock 只做策略）。
    """
    from datetime import datetime

    row = target_holdings.iloc[0]
    code = str(row["code"])
    target = pd.DataFrame([{"code": code, "weight": float(row["weight"])}])
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)

    async def _noop(_seconds):
        return None

    calls = {"n": 0}

    def _fake_check_job_aborted():
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("已手动终止")

    jc = importlib.import_module("zstock.common.job_context")
    monkeypatch.setattr(jc, "check_job_aborted", _fake_check_job_aborted)

    with pytest.raises(RuntimeError, match="已手动终止"):
        await OrderSessionRunner(pipe).run(
            target,
            current_positions=pd.DataFrame(),
            trade_date="2024-01-02",
            price_map=real_price_map,
            total_capital=initial_capital,
            strategy="closed",
            clocks=[
                datetime(2024, 1, 2, 9, 30),
                datetime(2024, 1, 2, 9, 35),
                datetime(2024, 1, 2, 9, 40),
                datetime(2024, 1, 2, 9, 45),
            ],
            sleeper=_noop,
        )
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_default_prices_at_covers_held_and_target_codes(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """默认行情源只覆盖当前持仓 + 今天目标代码（IntradayBook 用到的范围）。"""
    held_code = str(target_holdings.iloc[0]["code"])
    other_code = str(target_holdings.iloc[1]["code"]) if len(target_holdings) > 1 else held_code
    px = real_price_map[held_code]
    pipe = _pipe(
        real_price_map, fake_db,
        positions=[make_position(held_code, 100, px)], capital=initial_capital,
    )
    target = pd.DataFrame([{"code": held_code, "weight": 0.1}])
    runner = OrderSessionRunner(pipe)
    runner._arm_intraday(target, real_price_map, "2024-01-02")

    prices = runner._default_prices_at(None)
    assert prices.get(held_code) == pytest.approx(px)
    if other_code != held_code:
        assert other_code not in prices


@pytest.mark.asyncio
async def test_run_session_without_prices_at_uses_default_feed(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """省略 prices_at 时不报错，内部用 _default_prices_at 兜底。"""
    from datetime import datetime

    row = target_holdings.iloc[0]
    code = str(row["code"])
    pipe = _pipe(
        real_price_map, fake_db,
        positions=[make_position(code, 100, real_price_map[code])], capital=initial_capital,
    )
    target = pd.DataFrame([{"code": code, "weight": float(row["weight"])}])

    async def _noop(_seconds):
        return None

    out = await OrderSessionRunner(pipe).run(
        target,
        current_positions=pd.DataFrame([{"stock_code": code, "volume": 100}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
        clocks=[datetime(2024, 1, 2, 9, 30), datetime(2024, 1, 2, 10, 0)],
        sleeper=_noop,
    )
    assert out["status"] in {"success", "failed", "partial", "no_orders"}
    assert "intraday" in out


@pytest.mark.asyncio
async def test_run_session_surfaces_open_failure_error_at_top_level(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """开盘下单失败时顶层带 error，调用方读得到原因。"""
    from datetime import datetime

    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await OrderSessionRunner(pipe).run(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="closed",
        clocks=[datetime(2024, 1, 2, 20, 44)],
    )
    assert out["status"] == "failed"
    assert out.get("error"), "顶层 result 必须带上失败原因，不能只有 status"
    assert "关闭" in out["error"] or "午休" in out["error"]


@pytest.mark.asyncio
async def test_dispatch_intraday_skips_resubmit_when_cancel_fails(
    real_price_map, fake_db, initial_capital, monkeypatch
):
    """14:00 重挂撤单失败时不再提交新单，避免旧单+新单并存超买超卖。"""
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    runner = OrderSessionRunner(pipe)

    async def _cancel_fails(order_id):
        return False

    submitted = []

    async def _record_submit(order):
        submitted.append(order)
        return 99999

    monkeypatch.setattr(pipe._xtquant_executor, "cancel_order", _cancel_fails)
    monkeypatch.setattr(pipe._xtquant_executor, "submit_order", _record_submit)

    actions = [{
        "action": "cancel_then_resubmit", "code": "000001", "order_id": "ORD-1",
        "side": "buy", "volume": 300, "price": 10.5,
    }]
    done = await runner._dispatch_intraday(actions, "2026-12-14")
    assert submitted == []
    assert done[0]["action"] == "cancel_failed_skip_resubmit"


@pytest.mark.asyncio
async def test_dispatch_intraday_resubmits_when_cancel_succeeds(
    real_price_map, fake_db, initial_capital, monkeypatch
):
    """撤单成功时才提交 resubmit 新单。"""
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    runner = OrderSessionRunner(pipe)

    async def _cancel_ok(order_id):
        return True

    submitted = []

    async def _record_submit(order):
        submitted.append(order)
        return 99999

    monkeypatch.setattr(pipe._xtquant_executor, "cancel_order", _cancel_ok)
    monkeypatch.setattr(pipe._xtquant_executor, "submit_order", _record_submit)

    actions = [{
        "action": "cancel_then_resubmit", "code": "000001", "order_id": "ORD-1",
        "side": "buy", "volume": 300, "price": 10.5,
    }]
    done = await runner._dispatch_intraday(actions, "2026-12-14")
    assert len(submitted) == 1
    assert submitted[0].volume == 300
    assert done[0]["action"] == "cancel_then_resubmit"


def _stub_runner(monkeypatch):
    """轻量 runner：只做编排层验证，不触真实 QMT/DB。"""
    from types import SimpleNamespace
    from datetime import datetime

    class Executor:
        def get_positions(self):
            return []

        def get_price_map(self, codes):
            return {c: 10.0 for c in codes}

        async def query_all_orders(self):
            return [{"status": "filled", "code": "600000"}]

        async def poll_broker_reports(self):
            return None

        async def cancel_order(self, order_id):
            return True

        async def submit_order(self, order):
            return 1

    class Strategy:
        def _now_shanghai(self):
            return datetime(2024, 1, 2, 9, 30)

    async def execute_full_pipeline(*a, **kw):
        return {"status": "no_orders"}

    exe = Executor()
    pipe = SimpleNamespace(
        _xtquant_executor=exe,
        _execution_strategy=Strategy(),
        execute_full_pipeline=execute_full_pipeline,
    )
    return OrderSessionRunner(pipe), exe


def test_next_five_rounds_up_to_next_slot():
    from datetime import datetime

    assert OrderSessionRunner._next_five(datetime(2024, 1, 2, 9, 30)) == datetime(2024, 1, 2, 9, 35)
    assert OrderSessionRunner._next_five(datetime(2024, 1, 2, 9, 32, 10)) == datetime(2024, 1, 2, 9, 35)


@pytest.mark.asyncio
async def test_live_clocks_waits_until_stop_after(monkeypatch):
    from datetime import datetime

    runner, _ = _stub_runner(monkeypatch)
    ticks = iter([
        datetime(2024, 1, 2, 9, 30),
        datetime(2024, 1, 2, 9, 35),
        datetime(2024, 1, 2, 14, 50),
    ])
    runner._strategy._now_shanghai = lambda: next(ticks)
    waits = []

    async def fake_wait(delay):
        waits.append(delay)

    clocks = await runner._live_clocks(fake_wait)
    assert clocks == [
        datetime(2024, 1, 2, 9, 30),
        datetime(2024, 1, 2, 9, 40),
    ]
    assert waits and all(d >= 0 for d in waits)

    # 14:45 下一拍正好到 14:50：append 后由 nxt >= _STOP_AFTER 停
    runner._strategy._now_shanghai = lambda: datetime(2024, 1, 2, 14, 45)
    assert await runner._live_clocks(fake_wait) == [
        datetime(2024, 1, 2, 14, 45),
        datetime(2024, 1, 2, 14, 50),
    ]
    # 已过收盘直接停
    runner._strategy._now_shanghai = lambda: datetime(2024, 1, 2, 15, 5)
    assert await runner._live_clocks(fake_wait) == [datetime(2024, 1, 2, 15, 5)]


@pytest.mark.asyncio
async def test_default_prices_and_open_order_rows_error_branches(monkeypatch):
    runner, exe = _stub_runner(monkeypatch)
    assert runner._default_prices_at(None) == {}
    runner._intraday.note_targets(["600000"])
    monkeypatch.setattr(exe, "get_price_map", lambda codes: (_ for _ in ()).throw(RuntimeError("not ready")))
    assert runner._default_prices_at(None) == {}

    monkeypatch.setattr(
        exe, "query_all_orders",
        lambda: (_ for _ in ()).throw(RuntimeError("query down")),
    )
    assert await runner._open_order_rows() == []


@pytest.mark.asyncio
async def test_dispatch_intraday_skips_nonpositive_volume(monkeypatch):
    runner, exe = _stub_runner(monkeypatch)
    submitted = []

    async def record(order):
        submitted.append(order)
        return 1

    monkeypatch.setattr(exe, "submit_order", record)
    out = await runner._dispatch_intraday([
        {"action": "cancel_then_resubmit", "code": "600000", "side": "buy", "volume": 0, "price": 10.0},
        {"action": "buy", "code": "600000", "volume": 0, "price": 10.0},
        {"action": "buy", "code": "600000", "volume": 100, "price": 10.0},
    ], "2024-01-02")
    assert len(submitted) == 1
    assert [a["action"] for a in out] == [
        "cancel_then_resubmit", "buy",
    ]


@pytest.mark.asyncio
async def test_run_order_session_convenience_entry_and_close_break(monkeypatch):
    from datetime import datetime
    from web.backend import order_session

    runner, exe = _stub_runner(monkeypatch)

    async def poll_fail():
        raise RuntimeError("poller down")

    monkeypatch.setattr(exe, "poll_broker_reports", poll_fail)
    monkeypatch.setattr(order_session, "OrderSessionRunner", lambda pipe: runner)
    out = await order_session.run_order_session(
        runner._pipe,
        pd.DataFrame(),
        trade_date="2024-01-02",
        clocks=[
            datetime(2024, 1, 2, 9, 30),
            datetime(2024, 1, 2, 10, 0),
            datetime(2024, 1, 2, 15, 5),
        ],
    )
    assert out["status"] == "no_orders"
