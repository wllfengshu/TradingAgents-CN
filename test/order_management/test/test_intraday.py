"""日内风控：浮盈保护卖出、T+1 可卖数量、14:00 重挂、14:50 买回。"""

from datetime import datetime

from zstock.order_management.intraday import IntradayBook, risk_row_for


def _book() -> IntradayBook:
    book = IntradayBook()
    book.note_targets(["000001", "512880"])
    book.sync("000001", volume=1000, can_use=1000, cost=10.0)
    book.sync("512880", volume=1000, can_use=1000, cost=1.0)
    book.sync("511260", volume=1000, can_use=1000, cost=100.0)
    book.on_open({"000001": 10.0, "512880": 1.0, "511260": 100.0}, "2026-11-20")
    return book


def test_profit_protection_sells_all_after_giveback():
    """2026-12-08 起日内只保留浮盈保护：先涨够激活线（不卖），再从峰值回撤够
    给回线才卖。000001 成本 10.0，默认阈值激活 5%/给回 4%。"""
    book = _book()
    first = book.on_prices(datetime(2026, 11, 20, 10, 0), {"000001": 10.6})
    assert first == []
    assert book.lots["000001"].profit_on
    second = book.on_prices(datetime(2026, 11, 20, 10, 5), {"000001": 10.15})
    assert second == [
        {"action": "sell", "code": "000001", "volume": 1000, "price": 10.15, "reason": "盈利回撤"}
    ]


def test_profit_giveback_waits_until_next_bar():
    book = _book()
    first = book.on_prices(datetime(2026, 11, 20, 10, 0), {"000001": 160.0})
    assert first == []
    assert book.lots["000001"].profit_on
    second = book.on_prices(datetime(2026, 11, 20, 10, 5), {"000001": 152.0})
    assert second[0]["reason"] == "盈利回撤"


def test_t1_locked_shares_are_not_sold():
    book = _book()
    book.on_prices(datetime(2026, 11, 20, 10, 0), {"000001": 10.6})
    book.lots["000001"].can_use = 0
    actions = book.on_prices(datetime(2026, 11, 20, 10, 5), {"000001": 10.15})
    assert actions == []


def test_industry_and_bond_use_their_own_rows():
    book = _book()
    assert risk_row_for("512880", book.rows).code == "512880"
    assert risk_row_for("512880", book.rows).profit_activate_pct == 0.04
    assert risk_row_for("512880", book.rows).profit_dd == 0.04
    assert risk_row_for("518880", book.rows).code == "518880"
    assert risk_row_for("600000", book.rows).name == "股票"
    assert risk_row_for("600000", book.rows).code == ""
    # 512880 成本 1.0，激活线 4%：涨到 1.05 先武装，回撤到 1.007（给回 4.1%）才卖。
    book.on_prices(datetime(2026, 11, 20, 10, 0), {"512880": 1.05})
    actions = book.on_prices(datetime(2026, 11, 20, 10, 5), {"512880": 1.007})
    assert actions[0]["code"] == "512880"
    assert actions[0]["reason"] == "盈利回撤"


def test_bond_profit_protection_is_tighter_than_stock():
    """511260 激活线 1.5%，比股票默认激活线 5% 低得多：同样涨 2%，国债已经武装
    浮盈保护，股票还没到激活线。"""
    book = _book()
    book.on_prices(datetime(2026, 11, 20, 10, 0), {"511260": 102.0, "000001": 10.2})
    assert book.lots["511260"].profit_on
    assert not book.lots["000001"].profit_on
    actions = book.on_prices(datetime(2026, 11, 20, 10, 5), {"511260": 99.9, "000001": 10.1})
    codes_sold = {a["code"] for a in actions}
    assert "511260" in codes_sold
    assert "000001" not in codes_sold


def test_close_buys_back_only_names_the_strategy_wanted():
    """14:50 把当天盘中卖掉、但策略目标还要的仓位买回来。2026-12-09 实测过"不
    买回、交给次日调仓"这个变体：两年回测比当天买回差 6pp+，所以买回保留了下来。"""
    book = _book()
    book.lots["000001"].profit_on = True
    book.lots["000001"].profit_peak = 11.0
    book.lots["511260"].profit_on = True
    book.lots["511260"].profit_peak = 103.0
    book.on_prices(
        datetime(2026, 11, 20, 10, 0),
        {"000001": 10.5, "511260": 100.8},
    )
    actions = book.tick(
        datetime(2026, 11, 20, 14, 50),
        {"000001": 10.6, "511260": 100.9},
        open_orders=[{"code": "000001", "order_id": 7, "side": "sell", "volume": 100}],
    )
    buys = [a for a in actions if a["action"] == "buy"]
    assert [a["code"] for a in buys] == ["000001"]
    assert buys[0]["volume"] == 1000
    assert actions[0]["action"] == "cancel"


def test_resubmit_once_at_latest_price():
    book = _book()
    orders = [{"code": "000001", "order_id": 3, "side": "buy", "volume": 200}]
    first = book.tick(datetime(2026, 11, 20, 14, 0), {"000001": 10.2}, orders)
    second = book.tick(datetime(2026, 11, 20, 14, 5), {"000001": 10.4}, orders)
    assert [a["action"] for a in first if a["action"] != "sell"] == ["cancel", "resubmit"]
    assert first[-1]["price"] == 10.2
    assert all(a["action"] != "resubmit" for a in second)


def test_same_five_minute_slot_does_not_sell_twice():
    book = _book()
    book.lots["000001"].profit_on = True
    book.lots["000001"].profit_peak = 11.0
    now = datetime(2026, 11, 20, 10, 1)
    assert book.on_prices(now, {"000001": 10.5})
    assert book.on_prices(datetime(2026, 11, 20, 10, 3), {"000001": 10.5}) == []
