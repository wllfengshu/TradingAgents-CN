"""同日同代码同方向再次下单：重复触发不重发，真实新需求不能被吞掉。"""

from __future__ import annotations

import pandas as pd
import pytest

from test.zstock.order_management.test.conftest import FakeQMT, make_position
from zstock.common.entity.order_entity import Order
from zstock.data_management.stores import order_store
from zstock.order_management.broker import XtQuantExecutor
from zstock.order_management.orders import OrderGenerator, TradeSettlement
from zstock.order_management.pipeline import OrderManagementPipeline
from zstock.order_management.timing import ExecutionStrategy

CODE = "600000"
SELL = f"20260105-{CODE}-S"
BUY = f"20260105-{CODE}-B"


def _order(direction, volume):
    return Order(
        order_id=SELL if direction == "sell" else BUY,
        stock_code=CODE, direction=direction, volume=volume, price_type="limit", price=10.0,
    )


def _doc(order_id, status, volume, filled=0):
    return {"order_id": order_id, "status": status, "volume": volume, "filled_volume": filled}


def _resolve(order, docs, **kw):
    return OrderGenerator.resolve_repeat_orders([order], docs, **kw)


@pytest.mark.parametrize("docs", [[], [_doc(BUY, "created", 500)]])
def test_first_attempt_and_unsent_retry_keep_id(docs):
    out, covered = _resolve(_order("buy", 500), docs)
    assert [(o.order_id, o.volume) for o in out] == [(BUY, 500)]
    assert covered == 0


def test_identical_rerun_is_covered_by_inflight_order():
    out, covered = _resolve(_order("buy", 500), [_doc(BUY, "pending", 500)])
    assert out == [] and covered == 1


def test_only_uncovered_part_is_added():
    out, _ = _resolve(_order("buy", 800), [_doc(BUY, "partial_filled", 500, filled=200)])
    assert [(o.order_id, o.volume) for o in out] == [(f"20260105-{CODE}-R2-B", 500)]
    assert out[0].order_id.endswith("-B")  # web 补买任务按结尾识别买单


def test_new_need_after_fill_gets_next_sequence():
    docs = [_doc(BUY, "created", 1000), _doc(f"{BUY}_B0", "filled", 500, 500),
            _doc(f"20260105-{CODE}-R2-B", "filled", 300, 300)]
    out, _ = _resolve(_order("buy", 200), docs)
    assert [(o.order_id, o.volume) for o in out] == [(f"20260105-{CODE}-R3-B", 200)]


def test_sell_uses_position_gap_not_frozen_quantity():
    # 持仓 1000，在途卖单冻结 400，目标清仓：还要再卖 600，而不是 600-400
    out, _ = _resolve(
        _order("sell", 600), [_doc(SELL, "pending", 400)],
        position_map={CODE: {"volume": 1000, "can_use_volume": 600}}, target_map={},
    )
    assert [o.volume for o in out] == [600]


@pytest.mark.parametrize("status", ["rejected", "cancelled"])
def test_rejected_order_is_not_silently_resent(status):
    out, covered = _resolve(_order("buy", 500), [_doc(BUY, status, 500)])
    assert [o.order_id for o in out] == [BUY] and covered == 0


def test_other_codes_and_tasks_are_ignored():
    docs = [_doc("20260105-600001-B", "filled", 500, 500), _doc("NOON-2026-01-05-0001-600000", "filled", 1, 1)]
    out, _ = _resolve(_order("buy", 500), docs)
    assert out[0].order_id == BUY


def _pipe(fake_db, volume):
    prices = {CODE: 10.0}
    exe = XtQuantExecutor(qmt_util=FakeQMT(
        prices, positions=[make_position(CODE, volume, 10.0)], capital=1_000_000))
    exe._db_service = fake_db
    return OrderManagementPipeline(
        order_generator=OrderGenerator(), xtquant_executor=exe,
        trade_settlement=TradeSettlement(),
        execution_strategy=ExecutionStrategy(twap_interval_seconds=0, settle_poll_rounds=0),
        database_service=fake_db, suppress_failure_alerts=True,
    )


async def _sell_down_to(pipe, shares):
    return await pipe.execute_full_pipeline(
        pd.DataFrame([{"code": CODE, "target_shares": shares}]),
        trade_date="2026-01-05", price_map={CODE: 10.0}, total_capital=1_000_000, strategy="twap_buy",
    )


@pytest.mark.asyncio
async def test_second_sell_after_fill_reaches_broker(fake_db):
    first = await _sell_down_to(_pipe(fake_db, 1000), 600)
    assert first["statistics"]["orders_submitted"] == 1
    await order_store.update_order(SELL, {"status": "filled", "filled_volume": 400})
    second = await _sell_down_to(_pipe(fake_db, 600), 100)
    assert second["statistics"]["orders_submitted"] == 1
    doc = await order_store.get_order(f"20260105-{CODE}-R2-S")
    assert doc["volume"] == 500


@pytest.mark.asyncio
async def test_refuses_to_trade_when_day_orders_unreadable(fake_db, monkeypatch):
    async def _boom(_day):
        raise RuntimeError("db down")

    monkeypatch.setattr(order_store, "orders_on_day", _boom)
    out = await _sell_down_to(_pipe(fake_db, 1000), 600)
    assert out["status"] == "failed"
    assert out["statistics"]["orders_submitted"] == 0
