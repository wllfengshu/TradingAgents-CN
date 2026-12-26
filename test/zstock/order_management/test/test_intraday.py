"""日内风控：浮盈保护卖出、T+1 可卖数量、14:00 重挂、14:50 买回。"""

from datetime import datetime

from web.backend.job_scripts.intraday_book import (
    IntradayBook,
    classify_profit_sell_scenario,
    risk_row_for,
)


def _book() -> IntradayBook:
    book = IntradayBook()
    book.note_targets(["000001", "512880"])
    book.sync("000001", volume=1000, can_use=1000, cost=10.0)
    book.sync("512880", volume=1000, can_use=1000, cost=1.0)
    book.sync("511260", volume=1000, can_use=1000, cost=100.0)
    book.on_open({"000001": 10.0, "512880": 1.0, "511260": 100.0}, "2026-11-20")
    return book


def test_classify_profit_sell_scenario_bands():
    assert classify_profit_sell_scenario(0.05, profit_activate_pct=0.05) == "A_刚启动即回撤"
    assert classify_profit_sell_scenario(0.07, profit_activate_pct=0.05) == "B_小幅冲高后回撤"
    assert classify_profit_sell_scenario(0.12, profit_activate_pct=0.05) == "C_明显冲高后回撤"


def test_profit_protection_sells_all_after_giveback():
    """2026-12-08 起日内只保留浮盈保护：先涨够激活线（不卖），再从峰值回撤够
    给回线才卖。2026-12-26 起默认阈值激活 5%/给回 5%。000001 成本 10.0，
    先涨到 10.6 武装，再回撤到 10.05（给回 5.19%）触发。"""
    book = _book()
    first = book.on_prices(datetime(2026, 11, 20, 10, 0), {"000001": 10.6})
    assert first == []
    assert book.lots["000001"].profit_on
    second = book.on_prices(datetime(2026, 11, 20, 10, 5), {"000001": 10.05})
    assert len(second) == 1
    assert second[0]["action"] == "sell"
    assert second[0]["code"] == "000001"
    assert second[0]["reason"] == "盈利回撤"
    assert second[0]["profit_log"]["event"] == "sell"
    assert second[0]["profit_log"]["scenario"] == "B_小幅冲高后回撤"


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
    actions = book.on_prices(datetime(2026, 11, 20, 10, 5), {"000001": 10.05})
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


def test_bond_is_excluded_from_profit_protection():
    """2026-12-26 起国债四只 enabled=false，不参与浮盈保护：511260 涨 2% 不武装，
    之后回撤 3% 也不卖；同价股票同样在 5% 阈值下不武装。"""
    book = _book()
    assert risk_row_for("511260", book.rows).enabled is False
    assert risk_row_for("000001", book.rows).enabled is True
    book.on_prices(datetime(2026, 11, 20, 10, 0), {"511260": 102.0, "000001": 10.2})
    assert not book.lots["511260"].profit_on
    assert not book.lots["000001"].profit_on
    actions = book.on_prices(datetime(2026, 11, 20, 10, 5), {"511260": 99.9, "000001": 10.1})
    assert [a["code"] for a in actions] == []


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
        {"000001": 10.4, "511260": 100.8},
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
    """2026-12-14：on_resubmit 不再拆成独立的 cancel + resubmit 两个动作——
    真实QMT撤单是异步且可能失败的，之前撤单结果被丢弃、resubmit无条件照样
    发出去，撤单失败时新旧两单会同时在场内有效，造成超买超卖。现在合并成
    一个原子动作 cancel_then_resubmit，调用方必须先等撤单结果才能决定要不
    要提交新单（见 pipeline.py::_dispatch_intraday）。"""
    book = _book()
    orders = [{"code": "000001", "order_id": 3, "side": "buy", "volume": 200}]
    first = book.tick(datetime(2026, 11, 20, 14, 0), {"000001": 10.2}, orders)
    second = book.tick(datetime(2026, 11, 20, 14, 5), {"000001": 10.4}, orders)
    resubmits = [a for a in first if a["action"] == "cancel_then_resubmit"]
    assert len(resubmits) == 1
    assert resubmits[0]["price"] == 10.2
    assert resubmits[0]["volume"] == 200
    assert all(a["action"] != "cancel_then_resubmit" for a in second)


def test_resubmit_uses_remaining_volume_not_original():
    """2026-12-14 修复claim 3：部分成交的委托（volume=1000,已成交600），重挂
    只应该挂剩余的400，不能按原始1000全量重挂——否则已经成交的600会被
    重复挂单，造成超买。filled_volume缺失时按0处理（向后兼容旧数据）。"""
    book = _book()
    orders = [
        {"code": "000001", "order_id": 3, "side": "buy", "volume": 1000, "filled_volume": 600},
    ]
    actions = book.tick(datetime(2026, 11, 20, 14, 0), {"000001": 10.2}, orders)
    resubmits = [a for a in actions if a["action"] == "cancel_then_resubmit"]
    assert len(resubmits) == 1
    assert resubmits[0]["volume"] == 400


def test_resubmit_skips_order_already_fully_filled():
    """已经全部成交（filled_volume>=volume）但券商回报还没被轮询推进成
    filled 状态的委托，不应该再被当成"未成交"重挂——剩余量<=0直接跳过。"""
    book = _book()
    orders = [
        {"code": "000001", "order_id": 3, "side": "buy", "volume": 500, "filled_volume": 500},
    ]
    actions = book.tick(datetime(2026, 11, 20, 14, 0), {"000001": 10.2}, orders)
    assert [a for a in actions if a["action"] == "cancel_then_resubmit"] == []


def test_same_five_minute_slot_does_not_sell_twice():
    book = _book()
    book.lots["000001"].profit_on = True
    book.lots["000001"].profit_peak = 11.0
    now = datetime(2026, 11, 20, 10, 1)
    assert book.on_prices(now, {"000001": 10.4})
    assert book.on_prices(datetime(2026, 11, 20, 10, 3), {"000001": 10.4}) == []
