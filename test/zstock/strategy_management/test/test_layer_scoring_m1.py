"""M1 灯：收盘相对 120 日均线（风格检测已移除）。"""

from zstock.strategy_management.sentiment import score_market_from_closes


def test_insufficient_closes_neutral():
    out = score_market_from_closes([])
    assert out["market_risk_level"] == "yellow"
