"""灯色合成：股票、行业 ETF、低波和当前持仓。"""

import pytest

from zstock.strategy_management.sleeve_combine import (
    cap_stock_budget,
    combine_by_light,
    fit_industry_beside_stocks,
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




def test_stock_budget_scales_down_and_does_not_scale_up():
    capped = cap_stock_budget(
        {"600000": 0.2, "600001": 0.2, "600002": 0.2, "600003": 0.2, "600004": 0.2},
        0.5,
    )
    assert abs(sum(capped.values()) - 0.5) < 1e-8
    assert abs(capped["600000"] - 0.1) < 1e-8
    small = cap_stock_budget({"600000": 0.2, "600001": 0.2}, 0.5)
    assert abs(sum(small.values()) - 0.4) < 1e-8


def test_industry_weight_is_cap_times_lowest_vol_over_own_vol():
    # 波动 20% / 40% / 80% → 倒数权重 4:2:1，最稳的拿满 20%
    out = fit_industry_beside_stocks(
        {"561360": 4 / 7, "515220": 2 / 7, "512480": 1 / 7}, {}, {}, 0.2
    )
    assert out == pytest.approx({"561360": 0.2, "515220": 0.1, "512480": 0.05})


def test_same_sector_stock_and_etf_share_one_cap():
    sectors = {"600000": "SW2证券", "600001": "SW2证券", "600002": "SW2白酒"}
    pick = {"512880": 0.5, "561360": 0.5}
    one = fit_industry_beside_stocks(pick, {"600000": 0.1, "600002": 0.1}, sectors, 0.2)
    assert one == pytest.approx({"512880": 0.1, "561360": 0.2})
    full = fit_industry_beside_stocks(pick, {"600000": 0.1, "600001": 0.1}, sectors, 0.2)
    assert full == pytest.approx({"561360": 0.2})
    # 波动已经把 ETF 压到剩余额度以下时，不再重复扣
    small = fit_industry_beside_stocks(
        {"512880": 0.2, "561360": 0.8}, {"600000": 0.1}, sectors, 0.2
    )
    assert small == pytest.approx({"512880": 0.05, "561360": 0.2})


def test_cross_sleeve_blocked_normalizes_and_drops_empty():
    from zstock.strategy_management import sleeve_combine as sc

    blocked = sc.cross_sleeve_blocked({"512880": 0.4, "": 0.1}, ["600000", ""])
    assert blocked == {"512880", "600000"}


def test_etf_sector_map():
    from zstock.strategy_management import sleeve_combine as sc

    params = {"book_regime": {"industry_etf_sectors": {"512999": ["自定义行业"]}}}
    mapping = sc.etf_sector_map(params)
    assert mapping["512999"] == {"自定义行业"}
    # names 为字符串时逐字符展开；为标量无法迭代时 TypeError 跳过
    assert sc.etf_sector_map({"book_regime": {"industry_etf_sectors": {"512998": "bad"}}})["512998"] == {"b", "a", "d"}
    assert "512997" not in sc.etf_sector_map({"book_regime": {"industry_etf_sectors": {"512997": 123}}})


def test_fit_industry_edge_branches():
    from zstock.strategy_management import sleeve_combine as sc

    sc._warned_unmapped.clear()
    assert sc.fit_industry_beside_stocks({}, {}, {}, 0.2) == {}
    assert sc.fit_industry_beside_stocks({"511260": 1.0}, {}, {}, 0.2) == {}  # 不是行业 ETF
    partial_map = {k: v for k, v in sc._ETF_SW2.items() if k != "512880"}
    for _ in range(2):  # 第二次不再重复告警
        assert sc.fit_industry_beside_stocks(
            {"512880": 0.5}, {}, {}, 0.2, etf_sw2=partial_map
        ) == {"512880": 0.2}
    assert "512880" in sc._warned_unmapped


def test_risk_gate_helpers_and_unknown_values():
    from zstock.strategy_management import sleeve_combine as sc

    assert sc.resolve_risk_gate("unknown") == sc.RISK_GATE_STOCK_NO_NEW
    assert sc.resolve_risk_gate("red") == sc.RISK_GATE_CLOSED
    assert sc.resolve_risk_gate("green") == sc.RISK_GATE_OPEN


def test_cap_stock_budget_edge_branches():
    from zstock.strategy_management import sleeve_combine as sc

    assert sc.cap_stock_budget({"600000": 0.2}, "bad") == {"600000": 0.2}
    assert sc.cap_stock_budget({"600000": 0.2}, 0.0) == {}



def test_clean_skips_non_numeric_weights():
    from zstock.strategy_management.sleeve_combine import _clean, _fit, _fill

    assert _clean({"600000": "bad", "": 0.5, "600001": 0.3}) == {"600001": 0.3}
    assert _fit({"600000": 0.3}, 0.0) == {}
    assert _fill({"600000": 0.3}, 0.0) == {}

