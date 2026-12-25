"""intraday_sim / intraday_backtest / intraday_grid UT（不连真实库/网络）。"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, time
from types import SimpleNamespace

import pandas as pd
import pytest

from web.backend.job_scripts import intraday_backtest as ib
from web.backend.job_scripts import intraday_grid as grid
from web.backend.job_scripts import intraday_sim as sim
from web.backend.job_scripts.intraday_sim import SharePos


class _Lot:
    def __init__(self, volume=0, can_use=0, rebuy=0, profit_on=False, profit_peak=0.0, cost=0.0):
        self.volume = volume
        self.can_use = can_use
        self.rebuy = rebuy
        self.profit_on = profit_on
        self.profit_peak = profit_peak
        self.cost = cost


class _Book:
    def __init__(self, lots=None, actions=None, rebuy_actions=None, cancelled=False):
        self.lots = lots or {}
        self.actions = actions or []
        self.rebuy_actions = rebuy_actions or []
        self._cancelled = cancelled
        self.targets = []
        self.opened = None
        self.synced = {}
        self.on_prices_calls = []

    def note_targets(self, codes):
        self.targets = list(codes)

    def on_open(self, opens, day):
        self.opened = (dict(opens), day)

    def on_prices(self, clock, closes):
        self.on_prices_calls.append((clock, dict(closes)))
        return list(self.actions)

    def on_cancel_and_rebuy(self, codes, closes):
        return list(self.rebuy_actions)

    def sync(self, code, volume, can_use, cost):
        self.synced[code] = (volume, can_use, cost)
        lot = self.lots.setdefault(code, _Lot())
        lot.volume = volume
        lot.can_use = can_use
        lot.cost = cost


# ---------------- intraday_sim helpers ----------------
def test_sim_time_and_price_helpers(monkeypatch):
    assert sim._parse_ts("2026-01-05 09:35:00") == datetime(2026, 1, 5, 9, 35, 0)
    assert sim._parse_ts("2026-01-05 09:35") == datetime(2026, 1, 5, 9, 35)
    assert sim._parse_ts("bad") is None

    assert sim._in_session(datetime(2026, 1, 5, 9, 30)) is False
    assert sim._in_session(datetime(2026, 1, 5, 10, 0)) is True
    assert sim._in_session(datetime(2026, 1, 5, 11, 30)) is True
    assert sim._in_session(datetime(2026, 1, 5, 12, 0)) is False
    assert sim._in_session(datetime(2026, 1, 5, 14, 0)) is True

    assert sim._decision_clock(datetime(2026, 1, 5, 11, 30)) == datetime(2026, 1, 5, 11, 29, 59)
    assert sim._decision_clock(datetime(2026, 1, 5, 15, 0)) == datetime(2026, 1, 5, 14, 59, 59)
    assert sim._decision_clock(datetime(2026, 1, 5, 10, 0)) == datetime(2026, 1, 5, 10, 0)

    assert sim._lots(0, 1, 1) == 0 and sim._lots(100000, 0, 1) == 0 and sim._lots(100000, 10, 0) == 0
    assert sim._lots(100000, 10, 0.5) == 5000
    assert sim._equity({}, 100.0, {}) == 100.0
    assert sim._equity({"600000": SharePos(100, 5, 100)}, 10.0, {"600000": 6.0}) == 610.0
    assert sim._equity({"600000": SharePos(100, 5, 100)}, 10.0, {}) == 10.0
    assert sim._last_prices({"a": SharePos(1, 2, 1), "b": SharePos(1, 3, 1)}, {"a": 9.0}) == {"a": 9.0, "b": 3.0}
    assert sim._bar_volume({}, "x") == 0.0
    assert sim._bar_volume({"x": sim._Px(1, 1, 5)}, "x") == 5.0

    monkeypatch.setattr(sim, "is_limit_down", lambda code, pre, px, d: pre == 10.0)
    monkeypatch.setattr(sim, "is_limit_up", lambda code, pre, px, d: pre == 20.0)
    assert sim._blocked_sell("x", 9, 10.0, "d") is True
    assert sim._blocked_sell("x", 9, None, "d") is False
    assert sim._blocked_buy("x", 9, 20.0, "d") is True
    assert sim._blocked_buy("x", 9, 0, "d") is False

    book = _Book(lots={"a": _Lot(100, 100, 0, True, 1.5), "b": _Lot(50, 50, 10)})
    snap = sim._snap(book)
    assert snap["a"] == (100, 100, 0, True, 1.5)
    sim._restore(book, "a", (0, 0, 0, False, 0.0))
    assert book.lots["a"].volume == 0 and book.lots["a"].profit_on is False
    sim._restore(book, "missing", snap["a"])
    sim._restore(book, "a", None)

    positions = {"a": SharePos(100, 5, 0)}
    sim._unlock(positions)
    assert positions["a"].can_use == 100
    book2 = _Book(lots={"gone": _Lot(10, 10, 0), "rebuy": _Lot(10, 10, 5)})
    sim._push(book2, positions)
    assert book2.lots["gone"].volume == 0
    assert book2.lots["rebuy"].volume == 0
    assert book2.synced["a"] == (100, 100, 5)


def test_day_bars_builder():
    frame = pd.DataFrame([
        {"trade_date": "2026-01-05 09:35:00", "open": 10.0, "close": 10.5, "volume": 100},
        {"trade_date": "2026-01-05 09:40:00", "open": 30.0, "close": 10.5, "volume": 0},  # 开盘异常 → 用收盘
        {"trade_date": "2026-01-05 09:45:00", "open": 5.0, "close": 10.0, "volume": 1},   # 开盘过低 → 用收盘
        {"trade_date": "2026-01-05 12:00:00", "open": 1.0, "close": 1.0, "volume": 1},    # 午休
        {"trade_date": "2026-01-06 09:35:00", "open": 1.0, "close": 1.0, "volume": 1},    # 非当天
        {"trade_date": "bad", "open": 1.0, "close": 1.0, "volume": 1},
        {"trade_date": "2026-01-05 09:50:00", "open": "x", "close": 1.0, "volume": 1},
        {"trade_date": "2026-01-05 09:55:00", "open": 1.0, "close": 0.0, "volume": 1},
    ])
    out = sim._day_bars({"600000.SH": frame, "bad": None}, "2026-01-05")
    times = [t.strftime("%H:%M") for t in out]
    assert times == ["09:35", "09:40", "09:45"]
    assert out[datetime(2026, 1, 5, 9, 35)]["600000"].open == 10.0
    assert out[datetime(2026, 1, 5, 9, 40)]["600000"].open == 10.5
    assert out[datetime(2026, 1, 5, 9, 45)]["600000"].open == 10.0
    # 无有效 bar / 无列
    assert sim._day_bars({"a": pd.DataFrame()}, "2026-01-05") == {}
    assert sim._day_bars({"a": pd.DataFrame([{"x": 1}])}, "2026-01-05") == {}


def test_sell_buy_rebalance_helpers(monkeypatch):
    monkeypatch.setattr(sim, "is_t0", lambda code: code == "511260")
    monkeypatch.setattr(sim, "is_equity_etf", lambda code: code.startswith("51"))
    book = _Book()
    trades = []
    positions = {"600000": SharePos(200, 10.0, 100), "511260": SharePos(100, 100.0, 100)}

    # sell 各种无效入参
    assert sim._sell(book, positions, 50.0, "missing", 100, 10.0, "2026-01-05", "r", trades, 0.001, 0.001) == 50.0
    assert sim._sell(book, positions, 50.0, "600000", 0, 10.0, "2026-01-05", "r", trades, 0.001, 0.001) == 50.0
    assert sim._sell(book, positions, 50.0, "600000", 10, 0, "2026-01-05", "r", trades, 0.001, 0.001) == 50.0
    # 非 T0 受 can_use 限制（100），部分卖出
    cash = sim._sell(book, positions, 50.0, "600000", 150, 11.0, "2026-01-05", "止盈", trades, 0.001, 0.001)
    assert positions["600000"].shares == 100 and positions["600000"].can_use == 0
    assert cash == pytest.approx(50.0 + 100 * 11.0 * (1 - 0.001 - 0.001))
    assert trades[-1]["reason"] == "止盈"
    # 剩余为 0 时删除持仓
    positions["600000"].can_use = 100
    cash2 = sim._sell(book, positions, cash, "600000", 100, 11.0, "2026-01-05", "r", trades, 0.001, 0.001)
    assert "600000" not in positions
    assert cash2 > cash
    # T0 卖出不收印花税
    cash3 = sim._sell(book, positions, 0.0, "511260", 50, 101.0, "2026-01-05", "r", trades, 0.001, 0.001)
    assert cash3 == pytest.approx(50 * 101.0)

    # buy
    trades2 = []
    book2 = _Book(lots={"600000": _Lot(0, 0, 0, True)})
    assert sim._buy(book2, {}, 1000.0, "600000", 0, 10.0, "d", "r", trades2, 0.001) == 1000.0
    assert sim._buy(book2, {}, 1000.0, "600000", 100, 0, "d", "r", trades2, 0.001) == 1000.0
    # 资金不足 → 能买 0 手
    assert sim._buy(book2, {}, 50.0, "600000", 100, 10.0, "d", "r", trades2, 0.001) == 50.0
    pos_map = {}
    cash = sim._buy(book2, pos_map, 100000.0, "600000", 1000, 10.0, "d", "调仓", trades2, 0.001)
    assert pos_map["600000"].shares == 1000 and pos_map["600000"].can_use == 0
    assert book2.lots["600000"].profit_on is False
    # 再次买入同一标的 → 均价更新，T0 can_use 增加
    pos_map["511260"] = SharePos(100, 100.0, 100)
    cash = sim._buy(book2, pos_map, cash, "511260", 100, 110.0, "d", "r", trades2, 0.001)
    assert pos_map["511260"].shares == 200 and pos_map["511260"].can_use == 200
    assert pos_map["511260"].cost == pytest.approx(105.0)

    # _rebalance
    monkeypatch.setattr(sim, "is_limit_down", lambda *a: False)
    monkeypatch.setattr(sim, "is_limit_up", lambda *a: False)
    book3 = _Book()
    trades3 = []
    positions3 = {"600000": SharePos(300, 10.0, 300), "511260": SharePos(100, 100.0, 100)}
    prices = {"600000": 12.0, "511260": 100.0, "999999": 0.0}
    cash = sim._rebalance(book3, positions3, 20000.0, {
        "600000": 0.1, "511260": 0.8, "999999": 0.1, "bad": 0.0,
    }, prices, {}, "2026-01-05", trades3, 0.001, 0.001)
    # 600000 减仓、511260 加仓
    assert any(t["code"] == "600000" and t["side"] == "sell" and t["reason"] == "调仓" for t in trades3)
    assert any(t["code"] == "511260" and t["side"] == "buy" for t in trades3)
    assert "bad" not in positions3
    assert cash >= 0

    # 涨跌停拦截分支
    monkeypatch.setattr(sim, "is_limit_down", lambda code, pre, px, d: code == "600000")
    monkeypatch.setattr(sim, "is_limit_up", lambda code, pre, px, d: code == "511260")
    trades4 = []
    sim._rebalance(_Book(), {"600000": SharePos(300, 10.0, 300)}, 1000.0,
                   {"600000": 0.1, "511260": 0.2},
                   {"600000": 12.0, "511260": 100.0}, {"600000": 12.0, "511260": 100.0},
                   "2026-01-05", trades4, 0.001, 0.001)
    assert trades4 == []


def _bars_df(rows):
    return pd.DataFrame(rows)


def test_simulate_day_paths(monkeypatch):
    # 无 bars
    res = sim.simulate_day(_Book(), {"a": SharePos(100, 5.0, 100)}, 10.0, {"a": 1.0}, {}, {}, "2026-01-05")
    assert res.equity == 510.0 and res.trades == []

    monkeypatch.setattr(sim, "is_limit_down", lambda *a: False)
    monkeypatch.setattr(sim, "is_limit_up", lambda *a: False)
    monkeypatch.setattr(sim, "is_equity_etf", lambda code: False)
    monkeypatch.setattr(sim, "is_t0", lambda code: False)

    rows = [
        {"trade_date": "2026-01-05 09:35:00", "open": 10.0, "close": 10.0, "volume": 100},
        {"trade_date": "2026-01-05 14:55:00", "open": 10.5, "close": 10.8, "volume": 100},
        {"trade_date": "2026-01-05 15:00:00", "open": 10.8, "close": 10.9, "volume": 100},
    ]
    bars = {"600000": _bars_df(rows), "511090": _bars_df(rows)}

    # risk=True：09:35 一笔 blocked 被 restore 跳过 + 一笔正常卖出；14:55 尾盘买回
    book = _Book(
        lots={"600000": _Lot(100, 100, 0, True, 11.0), "511090": _Lot(100, 100, 0)},
        actions=[
            {"code": "600000", "volume": 100, "price": 10.0, "reason": "止盈"},
            {"code": "511090", "volume": 100, "price": 10.0, "reason": "止盈"},
        ],
        rebuy_actions=[
            {"action": "sell", "code": "511090", "volume": 100},
            {"action": "buy", "code": "600000", "volume": 100},
            {"action": "buy", "code": "511260", "volume": 100},
        ],
    )
    # 让 600000 在 14:55 那根 K 被 blocked（limit_down），09:35 正常卖
    state = {"blocked_calls": 0}

    def _limit_down(code, pre, px, d):
        state["blocked_calls"] += 1
        return code == "600000" and state["blocked_calls"] >= 3

    monkeypatch.setattr(sim, "is_limit_down", _limit_down)
    monkeypatch.setattr(sim, "is_limit_up", lambda code, pre, px, d: False)
    positions = {"600000": SharePos(200, 9.0, 200), "511090": SharePos(100, 9.0, 100)}
    # on_prices 仅返回 600000 卖出（正常）；rebuy 时 600000 被拦截、511260 无 bars→volume 0 跳过
    book2 = _Book(
        lots={"600000": _Lot(200, 200, 0), "511090": _Lot(100, 100, 0)},
        actions=[{"code": "600000", "volume": 100, "price": 10.0, "reason": "止盈"}],
        rebuy_actions=[
            {"action": "sell", "code": "511090", "volume": 100},
            {"action": "buy", "code": "600000", "volume": 100},
            {"action": "buy", "code": "999999", "volume": 100},
        ],
    )
    res2 = sim.simulate_day(
        book2, positions, 1000.0, {"600000": 1.0},
        {"600000": _bars_df(rows), "999999": _bars_df(rows)},
        {"600000": 10.0}, "2026-01-05", risk=True,
    )
    assert res2.equity > 0
    assert any(t["reason"] == "止盈" for t in res2.trades)
    assert book2.opened is not None and "600000" in book2.targets

    # risk=False 分支 + cancelled=True 不触发买回
    book3 = _Book(cancelled=True)
    res3 = sim.simulate_day(book3, {}, 1000.0, {}, {"600000": _bars_df(rows)}, {}, "2026-01-05", risk=False)
    assert res3.equity == 1000.0

    # on_prices 返回 blocked 动作 → restore；用 volume=0 拦截
    zero_rows = [{"trade_date": "2026-01-05 09:35:00", "open": 10.0, "close": 10.0, "volume": 0}]
    book4 = _Book(lots={"600000": _Lot(100, 100, 0, True, 11.0)},
                  actions=[{"code": "600000", "volume": 100, "price": 10.0, "reason": "止盈"}])
    positions4 = {"600000": SharePos(100, 9.0, 100)}
    res4 = sim.simulate_day(book4, positions4, 0.0, {"600000": 1.0}, {"600000": _bars_df(zero_rows)}, {}, "2026-01-05")
    assert res4.trades == [] and book4.lots["600000"].volume == 100


# ---------------- intraday_backtest ----------------
def test_close_map_minute_book_weights_hist(monkeypatch):
    assert ib._close_map(None) == {}
    assert ib._close_map(pd.DataFrame()) == {}
    assert ib._close_map(pd.DataFrame([{"x": 1}])) == {}
    frame = pd.DataFrame([
        {"trade_date": "2026-01-05", "close": "10.5"},
        {"trade_date": "2026-01-06 00:00:00", "close": "bad"},
        {"trade_date": "2026-01-07", "close": 0},
        {"trade_date": "", "close": 5},
    ])
    assert ib._close_map(frame) == {"2026-01-05": 10.5}
    # 有 trade_date 但没有 close 列
    assert ib._close_map(pd.DataFrame([{"trade_date": "2026-01-05"}])) == {}

    class _Client:
        def __init__(self):
            self.calls = []

        def get_bars(self, codes, start, end, frequency=None, fq=None):
            self.calls.append(tuple(codes))
            code = codes[0]
            if code == "BAD":
                return {code: None}
            if code == "EMPTY":
                return {code: pd.DataFrame()}
            if code == "NOCOL":
                return {code: pd.DataFrame([{"x": 1}])}
            return {code: pd.DataFrame([
                {"trade_date": "2026-01-05 09:35:00", "close": 1.0},
                {"trade_date": "2026-01-05 09:40:00", "close": 1.1},
                {"trade_date": "2026-01-06 09:35:00", "close": 1.2},
            ])}

    client = _Client()
    mb = ib._MinuteBook(client, "2026-01-01", "2026-01-31")
    mb.ensure(["600000.SH", "BAD", "EMPTY", "NOCOL"])
    assert mb.ensure(["600000.SH"]) is None
    assert client.calls.count(("600000",)) == 1
    assert len(mb.by_code_day["600000"]) == 2
    assert list(mb.day(["600000", "BAD"], "2026-01-05")) == ["600000"]
    assert mb.day(["600000"], "2026-01-09") == {}

    # _weights
    pos = {"a": SharePos(100, 5.0, 100), "b": SharePos(100, 2.0, 100), "c": SharePos(0, 2.0, 0)}
    w = ib._weights(pos, 800.0, {"a": 10.0})
    assert w["a"] == pytest.approx(0.5)
    assert w["b"] == pytest.approx(0.1) and "c" not in w
    assert ib._weights({}, 0.0, {}) == {}

    # _Hist
    appended = []
    monkeypatch.setattr(ib, "_append_book_bars", lambda rows, asset, day_ohlcv: (
        rows.append({"close": list(day_ohlcv.values())[0]["close"].iloc[0]}),
        appended.append(tuple(day_ohlcv)),
    ))
    hist = ib._Hist({"a": {"2026-01-05": 10.0}, "b": {}})
    hist.add("2026-01-05")
    hist.add("2026-01-06")
    assert len(hist.index_rows) == 1 and appended == [("a",)]


def test_backtest_target_for_and_stats(monkeypatch):
    class _Strategy:
        def __init__(self, fail=False, summary=None):
            self.fail = fail
            self.summary = summary
            self.calls = []

        async def score_signals(self, day):
            self.calls.append(("score", day))
            if self.fail:
                raise RuntimeError("score fail")
            return {"s": 1}

        async def execute_full_pipeline(self, **kw):
            self.calls.append(("exec", kw))
            if self.fail:
                raise RuntimeError("exec fail")
            return self.summary or {}

    monkeypatch.setattr(ib, "needs_book_trade", lambda cur, prop, **kw: False)
    monkeypatch.setattr(ib, "weight_map", lambda x: dict(x) if isinstance(x, dict) else x)
    monkeypatch.setattr(ib, "park_treasury", lambda x: x)
    monkeypatch.setattr(ib, "holdings_frame", lambda x: x)

    pos = {"600000": SharePos(100, 10.0, 100)}
    dec_w = SimpleNamespace(weights={"600000.SH": 0.5, "x": 0.0}, state="attack")
    # state 不同 → 走 proposed；权重过滤
    async def _t1():
        return await ib._target_for(
            _Strategy(), dec_w, "2026-01-05", pos, 1000.0, {"600000": 11.0},
            [{"close": 3000}], {"600000": [0.1]}, "defense", True, 0.03, 0.9)
    target, state = asyncio.run(_t1())
    assert target == {"600000": 0.5} and state == "attack"

    # state 相同且 needs_book_trade False → 沿用当前
    dec_w2 = SimpleNamespace(weights={"600000": 0.5}, state="attack")
    async def _t2():
        return await ib._target_for(
            _Strategy(), dec_w2, "2026-01-05", pos, 1000.0, {"600000": 11.0},
            [], {}, "attack", True, 0.03, 0.9)
    target2, _ = asyncio.run(_t2())
    assert target2 == ib._weights(pos, 1000.0, {"600000": 11.0})

    # weights 为 None 且 materialize=False → 当前
    dec_none = SimpleNamespace(weights=None, state="neutral")
    async def _t3(strategy, materialize=True):
        return await ib._target_for(
            strategy, dec_none, "2026-01-05", pos, 1000.0, {"600000": 11.0},
            [{"close": 3000}], {"600000": [0.1]}, None, materialize, 0.03, 0.9)
    t3, _ = asyncio.run(_t3(_Strategy(), False))
    assert t3 == ib._weights(pos, 1000.0, {"600000": 11.0})

    # materialize=True：异常 → 当前
    t4, _ = asyncio.run(_t3(_Strategy(fail=True)))
    assert t4 == ib._weights(pos, 1000.0, {"600000": 11.0})
    # status 非 success
    t5, _ = asyncio.run(_t3(_Strategy(summary={"status": "error"})))
    assert t5 == ib._weights(pos, 1000.0, {"600000": 11.0})
    # final_holdings None → weight_map(park_treasury(None))
    t6, _ = asyncio.run(_t3(_Strategy(summary={"status": "success", "results": {}})))
    assert t6 is None
    # final_holdings 非空
    frame = SimpleNamespace(empty=False)
    t7, _ = asyncio.run(_t3(_Strategy(summary={"status": "success", "results": {"final_holdings": frame}})))
    assert t7 == frame

    # _stats
    assert ib._stats([], []) == {}
    stats = ib._stats([100.0, 120.0, 90.0, 130.0], ["2025-12-01", "2025-12-02", "2026-01-02", "2026-01-05"])
    assert stats["return"] == pytest.approx(0.3)
    assert stats["mdd"] == pytest.approx(90 / 120 - 1)
    assert len(stats["yearly"]) == 2
    assert stats["yearly"][0]["year"] == "2025"
    assert stats["yearly"][1]["return"] > 0
    stats2 = ib._stats([0.0, 1.0], ["2025-01-02", "2025-01-03"])
    assert stats2["return"] == 0.0


def test_backtest_load_context(monkeypatch):
    monkeypatch.setattr(ib, "load_strategy_params", lambda: {
        "backtest": {"fee_rate": 0.001, "stamp_tax": 0.002, "initial_capital": 500000},
        "book_regime": {"rebalance_band": 0.02, "min_utilization": 0.8},
    })

    frames = {
        "511260": pd.DataFrame([
            {"trade_date": "2026-01-05 09:35:00", "close": 1.0},
            {"trade_date": "2026-01-06 09:35:00", "close": 1.1},
        ]),
    }

    class _Client:
        def __init__(self):
            self.connected = False

        def connect(self):
            self.connected = True

        def get_bars(self, codes, start, end, frequency=None, fq=None):
            code = codes[0]
            if code == "511260":
                return {"511260": frames["511260"]}
            return {code: pd.DataFrame()}

    monkeypatch.setattr(ib, "StockDbClient", _Client)
    monkeypatch.setattr(ib, "StrategyPipeline", lambda: SimpleNamespace(name="pipeline"))

    class _QS:
        def __init__(self, batch):
            self.batch = batch

        async def get_ohlcv_batch(self, codes, start, end, period="daily"):
            return self.batch

    daily_index = pd.DataFrame([
        {"trade_date": "2026-01-02", "close": 3000.0},
        {"trade_date": "2026-01-05", "close": 3010.0},
    ])
    monkeypatch.setattr(ib, "get_data_query_service", lambda: _QS({ib.INDEX_CODE: daily_index}))

    ctx = asyncio.run(ib.load_context("2026-01-01", "2026-01-31"))
    assert ctx.fee == 0.001 and ctx.stamp == 0.002 and ctx.initial == 500000
    assert ctx.band == 0.02 and ctx.min_util == 0.8
    assert ctx.session_days == ["2026-01-05", "2026-01-06"]
    assert ctx.calendar == ["2026-01-02", "2026-01-05"]
    assert ctx.close_of[ib.INDEX_CODE] == {"2026-01-02": 3000.0, "2026-01-05": 3010.0}

    # 无 511260 5 分钟线
    class _EmptyClient(_Client):
        def get_bars(self, codes, start, end, frequency=None, fq=None):
            return {codes[0]: pd.DataFrame()}

    monkeypatch.setattr(ib, "StockDbClient", _EmptyClient)
    with pytest.raises(RuntimeError, match="没有 511260"):
        asyncio.run(ib.load_context("2026-01-01", "2026-01-31"))

    # 日线日历为空
    monkeypatch.setattr(ib, "StockDbClient", _Client)
    monkeypatch.setattr(ib, "get_data_query_service", lambda: _QS({}))
    with pytest.raises(RuntimeError, match="日线日历为空"):
        asyncio.run(ib.load_context("2026-01-01", "2026-01-31"))


def test_backtest_replay_and_run(monkeypatch, tmp_path):
    monkeypatch.setattr(ib, "_append_book_bars", lambda rows, asset, day_ohlcv: rows.append(
        {"close": list(day_ohlcv.values())[0]["close"].iloc[0]}))

    class _Minutes:
        def __init__(self):
            self.ensured = []

        def ensure(self, codes):
            self.ensured.append(list(codes))

        def day(self, codes, day):
            return {}

    class _Strategy:
        def __init__(self, fail=False):
            self.fail = fail
            self.book = SimpleNamespace(reset=lambda: None)

        async def note_market_day(self, day, **kw):
            if self.fail:
                raise RuntimeError("note fail")
            return SimpleNamespace(weights={"600000": 0.5}, state="attack")

    ctx = ib.IntradayContext(
        fee=0.001, stamp=0.001, initial=100000.0, band=0.03, min_util=0.9,
        minutes=_Minutes(), session_days=["2026-01-05"],
        close_of={"600000": {"2026-01-02": 10.0, "2026-01-05": 11.0}},
        calendar=["2026-01-02", "2026-01-05"],
        strategy=_Strategy(),
    )
    monkeypatch.setattr(ib, "IntradayBook", lambda rows=None: _Book())
    sim_calls = []

    def _fake_sim(book, positions, cash, pending, bars, prev, day, **kw):
        sim_calls.append((pending, day, prev, kw))
        return SimpleNamespace(positions={"600000": SharePos(100, 10.0, 0)}, cash=500.0,
                               equity=1600.0, trades=[{"side": "sell", "reason": "止盈"},
                                                       {"side": "buy", "reason": "调仓"}])

    monkeypatch.setattr(ib, "simulate_day", _fake_sim)
    monkeypatch.setattr(ib, "weight_map", lambda x: dict(x) if isinstance(x, dict) else x)
    monkeypatch.setattr(ib, "park_treasury", lambda x: x)
    monkeypatch.setattr(ib, "holdings_frame", lambda x: x)
    monkeypatch.setattr(ib, "needs_book_trade", lambda *a, **k: False)

    out = asyncio.run(ib.replay(ctx, risk=True, verbose=True))
    assert out["dates"] == ["2026-01-05"]
    assert out["curve"] == [1600.0]
    assert out["reasons"] == {"止盈": 1}
    assert sim_calls[0][1] == "2026-01-05"

    # 策略失败 → 记录 error 后 continue
    ctx2 = ib.IntradayContext(
        fee=0.001, stamp=0.001, initial=100000.0, band=0.03, min_util=0.9,
        minutes=_Minutes(), session_days=["2026-01-05"],
        close_of={"600000": {"2026-01-02": 10.0}}, calendar=["2026-01-02", "2026-01-05"],
        strategy=_Strategy(fail=True),
    )
    out2 = asyncio.run(ib.replay(ctx2, verbose=False))
    assert out2["curve"] == []

    # run：写 equity/trades/summary
    async def _load(start, end):
        return ctx

    async def _replay(c, **kw):
        return {
            "stats": {"return": 0.1, "mdd": -0.05, "sharpe": 1.2, "end": 110000.0,
                      "yearly": [{"year": "2026", "return": 0.1, "mdd": -0.05, "end": 110000.0}]},
            "reasons": {"止盈": 2, "调仓": 1},
            "curve": [100000.0, 110000.0], "dates": ["2026-01-05", "2026-01-06"],
            "trades": [{"side": "sell", "reason": "止盈"}],
        }

    monkeypatch.setattr(ib, "load_context", _load)
    monkeypatch.setattr(ib, "replay", _replay)
    p = asyncio.run(ib.run("2026-01-01", "2026-01-31", risk=False, output=tmp_path))
    assert p.name == "summary.md" and p.exists()
    text = p.read_text(encoding="utf-8")
    assert "日内卖出关" in text and "止盈 2" in text and "2026" in text
    assert (tmp_path / "equity.csv").exists() and (tmp_path / "trades.csv").exists()


def test_backtest_main(monkeypatch, tmp_path):
    called = {}

    async def _init():
        called["init"] = True

    async def _close():
        called["close"] = True

    async def _run(start, end, **kw):
        called["run"] = (start, end, kw)
        return tmp_path / "summary.md"

    monkeypatch.setattr(ib, "init_zstock_database", _init)
    monkeypatch.setattr(ib, "close_zstock_database", _close)
    monkeypatch.setattr(ib, "run", _run)
    # CLI main() 会 logging.basicConfig 改动进程级 root logger，污染后续用例的 caplog
    monkeypatch.setattr(ib.logging, "basicConfig", lambda *a, **k: None)
    monkeypatch.setattr(sys, "argv", ["prog", "--start", "20260102", "--end", "2026-01-05",
                                      "--no-risk", "--output", str(tmp_path)])
    ib.main()
    assert called["init"] and called["close"]
    assert called["run"][0] == "2026-01-02" and called["run"][1] == "2026-01-05"
    assert called["run"][2]["risk"] is False and called["run"][2]["output"] == tmp_path


# ---------------- intraday_grid ----------------
def test_grid_table_record_summary(monkeypatch, tmp_path):
    table = grid.make_table(0.05, 0.03)
    assert table.default.profit_activate_pct == 0.05 and table.default.profit_dd == 0.03
    assert table.codes["511090"].settle == "T0" and table.codes["511090"].profit_activate_pct == 0.015
    assert table.codes[grid.GOLD].profit_dd == 0.03
    assert len(list(grid._cases())) == len(grid._ACTIVATE) * len(grid._PROFIT_DD)
    assert grid._row("x", "T1", 1, 2).name == "x"

    played = {
        "stats": {"return": 0.1, "mdd": -0.02, "sharpe": 1.1,
                  "yearly": [{"year": "2025", "return": 0.05, "mdd": -0.01},
                             {"year": "2026", "return": 0.04, "mdd": -0.02}]},
        "reasons": {"止盈": 2, "调仓": 3},
    }
    rec = grid._record("g001", 0.05, 0.03, played)
    assert rec["risk_sells"] == 2 and rec["rebalance_sells"] == 3
    assert rec["ret_2025"] == 0.05 and rec["mdd_2026"] == -0.02
    base = grid._record("no_risk", None, None, {"stats": {}, "reasons": {}})
    assert base["activate_pct"] == "" and base["risk_sells"] == 0

    monkeypatch.setattr(grid, "OUT", tmp_path)
    rows = [
        base | {"total_return": 0.1, "max_dd": -0.05, "sharpe": 0.5, "ret_2025": 0.05, "ret_2026": 0.05},
        rec | {"sharpe": 1.1, "total_return": 0.12, "max_dd": -0.04},
        rec | {"tag": "g002", "sharpe": 0.9, "total_return": 0.08, "max_dd": -0.03},
        rec | {"tag": "g003", "sharpe": None},
    ]
    grid._write_summary(rows)
    text = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "关掉日内卖出" in text and "同时好于" in text and "g001" in text
    grid._write_summary([rec | {"sharpe": 1.0}])
    assert "关掉日内卖出" not in (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_grid_go(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(grid, "OUT", tmp_path)
    # grid._go() 会把 "zstock" logger 长期调到 ERROR，测试内拦掉避免污染
    # 后续用例的日志捕获（caplog）。
    import logging

    monkeypatch.setattr(logging.getLogger("zstock"), "setLevel", lambda *a, **k: None)

    async def _init():
        return None

    async def _close():
        return None

    class _Sig:
        def __init__(self, v=1):
            self.v = v
            self.attrs = {"k": 1}
            self.copied = []

        def copy(self):
            c = _Sig(self.v)
            self.copied.append(True)
            return c

    class _Strategy:
        def __init__(self):
            self.score_signals = self._score

        async def _score(self, day):
            return _Sig()

    async def _load(start, end):
        return SimpleNamespace(strategy=_Strategy())

    calls = {"n": 0}

    async def _replay(ctx, risk=True, table=None, verbose=True):
        calls["n"] += 1
        # 覆盖内部 _cached 的首次计算与缓存命中
        a = await ctx.strategy.score_signals("2026-01-05")
        b = await ctx.strategy.score_signals("2026-01-05")
        assert a.attrs == {"k": 1} and b.attrs == {"k": 1}
        if risk and calls["n"] == 2:
            raise RuntimeError("case fail")
        return {
            "stats": {"return": 0.1, "mdd": -0.02, "sharpe": 1.0,
                      "yearly": [{"year": "2025", "return": 0.05, "mdd": -0.01},
                                 {"year": "2026", "return": 0.04, "mdd": -0.02}]},
            "reasons": {"止盈": 1, "调仓": 2},
        }

    monkeypatch.setattr(grid, "init_zstock_database", _init)
    monkeypatch.setattr(grid, "close_zstock_database", _close)
    monkeypatch.setattr(grid, "load_context", _load)
    monkeypatch.setattr(grid, "replay", _replay)
    asyncio.run(grid._go())
    out = capsys.readouterr().out
    assert "GRID 0/" in out and "FAIL case fail" in out and "GRID_DONE" in out
    assert (tmp_path / "results.csv").exists() and (tmp_path / "summary.md").exists()
    csv_text = (tmp_path / "results.csv").read_text(encoding="utf-8")
    assert "no_risk" in csv_text and "g002" in csv_text

    # score_signals 缓存：第二次调用不返回新对象（原函数只调一次）
    # （通过 patch 前的 _go 已覆盖首次/命中两条分支）
