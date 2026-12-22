"""灯色合成：股票、行业 ETF、低波和当前持仓。"""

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

