"""三状态账户：进攻 / 中性 / 防守，以及国债补仓。"""

import pandas as pd

from zstock.common.book_codes import BOND, BOND30, GOLD, INDUSTRY_ETFS, POLICY
from zstock.strategy_management.market_book import (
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
    # 2026-12-23 分层收敛：industry_targets 只返回选中标的 + 内部相对权重
    # （波动倒数归一到 1），单只上限与整体缩仓都由外层合成层施加。
    assert abs(sum(weights.values()) - 1.0) < 1e-6
    assert BOND not in weights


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




