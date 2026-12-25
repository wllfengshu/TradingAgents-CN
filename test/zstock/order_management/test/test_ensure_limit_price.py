"""XtQuantExecutor._ensure_limit_price：涨跌停裁剪 + 跌停不买 + 涨停不卖。"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from zstock.common.entity.order_entity import Order
from zstock.order_management.broker import XtQuantExecutor
from test.zstock.order_management.test.conftest import FakeDB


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
                "open": float(t.get("open") or 0.0),
                "lastClose": last_close,
                "highLimit": limit_price(last_close, ratio, up=True) if last_close > 0 else 0.0,
                "lowLimit": limit_price(last_close, ratio, up=False) if last_close > 0 else 0.0,
                "time": t.get("time"),
            }
        return out


@pytest.fixture
def executor(monkeypatch):
    qmt = _RealShapedQMT({})
    ex = XtQuantExecutor(qmt_util=qmt)
    ex._db_service = FakeDB()
    # 涨跌停拦截会调用 record_limit_block 写 logs/limit_blocks/<当天>.jsonl（生产日志目录）。
    # 单测必须隔离这个副作用，否则跑一次测试就往生产日结摘要里灌 4 条 601398 假拦截。
    from web.backend import limit_order_audit as audit
    monkeypatch.setattr(audit, "record_limit_block", lambda **kwargs: None)
    return ex, qmt


def _now_ms():
    return int(datetime.now(ZoneInfo("Asia/Shanghai")).timestamp() * 1000)


def test_limit_block_never_writes_production_log(executor, monkeypatch, tmp_path):
    """涨跌停单测不得把假拦截写进 logs/limit_blocks/<当天>.jsonl（会污染日结摘要）。"""
    from web.backend import limit_order_audit as audit

    called = []
    monkeypatch.setattr(audit, "record_limit_block", lambda **kw: called.append(kw))
    # 把日志目录指到临时目录，作为第二道保险：即使有人绕过 mock 也不会碰生产目录。
    monkeypatch.setattr(audit, "_LIMIT_LOG_DIR", tmp_path)

    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "open": 8.01, "lastPrice": 8.05, "time": _now_ms()}
    order = Order("o-dn-test", "601398", "buy", 100, price_type="limit", price=None)
    assert ex._ensure_limit_price(order, "601398.SH") is None
    assert order.price is None
    assert called and called[0]["code"] == "601398"
    assert not list(tmp_path.glob("*.jsonl")), "不应真的落盘"


def test_buy_at_computed_limit_up_price_is_accepted_for_queue(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "time": _now_ms()}  # 涨停价算出来是 9.79
    order = Order("o-limit-up", "601398", "buy", 100, price_type="limit", price=9.79)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price == 9.79


def test_sell_at_computed_limit_down_price_is_accepted_for_queue(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "time": _now_ms()}  # 跌停价算出来是 8.01
    order = Order("o-limit-down", "601398", "sell", 100, price_type="limit", price=8.01)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price == 8.01


def test_buy_above_limit_up_is_clamped(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "lastPrice": 9.79, "time": _now_ms()}
    order = Order("o-over", "601398", "buy", 100, price_type="limit", price=10.5)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price == 9.79


def test_buy_at_limit_down_open_refused(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "open": 8.01, "lastPrice": 8.05, "time": _now_ms()}
    order = Order("o-dn", "601398", "buy", 100, price_type="limit", price=None)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price is None


def test_buy_near_limit_down_but_not_open_refused_if_last_at_limit(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "open": 8.5, "lastPrice": 8.01, "time": _now_ms()}
    order = Order("o-dn2", "601398", "buy", 100, price_type="limit", price=8.01)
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


def test_sell_at_limit_up_open_refused(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "open": 9.79, "lastPrice": 9.5, "time": _now_ms()}
    order = Order("o-up", "601398", "sell", 100, price_type="limit", price=9.78)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price is None


def test_sell_near_limit_up_but_not_open_accepted_if_last_below_limit(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "open": 9.0, "lastPrice": 9.5, "time": _now_ms()}
    order = Order("o-sell-ok", "601398", "sell", 100, price_type="limit", price=9.48)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price == 9.48


def test_sell_at_limit_up_last_refused(executor):
    ex, qmt = executor
    qmt._tick = {"lastClose": 8.9, "open": 9.0, "lastPrice": 9.79, "time": _now_ms()}
    order = Order("o-up2", "601398", "sell", 100, price_type="limit", price=9.7)
    ex._ensure_limit_price(order, "601398.SH")
    assert order.price is None
