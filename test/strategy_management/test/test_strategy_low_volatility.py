"""低波策略：国债各 35%，其余 30% 先黄金，再银行，都不达标则平分给 30 年/10 年国债。"""

import pytest

from zstock.common.book_codes import BOND, BOND30, GOLD
from zstock.strategy_management.strategy_low.allocation import (
    BANK,
    WEIGHT_10Y,
    WEIGHT_30Y,
    WEIGHT_SLEEVE,
    low_volatility_targets,
)


def _up(n: int = 80) -> list[float]:
    return [float(i + 1) for i in range(n)]


def test_gold_takes_the_sleeve_when_both_trend():
    weights = low_volatility_targets({BANK: _up(), GOLD: _up()})
    assert weights[BOND30] == WEIGHT_30Y
    assert weights[BOND] == WEIGHT_10Y
    assert weights[GOLD] == WEIGHT_SLEEVE
    assert BANK not in weights
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_bank_takes_the_sleeve_when_gold_fails():
    weights = low_volatility_targets({BANK: _up(), GOLD: [1.0] * 10})
    assert weights[BANK] == WEIGHT_SLEEVE
    assert GOLD not in weights
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_gold_stop_skips_gold_even_when_it_trends():
    weights = low_volatility_targets({BANK: _up(), GOLD: _up()}, allow_gold=False)
    assert weights[BANK] == WEIGHT_SLEEVE
    assert GOLD not in weights


def test_bonds_split_the_sleeve_when_neither_gold_nor_bank_trends():
    """2026-12-10 起不再买政金债：黄金/银行都不达标时，30% 平分给 30 年/10 年
    国债（各 +一半，变成 50%/50%）。"""
    weights = low_volatility_targets({BANK: [1.0] * 5, GOLD: [1.0] * 5})
    assert weights[BOND30] == pytest.approx(WEIGHT_30Y + WEIGHT_SLEEVE / 2.0)
    assert weights[BOND] == pytest.approx(WEIGHT_10Y + WEIGHT_SLEEVE / 2.0)
    assert BANK not in weights
    assert GOLD not in weights
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_dual_ma_state_ignores_single_day_close_dip_below_short_ma():
    """2026-12-10 起趋势判断改成经典金叉/死叉双均线状态（20日均线>60日均线），
    不再额外要求收盘站上20日均线——单日收盘大跳水、跌破20日均线但没把20日均线
    拖到60日均线下方时，仍然算达标，不会因为这一天的回落被临时换出。"""
    series = [100.0]
    for _ in range(84):
        series.append(series[-1] * 1.01)
    series.append(series[-1] * 0.85)  # 单日大跳水，跌破20日均线，但20日均线仍远高于60日均线

    weights = low_volatility_targets({GOLD: series, BANK: [1.0] * 5})
    assert weights[GOLD] == WEIGHT_SLEEVE
    assert BANK not in weights
