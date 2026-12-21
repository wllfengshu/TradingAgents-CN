"""ExecutionStrategy：时段分支与 TWAP 失败路径。"""

from __future__ import annotations

from datetime import time as time_obj
from types import SimpleNamespace

import pytest

from zstock.common.entity.order_entity import Order
from zstock.order_management.timing import ExecutionStrategy


class StubExec:
    def __init__(self, fail_ids=None):
        self.fail_ids = set(fail_ids or [])
        self.submitted = []

    async def submit_order(self, order):
        self.submitted.append(order)
        return order.order_id not in self.fail_ids


@pytest.mark.parametrize(
    "hhmm,expected",
    [
        ((9, 18), "auction_sell"),
        ((9, 27), "closed"),
        ((10, 0), "twap_buy"),
        ((12, 0), "closed"),
        ((14, 52), "limit"),
        ((14, 58), "final"),
        ((15, 5), "closed"),
    ],
)
def test_get_current_strategy_windows(monkeypatch, hhmm, expected):
    strat = ExecutionStrategy(twap_interval_seconds=0)
    monkeypatch.setattr(strat, "_now_local", lambda: time_obj(hhmm[0], hhmm[1]))
    assert strat.get_current_strategy() == expected


@pytest.mark.asyncio
async def test_auction_forces_limit_and_defers_buys():
    strat = ExecutionStrategy(twap_interval_seconds=0)
    sell = Order("s1", "603201", "sell", 100, price_type="market", price=15.0)
    buy = Order("b1", "000060", "buy", 100, price_type="limit", price=4.0)
    stub = StubExec()
    report = await strat.execute_with_strategy([sell, buy], stub, strategy="auction_sell")
    assert sell.price_type == "limit"
    assert report["submitted"] == 1
    assert report["deferred"] == 1
    assert strat.execution_stats["auction_sell_count"] == 1


@pytest.mark.asyncio
async def test_twap_sell_stat_and_batch_failure():
    strat = ExecutionStrategy(twap_slices=2, twap_interval_seconds=0)
    sell = Order("s2", "601107", "sell", 200, price_type="limit", price=3.6)
    buy = Order("b2", "603201", "buy", 200, price_type="limit", price=15.0)
    stub = StubExec(fail_ids={"b2_B0"})
    report = await strat.execute_with_strategy([sell, buy], stub, strategy="twap_buy")
    assert strat.execution_stats["twap_sell_count"] == 1
    assert report["submitted"] >= 1
    assert report["failed"] >= 1


def test_lot_batches_edges():
    strat = ExecutionStrategy()
    assert strat._lot_batches(500, 5) == [100, 100, 100, 100, 100]
    assert strat._lot_batches(50, 5) == []
    assert strat._lot_batches(300, 1) == [300]


@pytest.mark.asyncio
async def test_twap_zero_interval_submits_all_batches_without_sleep(monkeypatch):
    """早盘定点用 twap_interval_seconds=0：5 批连续提交，批次间不 sleep。"""
    import zstock.order_management.timing as timing_mod

    slept = []

    async def _no_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(timing_mod.asyncio, "sleep", _no_sleep)
    strat = ExecutionStrategy(twap_slices=5, twap_interval_seconds=0, settle_poll_rounds=0)
    buy = Order("b3", "603201", "buy", 500, price_type="limit", price=15.0)
    stub = StubExec()
    report = await strat.execute_with_strategy([buy], stub, strategy="twap_buy")
    assert report["submitted"] == 5
    assert len(stub.submitted) == 5
    assert slept == []


class _SettleTrackingExec(StubExec):
    """2026-12-14 新增：带 poll_broker_reports/get_account_info 的桩，用于
    验证 claim 2/4 修复——卖单提交后到买单提交前有没有真的等一等、买单
    有没有真的按实时现金兜底检查。"""

    def __init__(self, cash_after_settle: float, fail_ids=None):
        super().__init__(fail_ids=fail_ids)
        self.poll_count = 0
        self._cash = cash_after_settle

    async def poll_broker_reports(self):
        self.poll_count += 1

    def get_account_info(self):
        return {"cash": self._cash, "total_value": self._cash}


@pytest.mark.asyncio
async def test_twap_buy_waits_for_sell_settlement_before_buying():
    """2026-12-14 修复claim 2/4：先卖后买之间要先轮询一轮成交回报，不能
    提交完卖单立刻就按预估现金提交买单。"""
    strat = ExecutionStrategy(
        twap_interval_seconds=0, settle_poll_rounds=2, settle_poll_interval_seconds=0
    )
    sell = Order("s1", "601107", "sell", 100, price_type="limit", price=3.6)
    buy = Order("b1", "603201", "buy", 100, price_type="limit", price=15.0)
    stub = _SettleTrackingExec(cash_after_settle=1_000_000.0)
    await strat.execute_with_strategy([sell, buy], stub, strategy="twap_buy")
    assert stub.poll_count == 2


@pytest.mark.asyncio
async def test_twap_buy_does_not_wait_when_no_sell_orders():
    """没有卖单时不存在"先卖后买"的顺序依赖，不需要等待结算。"""
    strat = ExecutionStrategy(
        twap_interval_seconds=0, settle_poll_rounds=2, settle_poll_interval_seconds=0
    )
    buy = Order("b1", "603201", "buy", 100, price_type="limit", price=15.0)
    stub = _SettleTrackingExec(cash_after_settle=1_000_000.0)
    await strat.execute_with_strategy([buy], stub, strategy="twap_buy")
    assert stub.poll_count == 0


@pytest.mark.asyncio
async def test_twap_buy_skips_batch_exceeding_real_time_cash():
    """2026-12-14 修复claim 4：买单金额超过实时查到的现金（卖单可能没有
    完全成交，不能信订单生成阶段"卖单全额回款"那个预估），应该跳过，
    不能硬提交导致资金不足被柜台拒单。"""
    strat = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, settle_poll_rounds=0)
    # 买单金额 100股*15元=1500，实时现金只有1000——明显不够。
    buy = Order("b1", "603201", "buy", 100, price_type="limit", price=15.0)
    stub = _SettleTrackingExec(cash_after_settle=1000.0)
    report = await strat.execute_with_strategy([buy], stub, strategy="twap_buy")
    assert report["submitted"] == 0
    assert report["failed"] == 1
    assert stub.submitted == []


@pytest.mark.asyncio
async def test_twap_buy_submits_when_real_time_cash_sufficient():
    """实时现金足够时正常提交，不被这层新增的检查误伤。"""
    strat = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, settle_poll_rounds=0)
    buy = Order("b1", "603201", "buy", 100, price_type="limit", price=15.0)
    stub = _SettleTrackingExec(cash_after_settle=100_000.0)
    report = await strat.execute_with_strategy([buy], stub, strategy="twap_buy")
    assert report["submitted"] == 1
    assert len(stub.submitted) == 1


@pytest.mark.asyncio
async def test_twap_buy_real_cash_check_skipped_when_executor_lacks_account_info():
    """注入的测试桩/简化执行器没有 get_account_info 时（比如原有的
    StubExec），不应该因为这层新增检查而报错或影响行为——直接跳过这层
    检查，这是对既有调用方的向后兼容保证。"""
    strat = ExecutionStrategy(twap_interval_seconds=0, settle_poll_rounds=0)
    buy = Order("b1", "603201", "buy", 100, price_type="limit", price=15.0)
    stub = StubExec()
    report = await strat.execute_with_strategy([buy], stub, strategy="twap_buy")
    assert report["submitted"] == 1


class _PriceAwareExec(_SettleTrackingExec):
    """带批量行情的执行器桩，用于验证批次订单限价补齐。"""

    def get_price_map(self, codes):
        return {c: 15.0 for c in codes}


@pytest.mark.asyncio
async def test_prefill_price_enables_real_cash_check():
    """订单生成常给出 limit价 None：批次订单继承空价会让实时现金检查整层
    失效（px=0 → 不比较也不扣预算）。补价后 100股×15 > 现金1000 应被拦截。"""
    strat = ExecutionStrategy(twap_slices=1, twap_interval_seconds=0, settle_poll_rounds=0)
    buy = Order("b1", "603201", "buy", 100, price_type="limit", price=None)
    stub = _PriceAwareExec(cash_after_settle=1000.0)
    report = await strat.execute_with_strategy([buy], stub, strategy="twap_buy")
    assert report["submitted"] == 0
    assert report["failed"] == 1
    assert stub.submitted == []
    assert buy.price == 15.0


@pytest.mark.asyncio
async def test_reused_orders_not_counted_as_submitted_and_no_settle_wait(monkeypatch):
    """重复触发：所有订单命中已有桥序号被跳过重发时，不得虚报"提交 N 笔"，
    也不得再等 3 轮×2 秒的卖单成交回报（本轮没有任何新委托）。"""
    import zstock.order_management.broker as broker_mod

    monkeypatch.setattr(broker_mod, "last_submit_was_reused", lambda: True)
    strat = ExecutionStrategy(
        twap_slices=5, twap_interval_seconds=0,
        settle_poll_rounds=2, settle_poll_interval_seconds=0,
    )
    sell = Order("s1", "601107", "sell", 100, price_type="limit", price=3.6)
    buy = Order("b1", "603201", "buy", 500, price_type="limit", price=15.0)
    stub = _PriceAwareExec(cash_after_settle=1_000_000.0)
    report = await strat.execute_with_strategy([sell, buy], stub, strategy="twap_buy")
    assert report["submitted"] == 0
    assert report["failed"] == 0
    assert report["reused"] == 6  # 1 卖 + 5 批买
    assert stub.poll_count == 0
    assert strat.execution_stats["twap_sell_count"] == 0


@pytest.mark.asyncio
async def test_new_sell_still_waits_for_settlement():
    """真有新卖单提交时仍保留"先卖后买"的成交回报等待，资金风控不退化。"""
    strat = ExecutionStrategy(
        twap_slices=1, twap_interval_seconds=0,
        settle_poll_rounds=2, settle_poll_interval_seconds=0,
    )
    sell = Order("s1", "601107", "sell", 100, price_type="limit", price=3.6)
    buy = Order("b1", "603201", "buy", 100, price_type="limit", price=15.0)
    stub = _PriceAwareExec(cash_after_settle=1_000_000.0)
    report = await strat.execute_with_strategy([sell, buy], stub, strategy="twap_buy")
    assert report["submitted"] == 2
    assert stub.poll_count == 2


@pytest.mark.asyncio
async def test_twap_buy_cash_shortage_deferred_flag_for_resubmit():
    """2026-12-21 修复：补发买单路径只有买单腿，现金不足应记 deferred（等待回款），
    而不是记 failed/error 当硬失败处理。"""
    strat = ExecutionStrategy(
        twap_slices=1, twap_interval_seconds=0, settle_poll_rounds=0,
        cash_shortage_deferred=True,
    )
    buy = Order("b1", "603201", "buy", 100, price_type="limit", price=15.0)
    stub = _SettleTrackingExec(cash_after_settle=1000.0)
    report = await strat.execute_with_strategy([buy], stub, strategy="twap_buy")
    assert report["submitted"] == 0
    assert report["deferred"] == 1
    assert report["failed"] == 0
    assert any("推迟" in d for d in report["failure_details"])
    assert stub.submitted == []
