"""执行策略：用真实订单量做整手拆批，executor 为可注入桩。"""

from types import SimpleNamespace

import pytest

from zstock.order_management.timing import ExecutionStrategy
from zstock.common.entity.order_entity import Order


class StubExecutor:
    def __init__(self, fail_ids=None):
        self.submitted = []
        self.fail_ids = set(fail_ids or [])

    async def submit_order(self, order):
        if order.order_id in self.fail_ids:
            return None
        self.submitted.append(order)
        return 1


def _order(oid, code, direction, volume):
    return Order(order_id=oid, stock_code=code, direction=direction, volume=volume)


def test_lot_batches_real_round_lots():
    assert ExecutionStrategy._lot_batches(0, 5) == []
    assert ExecutionStrategy._lot_batches(80, 5) == []
    assert ExecutionStrategy._lot_batches(150, 5) == []
    batches = ExecutionStrategy._lot_batches(1000, 5)
    assert batches
    assert sum(batches) == 1000
    assert all(b % 100 == 0 and b > 0 for b in batches)


@pytest.mark.asyncio
async def test_auction_sell_defers_buys():
    strat = ExecutionStrategy(twap_interval_seconds=0)
    sell = _order("s1", "603201", "sell", 500)
    buy = _order("b1", "000060", "buy", 400)
    exe = StubExecutor()
    report = await strat.execute_with_strategy([sell, buy], exe, strategy="auction_sell")
    assert report["submitted"] == 1
    assert report["deferred"] == 1
    assert report["failed"] == 0
    assert exe.submitted[0].direction == "sell"


@pytest.mark.asyncio
async def test_twap_buy_splits_lots_then_submits():
    strat = ExecutionStrategy(twap_slices=5, twap_interval_seconds=0)
    sell = _order("s1", "601107", "sell", 200)
    buy = _order("b1", "603201", "buy", 1000)
    exe = StubExecutor()
    report = await strat.execute_with_strategy([sell, buy], exe, strategy="twap_buy")
    assert report["failed"] == 0
    assert report["submitted"] == 1 + len(ExecutionStrategy._lot_batches(1000, 5))
    assert any(o.order_id.endswith("_B0") for o in exe.submitted)


@pytest.mark.asyncio
async def test_twap_single_slice_uses_parent_order_id():
    strat = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0)
    buy = _order("20261218-511090-B", "511090", "buy", 300)
    exe = StubExecutor()
    report = await strat.execute_with_strategy([buy], exe, strategy="twap_buy")
    assert report["failed"] == 0
    assert report["submitted"] == 1
    assert exe.submitted[0].order_id == "20261218-511090-B"
    assert "_B" not in exe.submitted[0].order_id


@pytest.mark.asyncio
async def test_twap_skips_odd_lot_buy():
    strat = ExecutionStrategy(twap_interval_seconds=0)
    buy = _order("b1", "000060", "buy", 80)
    report = await strat.execute_with_strategy([buy], StubExecutor(), strategy="twap_buy")
    assert report["failed"] == 1
    assert report["submitted"] == 0


@pytest.mark.asyncio
async def test_final_rejects_odd_lot_and_submits_rest():
    strat = ExecutionStrategy()
    odd = _order("b1", "000060", "buy", 150)
    ok = _order("b2", "603201", "buy", 300)
    sell = _order("s1", "601107", "sell", 200)
    exe = StubExecutor()
    report = await strat.execute_with_strategy([odd, ok, sell], exe, strategy="final")
    assert report["failed"] == 1
    assert report["submitted"] == 2


@pytest.mark.asyncio
async def test_closed_and_unknown_mark_all_failed():
    strat = ExecutionStrategy()
    orders = [_order("b1", "603201", "buy", 100)]
    closed = await strat.execute_with_strategy(orders, StubExecutor(), strategy="closed")
    assert closed["failed"] == 1
    unknown = await strat.execute_with_strategy(orders, StubExecutor(), strategy="mystery")
    assert unknown["failed"] == 1


def test_get_current_strategy_is_one_of_known():
    name = ExecutionStrategy().get_current_strategy()
    assert name in {"auction_sell", "twap_buy", "limit", "final", "closed"}


def test_stats_reset():
    strat = ExecutionStrategy()
    strat.execution_stats["twap_buy_count"] = 3
    stats = strat._get_strategy_stats()
    assert stats["twap_buy_count"] == 3
    strat._reset_stats()
    assert strat._get_strategy_stats()["twap_buy_count"] == 0


class QuoteStubExecutor(StubExecutor):
    """带行情与账户信息的桩：用于验证开盘价定价与实时现金检查。"""

    def __init__(self, quotes=None, cash=None):
        super().__init__()
        self._quotes = quotes or {}
        self._cash = cash

    def get_quote_map(self, codes):
        return {c: dict(self._quotes[c]) for c in codes if c in self._quotes}

    def get_price_map(self, codes):
        return {c: float(self._quotes[c].get("lastPrice") or 0.0)
                for c in codes if c in self._quotes and float(self._quotes[c].get("lastPrice") or 0.0) > 0}

    def get_account_info(self):
        return {"cash": self._cash} if self._cash is not None else {}


@pytest.mark.asyncio
async def test_open_auction_mode_submits_buy_when_cash_enough():
    """改动1：早盘模式有卖单不再一刀切推迟买单；现金够的买单在首拍就报。"""
    strat = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, open_auction_mode=True)
    sell = _order("s1", "601107", "sell", 100)
    buy = _order("20261218-511090-B", "511090", "buy", 100)
    # 买单 100 股 × 现价 10 = 1000，现金 5000 足够
    exe = QuoteStubExecutor(
        quotes={"601107": {"open": 20.0, "lastPrice": 20.0},
                "511090": {"open": 10.0, "lastPrice": 10.0}},
        cash=5000.0,
    )
    report = await strat.execute_with_strategy([sell, buy], exe, strategy="twap_buy")
    assert report["deferred"] == 0
    assert report["failed"] == 0
    assert report["submitted"] == 2
    assert {o.direction for o in exe.submitted} == {"sell", "buy"}


@pytest.mark.asyncio
async def test_open_auction_mode_defers_buy_when_cash_short():
    """改动1：现金不足、依赖卖单回款的买单仍推迟。"""
    strat = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, open_auction_mode=True)
    sell = _order("s1", "601107", "sell", 100)
    buy = _order("20261218-511090-B", "511090", "buy", 100)
    exe = QuoteStubExecutor(
        quotes={"601107": {"open": 20.0, "lastPrice": 20.0},
                "511090": {"open": 10.0, "lastPrice": 10.0}},
        cash=100.0,  # 远不够 1000
    )
    report = await strat.execute_with_strategy([sell, buy], exe, strategy="twap_buy")
    assert report["submitted"] == 1  # 只有卖单
    assert report["deferred"] == 1
    assert all(o.direction == "sell" for o in exe.submitted)


@pytest.mark.asyncio
async def test_auction_wide_price_reprices_to_limits():
    """集合竞价宽价：卖报跌停、买报涨停，统一按开盘价撮合，裁剪交给 broker。"""
    strat = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, auction_wide_price=True)
    sell = _order("s1", "601107", "sell", 100)
    buy = _order("b1", "511090", "buy", 100)
    exe = QuoteStubExecutor(
        quotes={"601107": {"open": 20.0, "lastPrice": 99.0, "lowLimit": 18.0, "highLimit": 22.0},
                "511090": {"open": 10.0, "lastPrice": 99.0, "lowLimit": 9.0, "highLimit": 11.0}},
        cash=5000.0,
    )
    await strat.execute_with_strategy([sell, buy], exe, strategy="twap_buy")
    by_id = {o.order_id: o.price for o in exe.submitted}
    assert by_id["s1"] == 18.0  # 卖报跌停价
    assert by_id["b1"] == 11.0  # 买报涨停价


@pytest.mark.asyncio
async def test_auction_wide_price_falls_back_to_preclose():
    """缺涨跌停价时用昨收±10%估算，仍缺则不动原价。"""
    strat = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, auction_wide_price=True)
    # 有昨收、无涨跌停价 → 昨收×0.9 / ×1.1
    sell = _order("s1", "601107", "sell", 100)
    buy = _order("b1", "511090", "buy", 100)
    exe = QuoteStubExecutor(
        quotes={"601107": {"lastClose": 20.0},
                "511090": {"lastClose": 10.0}},
        cash=5000.0,
    )
    await strat.execute_with_strategy([sell, buy], exe, strategy="twap_buy")
    by_id = {o.order_id: o.price for o in exe.submitted}
    assert by_id["s1"] == 18.0
    assert by_id["b1"] == 11.0


@pytest.mark.asyncio
async def test_buy_cap_at_open_never_chases():
    """改动4：补发买单限价封顶 min(开盘价, 现价)，不追高。"""
    strat = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, buy_cap_at_open=True)
    buy = _order("b1", "511090", "buy", 100)
    # 现价高于开盘价 → 取开盘价
    exe = QuoteStubExecutor(
        quotes={"511090": {"open": 10.0, "lastPrice": 10.8}}, cash=5000.0
    )
    await strat.execute_with_strategy([buy], exe, strategy="twap_buy")
    assert exe.submitted[0].price == 10.0

    # 现价低于开盘价 → 取现价（更低价更容易成交，不追高）
    exe2 = QuoteStubExecutor(
        quotes={"511090": {"open": 10.0, "lastPrice": 9.7}}, cash=5000.0
    )
    strat2 = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, buy_cap_at_open=True)
    await strat2.execute_with_strategy([buy], exe2, strategy="twap_buy")
    assert exe2.submitted[0].price == 9.7


@pytest.mark.asyncio
async def test_resubmit_repricing_edges_keep_original_price():
    """2026-12-21 补强：宽价/封顶重定价拿不到有效价时保持原价不动。"""
    from zstock.common.entity.order_entity import Order

    buy = Order("b1", "511090", "buy", 100, price_type="limit", price=10.5)
    strat = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, buy_cap_at_open=True)
    exe = QuoteStubExecutor(quotes={"511090": {}}, cash=5000.0)
    await strat.execute_with_strategy([buy], exe, strategy="twap_buy")
    assert exe.submitted[0].price == 10.5

    sell = Order("s1", "601107", "sell", 100, price_type="limit", price=20.0)
    buy2 = Order("b2", "511090", "buy", 100, price_type="limit", price=10.0)
    strat2 = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, auction_wide_price=True)
    exe2 = QuoteStubExecutor(quotes={"601107": {}, "511090": {}}, cash=5000.0)
    await strat2.execute_with_strategy([sell, buy2], exe2, strategy="twap_buy")
    assert {o.order_id: o.price for o in exe2.submitted} == {"s1": 20.0, "b2": 10.0}
