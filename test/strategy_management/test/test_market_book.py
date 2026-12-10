"""三状态账户：进攻 / 中性 / 防守，以及国债补仓。"""

import pandas as pd

from zstock.strategy_management.market_book import (
    BOND,
    BOND30,
    GOLD,
    INDUSTRY_ETFS,
    POLICY,
    MarketBook,
    book_should_rebalance,
    build_index_bars,
    compose_book_inputs,
    holdings_frame,
    needs_book_trade,
    park_treasury,
)
from zstock.strategy_management.strategy_etf import industry_targets


def _flat(n: int, price: float = 100.0) -> list[float]:
    return [price] * n


def _growth(n: int, rate: float, price: float = 100.0) -> list[float]:
    out = []
    px = price
    for i in range(n):
        wobble = 1.01 if i % 5 == 0 else 0.997
        px *= rate * wobble
        out.append(px)
    return out


def test_light_maps_straight_to_state():
    book = MarketBook()
    attack = book.step("d1", "green", style_regime="reversal")
    assert attack.state == "attack"
    assert attack.weights is None
    neutral = book.step("d2", "yellow")
    assert neutral.state == "neutral"
    assert neutral.weights is None
    red = book.step("d3", "red")
    assert red.state == "defense"
    assert red.weights is None


def test_industry_book_keeps_strong_etf_and_leaves_rest_for_caller():
    n = 80
    closes = {code: _growth(n, 0.999) for code in INDUSTRY_ETFS}
    closes["512480"] = _growth(n, 1.003)
    for code in (BOND, BOND30, GOLD, POLICY):
        closes[code] = _flat(n)
    # 指数（399300）数据缺失时，门槛整体不通过、不选任何行业ETF（见
    # strategy_etf/rotation.py 的修复：无法验证"不输大盘"就不能静默放行）。
    # 这里显式给一份明显弱于 512480 的指数走势，让测试验证的是
    # "ETF 真的跑赢大盘才入选"这个设计意图，而不是依赖指数数据缺失的旧漏洞。
    closes["399300"] = _flat(n)
    weights = industry_targets(closes, held=[])
    assert "512480" in weights
    assert weights["512480"] <= 0.40 + 1e-8
    # 2026-12-10 起 industry_targets 不再把没用满的权重塞给国债——没选满的部分
    # 原样留空，交给调用方（combine_by_light）填低波。
    assert BOND not in weights
    assert sum(weights.values()) < 1.0 - 1e-6


def test_park_treasury_fills_gap_and_band_ignores_bond():
    holdings = pd.DataFrame([{"code": "600000", "weight": 0.4, "score": 1.0}])
    parked = park_treasury(holdings)
    assert float(parked["weight"].sum()) == 1.0
    assert set(parked["code"]) == {"600000", BOND}
    assert not needs_book_trade(
        {"600000": 0.4, BOND: 0.6},
        {"600000": 0.4, BOND: 0.62},
    )
    assert needs_book_trade({"600000": 0.4, BOND: 0.6}, {"600000": 0.2, BOND: 0.8})
    assert needs_book_trade({"600000": 0.4}, {"600000": 0.4, BOND: 0.6})
    assert float(holdings_frame({BOND: 1.0})["weight"].sum()) == 1.0


def test_small_reweight_within_band_does_not_trade_but_set_change_does():
    assert not needs_book_trade(
        {"600000": 0.1, "600001": 0.1, BOND: 0.8},
        {"600000": 0.15, "600001": 0.05, BOND: 0.8},
        band=0.1,
    )
    assert needs_book_trade(
        {"600000": 0.1, "600001": 0.1, BOND: 0.8},
        {"600000": 0.1, "600002": 0.1, BOND: 0.8},
        band=0.1,
    )


def test_compose_book_excludes_trade_date_bar():
    rows = [
        {"trade_date": "2024-01-02", "close": 10.0, "high": 10.5, "low": 9.5, "volume": 1e6},
        {"trade_date": "2024-01-03", "close": 11.0, "high": 11.5, "low": 10.5, "volume": 1e6},
    ]
    ohlcv = {"399300": pd.DataFrame(rows)}
    out = compose_book_inputs("2024-01-03", ohlcv)
    assert len(out.index_bars) == 1
    assert out.index_closes == [10.0]


def test_build_index_bars_shape():
    df = pd.DataFrame([{"close": 100.0, "high": 101.0, "low": 99.0, "volume": 0.0}])
    bars = build_index_bars(df)
    assert len(bars) == 1
    assert bars[0]["close"] == 100.0


def test_book_rebalance_follows_light_and_ten_day_clock():
    assert book_should_rebalance(3, 10, True, False) is True
    assert book_should_rebalance(3, 10, False, True) is True
    assert book_should_rebalance(3, 10, False, False) is False
    assert book_should_rebalance(10, 10, False, False) is True
    assert book_should_rebalance(4, 0, False, False) is True


def test_gold_stop_sells_and_then_waits():
    from zstock.strategy_management.pipeline import StrategyPipeline

    pipe = StrategyPipeline(signals=object())
    held = pd.DataFrame([{"code": "518880", "weight": 0.3, "entry_price": 10.0}])
    assert pipe.note_gold_stop("2026-02-02", held, 9.3) is True
    assert pipe._gold_left == 6
    flat = pd.DataFrame([{"code": "511520", "weight": 0.3, "entry_price": 1.0}])
    for day in ("2026-02-03", "2026-02-04", "2026-02-05", "2026-02-06", "2026-02-09"):
        assert pipe.note_gold_stop(day, flat, 9.0) is False
        assert pipe._gold_left > 0
    assert pipe.note_gold_stop("2026-02-10", flat, 9.0) is False
    assert pipe._gold_left == 0
    assert pipe.note_gold_stop("2026-02-10", flat, 9.0) is False
