"""执行管道：注入纸面 QMT / FakeDB，目标持仓来自真实截面。"""

import pandas as pd
import pytest

from zstock.order_management.timing import ExecutionStrategy
from zstock.order_management.orders import OrderGenerator, TradeSettlement
from zstock.order_management.pipeline import OrderManagementPipeline
from zstock.order_management.broker import XtQuantExecutor
from test.zstock.order_management.test.conftest import FakeQMT, make_position


def _pipe(price_map, fake_db, positions=None, capital=10_000_000):
    gen = OrderGenerator()
    exe = XtQuantExecutor(
        qmt_util=FakeQMT(price_map, positions=positions or [], capital=capital),
    )
    exe._db_service = fake_db
    return OrderManagementPipeline(
        order_generator=gen,
        xtquant_executor=exe,
        trade_settlement=TradeSettlement(),
        execution_strategy=ExecutionStrategy(twap_interval_seconds=0, settle_poll_rounds=0),
        database_service=fake_db,
    )


@pytest.mark.asyncio
async def test_empty_target_is_no_target(real_price_map, fake_db):
    pipe = _pipe(real_price_map, fake_db)
    out = await pipe.execute_full_pipeline(pd.DataFrame())
    assert out["status"] == "no_target"


@pytest.mark.asyncio
async def test_closed_market_refuses_submit(target_holdings, real_price_map, fake_db, initial_capital):
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="closed",
    )
    assert out["status"] == "failed"
    assert "关闭" in out["error"] or "午休" in out["error"]
    # 2026-12-10 修复：订单生成那一步已经把这批订单按 created 落库了；收市后
    # 拒绝提交不能让它们永远停在 created——订单列表里会分不出"马上要提交"和
    # "这批已经死了、今天不会再提交"。这里要落库成 rejected 并带上原因。
    assert fake_db.store, "订单应该已经落库"
    for doc in fake_db.store.values():
        assert doc["status"] == "rejected"
        assert "关闭" in doc.get("reject_reason", "") or "午休" in doc.get("reject_reason", "")


@pytest.mark.asyncio
async def test_twap_happy_path_from_empty_broker(target_holdings, real_price_map, fake_db, initial_capital):
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] in {"success", "failed"}
    assert out["statistics"]["orders_generated"] >= 1
    assert out["statistics"]["orders_submitted"] >= 1


@pytest.mark.asyncio
async def test_no_orders_when_already_aligned(target_holdings, real_price_map, fake_db, initial_capital):
    row = target_holdings.iloc[0]
    code = str(row["code"])
    lots = OrderGenerator().lots_from_positions(
        pd.DataFrame([{"code": code, "weight": float(row["weight"])}]),
        real_price_map,
        initial_capital,
    )
    vol = int(lots.iloc[0]["volume"])
    pipe = _pipe(
        real_price_map,
        fake_db,
        positions=[make_position(code, vol, real_price_map[code])],
        capital=initial_capital,
    )
    target = pd.DataFrame([{"code": code, "weight": float(row["weight"])}])
    out = await pipe.execute_full_pipeline(
        target,
        current_positions=pd.DataFrame([{"stock_code": code, "volume": vol}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "no_orders"


@pytest.mark.asyncio
async def test_auction_partial_when_buys_deferred(target_holdings, real_price_map, fake_db, initial_capital):
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="auction_sell",
    )
    assert out["status"] in {"partial", "no_orders", "success"}
    if out["status"] == "partial":
        assert out["statistics"]["orders_deferred"] >= 1


@pytest.mark.asyncio
async def test_auto_price_map_and_invalid_capital(target_holdings, real_price_map, fake_db, initial_capital):
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] in {"success", "failed", "partial"}
    broke = _pipe(real_price_map, fake_db, capital=0)
    bad = await broke.execute_full_pipeline(
        target_holdings,
        trade_date="2024-01-02",
        strategy="twap_buy",
    )
    assert bad["status"] == "failed"


@pytest.mark.asyncio
async def test_broker_positions_none_stops(target_holdings, real_price_map, fake_db):
    from test.zstock.order_management.test.conftest import FakeQMT

    class NonePos(FakeQMT):
        def get_positions(self):
            return None

    gen = OrderGenerator()
    exe = XtQuantExecutor(qmt_util=NonePos(real_price_map))
    exe._db_service = fake_db
    pipe = OrderManagementPipeline(
        order_generator=gen,
        xtquant_executor=exe,
        trade_settlement=TradeSettlement(),
        execution_strategy=ExecutionStrategy(twap_interval_seconds=0, settle_poll_rounds=0),
        database_service=fake_db,
    )
    out = await pipe.execute_full_pipeline(target_holdings, trade_date="2024-01-02")
    assert out["status"] == "failed"


@pytest.mark.asyncio
async def test_backfill_generates_orders_without_broker_submit(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """补跑 dry-run：订单照常生成并以 created 落库（带 qmt_submitted=False 标记），
    但一步都不向 QMT 报单，也不做账户/持仓/对账。"""
    gen = OrderGenerator()
    exe = XtQuantExecutor(
        qmt_util=FakeQMT(real_price_map, positions=[], capital=initial_capital),
    )
    exe._db_service = fake_db
    pipe = OrderManagementPipeline(
        order_generator=gen,
        xtquant_executor=exe,
        trade_settlement=TradeSettlement(),
        execution_strategy=ExecutionStrategy(twap_interval_seconds=0, settle_poll_rounds=0),
        database_service=fake_db,
        submit_to_broker=False,
    )
    submitted = []
    async def _no_submit(order):  # pragma: no cover - 真被调用说明 dry-run 失效
        submitted.append(order)
        return 1
    exe.submit_order = _no_submit

    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "success"
    assert out["submission_skipped"] is True
    stats = out["statistics"]
    assert stats["orders_generated"] >= 1
    assert stats["orders_submitted"] == 0
    assert stats["reconciliation_status"] == "skipped"
    assert submitted == [], "补跑绝不调用 submit_order"
    assert fake_db.store, "补跑必须把生成的订单落库"
    for doc in fake_db.store.values():
        assert doc["status"] == "created"
        assert doc["qmt_submitted"] is False
        assert doc["source"] == "backfill"
        assert doc["trade_date"] == "2024-01-02"
        assert doc["filled_volume"] == 0


@pytest.mark.asyncio
async def test_pipeline_refuses_submit_when_persist_fails(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """落库失败时拒绝提交：绝不能出现"没有记账却已报单"的委托。"""
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    pipe._suppress_failure_alerts = True  # 失败是预期内的，不发企微告警
    submitted = []
    async def _no_submit(order):  # pragma: no cover - 真被调用说明防线失效
        submitted.append(order)
        return 1
    pipe._xtquant_executor.submit_order = _no_submit

    async def _failed_persist(orders, db, *, extra_fields=None):
        return False
    pipe._order_generator.persist_orders = _failed_persist

    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "failed"
    assert "落库失败" in out["error"]
    assert out["statistics"]["orders_submitted"] == 0
    assert submitted == [], "落库失败时一步都不能向 QMT 报单"


def test_default_ctor_uses_injected_deps(monkeypatch, real_price_map, fake_db):
    monkeypatch.setattr(
        "zstock.order_management.pipeline.OrderGenerator",
        lambda: OrderGenerator(),
    )
    monkeypatch.setattr(
        "zstock.order_management.pipeline.XtQuantExecutor",
        lambda: XtQuantExecutor(qmt_util=FakeQMT(real_price_map)),
    )
    pipe = OrderManagementPipeline()
    assert pipe._order_generator is not None
    assert pipe._xtquant_executor is not None
