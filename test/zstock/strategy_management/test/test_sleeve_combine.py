"""灯色合成：股票、行业 ETF、低波和当前持仓。"""

import pytest

from zstock.strategy_management.sleeve_combine import (
    cap_stock_budget,
    combine_by_light,
    equity_budget,
    fit_industry_beside_stocks,
    inverse_vol_weights,
    lock_same_day_buys,
)


def test_green_buys_stocks_then_industry_then_low_vol():
    weights = combine_by_light(
        "green",
        stocks={"600000": 0.20},
        industry={"512880": 0.40, "512480": 0.20, "511260": 0.40},
        low_vol={"511090": 0.35, "511260": 0.35, "518880": 0.30},
    )
    assert abs(weights["600000"] - 0.20) < 1e-8
    assert abs(weights["512880"] - 0.40) < 1e-8
    assert abs(weights["512480"] - 0.20) < 1e-8
    assert abs(weights["511090"] - 0.07) < 1e-8
    assert abs(weights["518880"] - 0.06) < 1e-8
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_yellow_keeps_scaled_stocks_then_industry():
    weights = combine_by_light(
        "yellow",
        stocks={"600000": 0.30, "600002": 0.20},
        industry={"512010": 0.50, "511260": 0.50},
        low_vol={"511090": 0.35, "511260": 0.35, "518880": 0.30},
    )
    assert abs(weights["600000"] - 0.30) < 1e-8
    assert abs(weights["600002"] - 0.20) < 1e-8
    assert "600001" not in weights
    assert "512880" not in weights
    assert abs(weights["512010"] - 0.50) < 1e-8
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_red_drops_stocks_keeps_wanted_industry_and_buys_low_vol():
    weights = combine_by_light(
        "red",
        stocks={"600000": 0.20},
        industry={"512880": 0.40, "512010": 0.30, "511260": 0.30},
        low_vol={"511090": 0.35, "511260": 0.35, "511520": 0.30},
    )
    assert "600000" not in weights
    assert "512480" not in weights
    assert "512010" not in weights
    assert "512880" not in weights
    assert abs(weights["511090"] - 0.35) < 1e-8
    assert abs(weights["511260"] - 0.35) < 1e-8
    assert abs(weights["511520"] - 0.30) < 1e-8
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_equity_budget_gate_when_no_equity_scale():
    """未配置 equity_scale（light/style）时仍只看灯闸门：红灯 0，非红灯 1。"""
    assert equity_budget("green", "momentum", {"cap": 0.4}) == 1.0
    assert equity_budget("red", "momentum") == 0.0
    assert equity_budget("green") == 1.0


def test_equity_budget_light_times_style():
    table = {
        "light": {"green": 1.0, "yellow": 0.5, "red": 0.0},
        "style": {"momentum": 1.0, "neutral": 0.5, "reversal": 0.2},
    }
    assert equity_budget("green", "momentum", table) == 1.0
    assert equity_budget("yellow", "momentum", table) == 0.5
    assert equity_budget("green", "reversal", table) == 0.2
    assert equity_budget("yellow", "reversal", table) == 0.1
    capped = {**table, "cap": 0.4}
    assert equity_budget("green", "momentum", capped) == 0.4


def test_stock_budget_scales_down_and_does_not_scale_up():
    capped = cap_stock_budget(
        {"600000": 0.2, "600001": 0.2, "600002": 0.2, "600003": 0.2, "600004": 0.2},
        0.5,
    )
    assert abs(sum(capped.values()) - 0.5) < 1e-8
    assert abs(capped["600000"] - 0.1) < 1e-8
    small = cap_stock_budget({"600000": 0.2, "600001": 0.2}, 0.5)
    assert abs(sum(small.values()) - 0.4) < 1e-8


def test_reserved_industry_budget_stays_when_stocks_fill_thirty_percent():
    stocks = cap_stock_budget(
        {f"60000{i}": 0.2 for i in range(5)},
        0.3,
    )
    industry = fit_industry_beside_stocks(
        {"512880": 0.4, "512660": 0.3, "512010": 0.3},
        stocks,
        {},
        {},
        0.2,
        refill=False,
    )
    weights = combine_by_light(
        "green",
        stocks=stocks,
        industry=industry,
        low_vol={"511090": 0.35, "511260": 0.35, "518880": 0.30},
    )
    assert abs(sum(stocks.values()) - 0.3) < 1e-8
    assert abs(sum(industry.values()) - 0.2) < 1e-8
    assert abs(sum(weights[c] for c in stocks) - 0.3) < 1e-8
    assert abs(sum(weights[c] for c in industry) - 0.2) < 1e-8
    assert abs(weights["511090"] + weights["511260"] + weights["518880"] - 0.5) < 1e-8
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_full_stock_budget_leaves_no_industry():
    fitted = fit_industry_beside_stocks(
        {"512480": 0.4, "512400": 0.3, "511260": 0.3},
        {"600000": 0.5},
        {"600000": "SW2半导体"},
        {},
        0.0,
    )
    assert fitted == {}


def test_industry_skips_same_theme_and_keeps_weights_when_names_stay():
    industry = {"512880": 0.5, "512480": 0.5}
    sectors = {"603186": "SW2元件"}
    fresh = fit_industry_beside_stocks(industry, {"603186": 0.2}, sectors, {}, 0.3)
    assert "512480" not in fresh
    assert abs(fresh["512880"] - 0.3) < 1e-8
    held = fit_industry_beside_stocks(
        {"512880": 0.9},
        {"603186": 0.2},
        sectors,
        {"512880": 0.2},
        0.3,
    )
    assert abs(held["512880"] - 0.3) < 1e-8


def test_blocked_theme_is_not_refilled_into_other_etfs():
    fitted = fit_industry_beside_stocks(
        {"512880": 0.5, "512480": 0.5},
        {"603186": 0.5},
        {"603186": "SW2元件"},
        {},
        0.5,
        refill=False,
    )
    assert "512480" not in fitted
    assert abs(fitted["512880"] - 0.25) < 1e-8


def test_same_day_buy_stays_when_the_target_would_sell_it():
    weights = lock_same_day_buys(
        {"511090": 0.35, "511260": 0.35, "518880": 0.30},
        {"600000": 0.20},
    )
    assert abs(weights["600000"] - 0.20) < 1e-8
    assert abs(sum(weights.values()) - 1.0) < 1e-8
    assert abs(weights["511090"] - 0.28) < 1e-8


def test_inverse_vol_keeps_the_total_and_cuts_the_wilder_name():
    weights = inverse_vol_weights(
        {"600000": 0.25, "600001": 0.25},
        {"600000": 0.02, "600001": 0.04},
        0.5,
    )
    assert abs(sum(weights.values()) - 0.5) < 1e-8
    assert abs(weights["600000"] - (1.0 / 3.0)) < 1e-8
    assert abs(weights["600001"] - (1.0 / 6.0)) < 1e-8


def test_industry_per_code_cap_shrinks_instead_of_redistributing():
    """A2：单只上限下沉到分配函数后，行为与旧的后置封顶完全一致。

    只选中 1 只 ETF、room=0.8、cap=0.2 时，结果是 0.2（不是吃满 0.8，
    也不是把 0.6 摊给别的 ETF——没有别的 ETF 可摊，剩余留给低波）。
    """
    fitted = fit_industry_beside_stocks(
        {"512880": 1.0},
        stocks={},
        sector_by_code={},
        held_industry={},
        room=0.8,
        per_code_cap=0.2,
    )
    assert abs(fitted["512880"] - 0.2) < 1e-8
    assert abs(sum(fitted.values()) - 0.2) < 1e-8


def test_industry_per_code_cap_matches_legacy_post_cap():
    """多只 ETF：分配时封顶 == 先分配再逐只封顶（旧 pipeline 的做法）。"""
    from zstock.strategy_management.market_book import cap_weights

    industry = {"512880": 0.5, "512480": 0.3, "512400": 0.2}
    room, cap = 0.8, 0.25
    new = fit_industry_beside_stocks(
        industry,
        stocks={},
        sector_by_code={},
        held_industry={},
        room=room,
        per_code_cap=cap,
    )
    legacy_base = fit_industry_beside_stocks(
        industry,
        stocks={},
        sector_by_code={},
        held_industry={},
        room=room,
    )
    legacy = cap_weights(legacy_base, cap)
    assert set(new) == set(legacy)
    for code in new:
        assert abs(new[code] - legacy[code]) < 1e-8


def test_cross_sleeve_blocked_normalizes_and_drops_empty():
    from zstock.strategy_management import sleeve_combine as sc

    blocked = sc.cross_sleeve_blocked({"512880": 0.4, "": 0.1}, ["600000", ""])
    assert blocked == {"512880", "600000"}


def test_etf_sector_map_and_theme_key():
    from zstock.strategy_management import sleeve_combine as sc

    params = {"book_regime": {"industry_etf_sectors": {"512999": ["自定义行业"]}}}
    mapping = sc.etf_sector_map(params)
    assert mapping["512999"] == {"自定义行业"}
    assert sc.theme_key("SW2自定义行业", mapping) == "512999"
    assert sc.theme_key("SW2证券") == "512880"
    assert sc.theme_key("不存在的行业") == ""
    # names 为字符串时逐字符展开；为标量无法迭代时 TypeError 跳过
    assert sc.etf_sector_map({"book_regime": {"industry_etf_sectors": {"512998": "bad"}}})["512998"] == {"b", "a", "d"}
    assert "512997" not in sc.etf_sector_map({"book_regime": {"industry_etf_sectors": {"512997": 123}}})


def test_fit_industry_edge_branches():
    from zstock.strategy_management import sleeve_combine as sc

    sc._warned_unmapped.clear()
    assert sc.fit_industry_beside_stocks({"512880": 0.5}, {}, {}, {}, "bad") == {}
    partial_map = {k: v for k, v in sc._ETF_SW2.items() if k != "512880"}
    assert sc.fit_industry_beside_stocks({"512880": 0.5}, {}, {}, {}, 0.3, etf_sw2=partial_map) == {"512880": 0.3}
    assert "512880" in sc._warned_unmapped
    # 再次调用不再重复告警
    assert sc.fit_industry_beside_stocks({"512880": 0.5}, {}, {}, {}, 0.3, etf_sw2=partial_map) == {"512880": 0.3}
    # refill=False 时按未屏蔽比例缩放；比例极小时 allowed<=1e-12 直接放弃
    assert sc.fit_industry_beside_stocks(
        {"512480": 0.5, "512880": 0.5},
        {"600000": 0.5},
        {"600000": "SW2元件"},
        {},
        0.3,
        refill=False,
    ) == {"512880": 0.15}
    assert sc.fit_industry_beside_stocks(
        {"512480": 1e10, "512880": 1e-6},
        {"600000": 0.5},
        {"600000": "SW2元件"},
        {},
        0.3,
        refill=False,
    ) == {}
    # per_code_cap 非数值时忽略封顶
    out = sc.fit_industry_beside_stocks(
        {"512880": 1.0}, {}, {}, {}, 0.5, per_code_cap="bad"
    )
    assert out["512880"] == 0.5


def test_inverse_vol_weights_edge_branches():
    from zstock.strategy_management import sleeve_combine as sc

    assert sc.inverse_vol_weights({}, {}, 0.5) == {}
    # 负波动率导致 inv<=0 时跳出循环
    assert sc.inverse_vol_weights({"600000": 0.3}, {"600000": -0.1}, 0.0) == {}
    # cap 生效：3 只合计 0.9、单只上限 0.25，先各封顶 0.25 再分配剩余
    out = sc.inverse_vol_weights(
        {"600000": 0.3, "600001": 0.3, "600002": 0.3},
        {"600000": 0.01, "600001": 0.01, "600002": 0.01},
        0.25,
    )
    assert sum(out.values()) == pytest.approx(0.75)
    assert max(out.values()) == pytest.approx(0.25)
    assert len(out) == 3


def test_risk_gate_helpers_and_unknown_values():
    from zstock.strategy_management import sleeve_combine as sc

    assert sc.resolve_risk_gate("unknown", "old_style_arg", extra=1) == sc.RISK_GATE_STOCK_NO_NEW
    assert sc.risk_gate_display_grade("closed") == "red"
    assert sc.risk_gate_display_grade("stock_no_new") == "yellow"
    assert sc.risk_gate_display_grade("open") == "green"
    assert sc.combine_grade_for_gate("closed") == "red"
    assert sc.combine_grade_for_gate("open") == "green"
    assert sc.macro_risk_cap("closed", {"cap": 0.5}) == 0.0
    assert sc.macro_risk_cap("open", {"cap": 0.5}) == 1.0
    table = {"light": {"green": 1.0, "yellow": 0.5, "red": 0.0}, "style": {"momentum": 1.0, "neutral": 0.7}}
    assert sc.equity_budget("bad_light", "momentum", table) == pytest.approx(0.5)
    assert sc.equity_budget("green", "bad_style", table) == pytest.approx(0.7)


def test_cap_stock_budget_and_risk_scale_edge_branches():
    from zstock.strategy_management import sleeve_combine as sc

    assert sc.cap_stock_budget({"600000": 0.2}, "bad") == {"600000": 0.2}
    assert sc.cap_stock_budget({"600000": 0.2}, 0.0) == {}
    assert sc.risk_scale_for_drawdown("bad", 0.2) == 1.0
    assert sc.risk_scale_for_drawdown(-0.1, 0.0) == 1.0
    assert sc.risk_scale_for_drawdown(-0.02, 0.2) == 1.0
    assert sc.risk_scale_for_drawdown(-0.2, 0.2) == 0.0
    assert sc.risk_scale_for_drawdown(-0.15, 0.2) == pytest.approx(0.5)
    assert sc.risk_scale_for_drawdown(-0.1, 0.1, 0.05) == 0.0
    assert sc.risk_scale_for_drawdown(-0.11, 0.1, 0.1) == 0.0


def test_apply_drawdown_brake_and_lock_same_day_buys_edges():
    from zstock.strategy_management import sleeve_combine as sc

    weights = {"600000": 0.4, "512880": 0.2, "511260": 0.4}
    low_vol = {"511260": 1.0}
    assert sc.apply_drawdown_brake(weights, low_vol, "bad") == weights
    assert sc.apply_drawdown_brake(weights, low_vol, 1.5) == weights
    out = sc.apply_drawdown_brake(weights, low_vol, 0.5, stocks_only=True)
    assert out["600000"] == pytest.approx(0.2)
    assert out["512880"] == pytest.approx(0.2)
    assert out["511260"] == pytest.approx(0.6)
    assert sum(out.values()) == pytest.approx(1.0)

    # total <= 1 时原样返回
    assert sc.lock_same_day_buys({"600000": 0.2}, {"600000": 0.3}) == {"600000": 0.3}
    # flex_sum <= 1e-8 时按总权重等比缩小
    locked_out = sc.lock_same_day_buys({"600000": 0.8}, {"600000": 0.8, "600001": 0.5})
    assert sum(locked_out.values()) == pytest.approx(1.0)
    assert locked_out["600000"] == pytest.approx(0.8 / 1.3)
    assert locked_out["600001"] == pytest.approx(0.5 / 1.3)


def test_clean_skips_non_numeric_weights():
    from zstock.strategy_management.sleeve_combine import _clean, _fit, _fill

    assert _clean({"600000": "bad", "": 0.5, "600001": 0.3}) == {"600001": 0.3}
    assert _fit({"600000": 0.3}, 0.0) == {}
    assert _fill({"600000": 0.3}, 0.0) == {}

