"""分腿记账脚本的纯函数部分：不碰数据库，只验证曲线/权重聚合的算法本身。"""

import pandas as pd
import pytest

from zstock.strategy_management.script.sleeve_ledger import (
    _avg_sleeve_weights,
    _sleeve_curve,
)


def _trades() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "trade_date": "2024-01-01",
                "stock_day_ret": 0.01, "stock_turnover": 0.1, "stock_cost_pct": 0.0005,
                "etf_day_ret": 0.0, "etf_turnover": 0.0, "etf_cost_pct": 0.0,
                "lowvol_day_ret": 0.002, "lowvol_turnover": 0.0, "lowvol_cost_pct": 0.0,
            },
            {
                "trade_date": "2024-01-02",
                "stock_day_ret": -0.02, "stock_turnover": 0.0, "stock_cost_pct": 0.0,
                "etf_day_ret": 0.01, "etf_turnover": 0.2, "etf_cost_pct": 0.0003,
                "lowvol_day_ret": 0.001, "lowvol_turnover": 0.0, "lowvol_cost_pct": 0.0,
            },
        ]
    )


def test_sleeve_curve_nets_out_its_own_cost():
    curve = _sleeve_curve(_trades(), "stock")
    # 净收益 = 毛贡献 - 这个 sleeve 自己的成本，不是毛贡献本身
    assert curve["daily_returns"].tolist() == pytest.approx([0.01 - 0.0005, -0.02])
    assert curve["gross_returns"].tolist() == pytest.approx([0.01, -0.02])
    # 净值从 1.0 起复利，不是从毛收益复利
    expected_equity = [1.0 * (1 + 0.01 - 0.0005), 1.0 * (1 + 0.01 - 0.0005) * (1 - 0.02)]
    assert curve["equity_curve"].tolist() == pytest.approx(expected_equity)
    assert list(curve["equity_curve"].index) == ["2024-01-01", "2024-01-02"]


def test_sleeve_curve_rebalance_count_only_counts_nonzero_turnover():
    curve = _sleeve_curve(_trades(), "etf")
    # 第一天 etf_turnover=0（没调），第二天 0.2（调了）
    assert curve["rebalance_count"] == 1
    assert curve["turnover"] == pytest.approx([0.0, 0.2])
    assert curve["costs"] == pytest.approx([0.0, 0.0003])


def test_sleeve_curve_drawdown_from_its_own_peak():
    curve = _sleeve_curve(_trades(), "stock")
    dd = curve["drawdown_curve"]
    # 第一天净值上涨到新高，回撤为 0；第二天跌破第一天的高点
    assert dd.iloc[0] == pytest.approx(0.0, abs=1e-12)
    assert dd.iloc[1] < 0.0


def test_avg_sleeve_weights_splits_by_sleeve_of():
    holdings_log = [
        {
            "holdings": [
                {"code": "600000", "weight": 0.1},
                {"code": "512010", "weight": 0.2},   # 行业ETF（医药）
                {"code": "511260", "weight": 0.7},   # 低波（国债）
            ]
        },
        {
            "holdings": [
                {"code": "600000", "weight": 0.2},
                {"code": "511260", "weight": 0.8},
            ]
        },
    ]
    avg = _avg_sleeve_weights(holdings_log)
    assert avg["stock"] == pytest.approx((0.1 + 0.2) / 2)
    assert avg["etf"] == pytest.approx((0.2 + 0.0) / 2)
    assert avg["lowvol"] == pytest.approx((0.7 + 0.8) / 2)


def test_avg_sleeve_weights_empty_log_returns_zero():
    avg = _avg_sleeve_weights([])
    assert avg == {"stock": 0.0, "etf": 0.0, "lowvol": 0.0}
