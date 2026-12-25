"""XtQuantExecutor：回调状态机 / 幂等 / 撤单终态（真实 603201 价格）。"""

from __future__ import annotations

import pytest

from zstock.common.entity.order_entity import Order
from zstock.order_management.broker import XtQuantExecutor
from test.zstock.order_management.test.conftest import FakeDB, FakeQMT


@pytest.fixture
def executor(real_price_map, initial_capital):
    db = FakeDB()
    qmt = FakeQMT(real_price_map, capital=initial_capital)
    ex = XtQuantExecutor(qmt_util=qmt)
    ex._db_service = db
    return ex, db, qmt


@pytest.mark.asyncio
async def test_submit_idempotent_and_callbacks(executor, real_price_map):
    ex, db, qmt = executor
    px = real_price_map["603201"]
    order = Order("o-603201", "603201", "buy", 100, price_type="limit", price=px)
    xt = await ex.submit_order(order)
    assert xt and int(xt) > 0
    # 幂等：同 order_id 已 pending 不再下单
    before = len(qmt.submitted)
    again = await ex.submit_order(order)
    assert again == xt
    assert len(qmt.submitted) == before

    assert await ex.on_order_status(xt, "partial", filled_volume=50)
    doc = await db.query_one("zstock_orders", {"order_id": "o-603201"})
    assert doc["status"] == "partial_filled"
    assert doc["filled_volume"] == 50
    # 状态回报里的 50 是累计成交，同一笔 trade 不能再加一次
    assert await ex.on_trade(xt, filled_price=px, filled_volume=50, broker_trade_id="t1")
    doc = await db.query_one("zstock_orders", {"order_id": "o-603201"})
    assert doc["status"] == "partial_filled"
    assert doc["filled_volume"] == 50
    assert await ex.on_order_status(xt, "accepted") is True
    doc = await db.query_one("zstock_orders", {"order_id": "o-603201"})
    assert doc["status"] == "partial_filled"

    assert await ex.on_trade(xt, filled_price=px, filled_volume=50, broker_trade_id="t2")
    doc = await db.query_one("zstock_orders", {"order_id": "o-603201"})
    assert doc["status"] == "filled"
    assert doc["filled_volume"] == 100

    # 重复成交 id 忽略
    assert await ex.on_trade(xt, filled_price=px, filled_volume=10, broker_trade_id="t1") is False
    # 终态后状态回退忽略
    assert await ex.on_order_status(xt, "accepted") is False
    assert await ex.on_order_status(xt, "weird_status") is False


@pytest.mark.asyncio
async def test_cancel_terminal_and_unknown_order(executor, real_price_map):
    ex, db, qmt = executor
    px = real_price_map["000060"]
    order = Order("o-cancel", "000060", "sell", 200, price_type="limit", price=px)
    xt = await ex.submit_order(order)
    assert await ex.on_order_status(xt, "filled", filled_volume=200)
    assert await ex.cancel_order("o-cancel") is False
    assert await ex.cancel_order("missing") is False

    order2 = Order("o-pc", "601107", "sell", 100, price_type="limit", price=real_price_map["601107"])
    xt2 = await ex.submit_order(order2)
    assert await ex.cancel_order("o-pc") is True
    doc = await db.query_one("zstock_orders", {"order_id": "o-pc"})
    assert doc["status"] == "pending_cancel"


@pytest.mark.asyncio
async def test_buy_without_volume_kwarg(executor, real_price_map, monkeypatch):
    ex, db, qmt = executor
    px = real_price_map["603201"]

    def buy_no_vol(code, amount, price=None, remark=""):
        qmt.submitted.append({"side": "buy", "code": code, "amount": amount})
        return 20001

    monkeypatch.setattr(qmt, "buy", buy_no_vol)
    order = Order("o-amt", "603201", "buy", 100, price_type="limit", price=px)
    xt = await ex.submit_order(order)
    assert xt == 20001


@pytest.mark.asyncio
async def test_cancel_created_without_xt_marks_cancelled_locally(executor):
    """从未提交到券商的 created 单（无 xt_order_id）：本地作废 cancelled，
    不应返回 False 让调用方误记为 cancel_failed。"""
    ex, db, qmt = executor
    await db.insert_one("zstock_orders", {
        "order_id": "20261221-511260-B", "stock_code": "511260",
        "status": "created", "direction": "buy", "volume": 2600,
        "price": 136.981, "xt_order_id": None, "fills": [], "commissions": [],
        "created_at": "2026-12-21T09:15:03+08:00",
    })
    assert await ex.cancel_order("20261221-511260-B") is True
    doc = await db.query_one("zstock_orders", {"order_id": "20261221-511260-B"})
    assert doc["status"] == "cancelled"
    assert "未提交到券商" in doc["rejection_reason"]


@pytest.mark.asyncio
async def test_rejected_order_not_reused_as_success(executor, real_price_map):
    """2026-12-22 修复：已 rejected 的旧单（如桥队列号 -1 超时）再次提交时
    不能当作「复用成功」返回，否则上层把失败记成 ok 并关闭当天重试守卫。"""
    ex, db, qmt = executor
    px = real_price_map["603201"]
    await db.insert_one("zstock_orders", {
        "order_id": "o-rej", "stock_code": "603201", "broker_code": "603201.SH",
        "status": "rejected", "direction": "buy", "volume": 100, "price": px,
        "xt_order_id": -1, "claimed_at": "2026-12-22T09:15:01+08:00",
        "created_at": "2026-12-22T09:15:01+08:00", "fills": [], "commissions": [],
    })
    before = len(qmt.submitted)
    order = Order("o-rej", "603201", "buy", 100, price_type="limit", price=px)
    assert await ex.submit_order(order) is None
    assert len(qmt.submitted) == before  # 不重复下单，也不能算成功


@pytest.mark.asyncio
async def test_successful_submit_update_has_no_mongo_path_conflict(executor, real_price_map):
    """回归：提交成功落库的 update 不能把同一字段同时放进 $set 与 $setOnInsert
    （Mongo 报 code=40，曾导致 2026-12-22 9:15 卖单被误判失败）。"""
    ex, db, qmt = executor
    px = real_price_map["603201"]
    seen = []
    orig = db.update_one

    async def spy(collection, query, update, upsert=False):
        seen.append(update)
        return await orig(collection, query, update, upsert=upsert)

    db.update_one = spy
    order = Order("o-no-conflict", "603201", "buy", 100, price_type="limit", price=px)
    xt = await ex.submit_order(order)
    assert xt and int(xt) > 0
    assert any("$setOnInsert" in (u or {}) for u in seen)
    for u in seen:
        if isinstance(u, dict) and "$set" in u and "$setOnInsert" in u:
            assert not (set(u["$set"]) & set(u["$setOnInsert"]))
