"""market_book：纯函数边角分支与输入组装。"""

from __future__ import annotations

import math

import pandas as pd
import pytest

from zstock.strategy_management import market_book as mb
from zstock.strategy_management.market_book import (
    BOND,
    BOND30,
    GOLD,
    INDUSTRY_ETFS,
    MarketBook,
    build_asset_closes,
    build_index_bars,
    compose_book_inputs,
    holdings_frame,
    needs_book_trade,
    park_treasury,
    positions_to_weights_frame,
    weight_map,
)
from zstock.strategy_management.strategy_etf import industry_targets
from zstock.factor_management.factors_low import LowFactors


def test_window_sma_trailing_slope_vol():
    assert mb.trailing_chunk([1, 2, 3], 1, 3) is None
    assert mb.trailing_chunk([1, 2, 0], 2, 3) is None
    assert mb.trailing_chunk([1.0, 2.0, 3.0], 2, 3) == [1.0, 2.0, 3.0]
    assert mb._trailing_return([1.0, 1.1, 1.2], 2, 2) == pytest.approx(0.2)
    assert mb._trailing_return([1.0, 1.1], 0, 2) is None
    slope, r2 = mb._slope_r2([100.0, 101.0, 102.5, 104.0, 106.0])
    assert slope > 0 and r2 >= 0
    assert mb._momentum_score([100.0, 99.0, 98.0]) == 0.0
    assert mb._momentum_score([100.0, 101.0, 103.0, 106.0, 110.0]) >= 0.0
    assert mb.annual_vol([0.01]) == 0.0
    assert mb.annual_vol([0.01, -0.01, 0.02]) > 0
    assert mb.portfolio_vol([], []) == 0.0
    assert mb.portfolio_vol([[0.01], [0.02]], [0.5, 0.5]) == 0.0
    vol = mb.portfolio_vol([[0.01, 0.02, -0.01], [0.0, 0.01, 0.01]], [0.6, 0.4])
    assert vol >= 0


def test_cap_pick_ready_bond_gold():
    capped = mb.cap_weights({"a": 0.6, "b": 0.3, "c": 0.1}, 0.4)
    assert capped["a"] == pytest.approx(0.4)
    assert abs(sum(capped.values()) - 1.0) < 1e-8
    ranked = [(0.9, "x"), (0.8, "y"), (0.7, "z"), (0.6, "w")]
    picked = mb.pick_codes(ranked, held=["z", "w"])
    assert len(picked) <= mb.TOP_N
    assert "z" in picked or "x" in picked
    closes = {BOND: [1.0] * 80, "FALL": [1.0] * 80}
    assert mb.is_ready(closes, BOND, 70)
    assert not mb.is_ready(closes, "MISSING", 10)
    # 经典金叉/死叉双均线状态：MA20>MA60 → 允许黄金
    up = [100.0 + i * 0.5 for i in range(80)]
    assert LowFactors.dual_ma_trend(up, 79, 20, 60) is True
    assert LowFactors.dual_ma_trend([1.0] * 5, 2, 20, 60) is None
    # 下跌后刚反弹几天，MA20 仍低于 MA60（还没发生金叉）→ 禁止黄金
    down = [200.0 - i * 0.8 for i in range(70)]
    bounce = down + [down[-1] * 1.02, down[-1] * 1.03, down[-1] * 1.04]
    assert LowFactors.dual_ma_trend(bounce, len(bounce) - 1, 20, 60) is False


def test_industry_keeps_a_winner_whose_regression_slope_turned_down():
    """20 日收益仍高、路径在最后两天回调时，不能因为回归斜率转负就被淘汰。"""
    n = 80
    flat = [100.0] * n
    closes = {code: list(flat) for code in INDUSTRY_ETFS}
    for code in (BOND, BOND30, GOLD, mb.POLICY, mb.INDEX_CODE):
        closes[code] = list(flat)
    jagged = [100.0] * n
    for i, px in enumerate(
        [100, 112, 118, 124, 130, 128, 126, 124, 122, 120, 118, 122, 126, 124, 120, 116, 112, 108, 106, 110],
        start=n - 20,
    ):
        jagged[i] = float(px)
    smooth = [100.0] * n
    for i in range(n - 21, n):
        smooth[i] = 100.0 + (i - (n - 21)) * 0.15
    closes["512480"] = jagged
    closes["512800"] = smooth
    weights = industry_targets(closes, held=[])
    assert "512480" in weights
    assert weights["512480"] > 0


def test_industry_and_defense_edge(tmp_path):
    n = 80
    closes = {code: [100.0 + (i % 7) * 0.1 for i in range(n)] for code in INDUSTRY_ETFS}
    for code in (BOND, BOND30, GOLD, mb.POLICY):
        closes[code] = [100.0] * n
    # 一只带波动的上行 ETF（纯指数增长日波动≈0 会被 vol 过滤踢掉）
    closes[INDUSTRY_ETFS[0]] = [
        100.0 * (1.002 ** i) * (1.0 + 0.008 * ((i % 5) - 2)) for i in range(n)
    ]
    # 指数数据缺失时门槛整体不通过、全部转国债（strategy_etf/rotation.py 的
    # 修复：无法验证"不输大盘"不能静默放行）。这里给一份持平的指数，让测试
    # 验证的是"ETF 真的跑赢大盘才入选"，不是依赖指数数据缺失的旧漏洞。
    closes[mb.INDEX_CODE] = [100.0] * n
    w = industry_targets(closes, held=[INDUSTRY_ETFS[0]])
    assert INDUSTRY_ETFS[0] in w
    assert w[INDUSTRY_ETFS[0]] > 0
    # 2026-12-23 分层收敛：industry_targets 返回内部相对权重，归一到 1；
    # 预算/上限/缩仓由外层统一决定。
    assert abs(sum(w.values()) - 1.0) < 1e-6

    # 指数历史远长于 ETF 时，不得把全部行业 ETF 踢掉退化成空仓
    closes_long_idx = dict(closes)
    closes_long_idx[mb.INDEX_CODE] = [100.0] * (n + 200)
    w2 = industry_targets(closes_long_idx, held=[INDUSTRY_ETFS[0]])
    assert INDUSTRY_ETFS[0] in w2
    assert w2[INDUSTRY_ETFS[0]] > 0


def test_industry_exit_needs_two_consecutive_failing_days():
    """已持有的 ETF 动量/相对强度不达标：1 天在确认期内（继续持有），
    连续 2 天（industry_exit_confirm_days=2）才真退出。

    生产配置自 2026-12-21 起为 1 天（连续失败满 1 日即退出），本用例显式
    传 2 天来验证"连续 N 天确认"机制本身，不依赖生产默认值。"""
    flat = [100.0] * 100
    other_codes = {
        c: list(flat)
        for c in INDUSTRY_ETFS
        if c != "512480"
    }
    params = {"book_regime": {"industry_exit_confirm_days": 2}}

    series = [100.0]
    for _ in range(84):
        series.append(series[-1] * 1.01)  # 持续上涨，动量/相对强度稳稳达标

    # 场景一：最近只有 1 天动量转负（急跌一下）→ 还在确认期内，继续持有
    one_day_fail = series + [series[-1] * 0.80]
    closes_1 = {"512480": one_day_fail, mb.INDEX_CODE: list(flat), **other_codes}
    w1 = industry_targets(closes_1, held=["512480"], params=params)
    assert "512480" in w1

    # 场景二：连续 2 天动量转负（急跌后又跌）→ 确认退出
    two_day_fail = one_day_fail + [one_day_fail[-1] * 0.995]
    closes_2 = {"512480": two_day_fail, mb.INDEX_CODE: list(flat), **other_codes}
    w2 = industry_targets(closes_2, held=["512480"], params=params)
    assert "512480" not in w2

    # 新候选（没有持有）没有这个确认期：当天不达标直接淘汰，哪怕只失败 1 天
    w3 = industry_targets(closes_1, held=[], params=params)
    assert "512480" not in w3


def test_holdings_and_trade_band():
    hf = holdings_frame({})
    assert BOND in set(hf["code"])
    hf2 = holdings_frame({"600000": 0.4, "600001": 0.6})
    assert len(hf2) == 2
    assert park_treasury(None)["code"].iloc[0] == BOND
    over = park_treasury(pd.DataFrame({"code": ["A"], "weight": [1.5]}))
    assert float(over["weight"].sum()) == pytest.approx(1.0)
    assert weight_map(None) == {}
    assert weight_map(hf2)["600000"] == pytest.approx(0.4)
    # 利用率 < MIN_UTILIZATION(0.90) 也会触发调仓
    assert needs_book_trade({"A": 0.95}, {"A": 0.95}, band=0.1) is False
    assert needs_book_trade({"A": 0.5}, {"A": 0.5}, band=0.1) is True
    assert needs_book_trade({"A": 0.1}, {"B": 0.9}, band=0.05) is True


def test_build_bars_closes_compose_positions():
    idx = pd.DataFrame(
        {
            "trade_date": ["2024-01-02", "2024-01-03", "2024-01-04"],
            "open": [1, 2, 3],
            "high": [1, 2, 3],
            "low": [1, 2, 3],
            "close": [10.0, 11.0, 12.0],
            "volume": [1, 1, 1],
        }
    )
    bars = build_index_bars(idx)
    assert len(bars) == 3
    # build_asset_closes 只收集 BOOK_OHLCV_CODES
    ohlcv = {
        "399300": idx,
        BOND: pd.DataFrame(
            {"trade_date": ["2024-01-02", "2024-01-03"], "close": [100.0, 100.1]}
        ),
        "512480": pd.DataFrame(
            {"trade_date": ["2024-01-02", "2024-01-03"], "close": [1.0, 1.1]}
        ),
    }
    closes = build_asset_closes(ohlcv, "2024-01-03")
    assert BOND in closes or "512480" in closes or "399300" in closes
    inputs = compose_book_inputs("2024-01-03", ohlcv)
    assert inputs.trade_date
    wf = positions_to_weights_frame(
        [{"code": "600000", "market_value": 200_000}, {"code": "600001", "market_value": 300_000}],
        1_000_000,
    )
    assert abs(float(wf["weight"].sum()) - 0.5) < 1e-9


def test_market_book_prepare_and_step_branches():
    book = MarketBook()
    book.prepare_for_date("2024-01-02")
    d1 = book.step("2024-01-02", "green", index_closes=[100.0] * 40, nav=1e6)
    assert d1.state in ("neutral", "attack", "defense")
    d2 = book.step("2024-01-03", "green", index_closes=[100.0 + i * 0.1 for i in range(40)], nav=1e6)
    assert d2.state in ("neutral", "attack", "defense")
    d3 = book.step(
        "2024-01-04",
        "yellow",
        index_closes=[100.0] * 40,
        nav=1e6,
        closes={c: [100.0] * 40 for c in list(INDUSTRY_ETFS)[:3] + [BOND, GOLD, BOND30]},
    )
    assert d3.state == "neutral"

