"""端到端验证：XtQuantExecutor._ensure_limit_price 现在真的能用计算出来的
涨跌停价拒绝"涨停价买入/跌停价卖出"，不是只有 get_realtime_quote 返回值对，
链路接起来也要对。"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from zstock.common.entity.order_entity import Order
from zstock.order_management.broker import XtQuantExecutor
from test.order_management.test.conftest import FakeDB


class _RealShapedQMT:
    """只模拟 get_realtime_quote 用到的最小面：真实桥给 lastClose，不给 highLimit。"""

    def __init__(self, tick: dict):
        self._connected = True
        self._tick = tick

    def get_realtime_quote(self, codes):
        from zstock.common.utils.common_utils import limit_price, limit_ratio

        out = {}
        for c in codes:
            pure = c.split(".")[0]
            t = dict(self._tick)
            last_close = float(t.get("lastClose") or 0.0)
            ratio = limit_ratio(pure)
            out[c] = {
                "lastPrice": float(t.get("lastPrice") or 0.0),
                "highLimit": limit_price(last_close, ratio, up=True) if last_close > 0 else 0.0,
                "lowLimit": limit_price(last_close, ratio, up=False) if last_close > 0 else 0.0,
                "time": t.get("time"),
            }
        return out


@pytest.fixture
def executor():
    qmt = _RealShapedQMT({})
    ex = XtQuantExecutor(qmt_util=qmt, allow_mock=True)
    ex._db_service = FakeDB()
    ex.mock_mode = True
    return ex, qmt


def _now_ms():
    return int(datetime.now(ZoneInfo("Asia/Shanghai")).timestamp() * 1000)


def test_buy_at_computed_limit_up_price_is_refused(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "time": _now_ms()}  # 涨停价算出来是 9.79
    order = Order("o-limit-up", "601398", "buy", 100, price_type="limit", price=9.79)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price is None


def test_sell_at_computed_limit_down_price_is_refused(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "time": _now_ms()}  # 跌停价算出来是 8.01
    order = Order("o-limit-down", "601398", "sell", 100, price_type="limit", price=8.01)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price is None


def test_buy_below_computed_limit_up_price_is_accepted(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "time": _now_ms()}
    order = Order("o-ok", "601398", "buy", 100, price_type="limit", price=8.81)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price == 8.81


def test_stale_quote_refuses_regardless_of_price(executor):
    ex, qmt = executor
    stale_day = _now_ms() - 3 * 24 * 3600 * 1000
    qmt._tick = {"lastClose": 8.9, "time": stale_day}
    order = Order("o-stale", "601398", "buy", 100, price_type="limit", price=8.81)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price is None
