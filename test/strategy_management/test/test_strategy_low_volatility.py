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


def _both_bonds() -> dict:
    """30 年/10 年国债都有正常价格历史——正常场景的默认 closes 片段，
    下面大多数测试都需要先把这两个标的的数据喂进去，否则 2026-12-12 新增的
    数据可用性检查会把它们当成"没上市"处理。"""
    return {BOND30: _up(), BOND: _up()}


def test_gold_takes_the_sleeve_when_both_trend():
    weights = low_volatility_targets({**_both_bonds(), BANK: _up(), GOLD: _up()})
    assert weights[BOND30] == WEIGHT_30Y
    assert weights[BOND] == WEIGHT_10Y
    assert weights[GOLD] == WEIGHT_SLEEVE
    assert BANK not in weights
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_bank_takes_the_sleeve_when_gold_fails():
    weights = low_volatility_targets({**_both_bonds(), BANK: _up(), GOLD: [1.0] * 10})
    assert weights[BANK] == WEIGHT_SLEEVE
    assert GOLD not in weights
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_gold_stop_skips_gold_even_when_it_trends():
    weights = low_volatility_targets(
        {**_both_bonds(), BANK: _up(), GOLD: _up()}, allow_gold=False
    )
    assert weights[BANK] == WEIGHT_SLEEVE
    assert GOLD not in weights


def test_bonds_split_the_sleeve_when_neither_gold_nor_bank_trends():
    """2026-12-10 起不再买政金债：黄金/银行都不达标时，30% 平分给 30 年/10 年
    国债（各 +一半，变成 50%/50%）。"""
    weights = low_volatility_targets(
        {**_both_bonds(), BANK: [1.0] * 5, GOLD: [1.0] * 5}
    )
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

    weights = low_volatility_targets({**_both_bonds(), GOLD: series, BANK: [1.0] * 5})
    assert weights[GOLD] == WEIGHT_SLEEVE
    assert BANK not in weights


def test_bond30_missing_history_redirects_weight_to_bond10():
    """2026-12-12 修复：之前 BOND30 不管有没有真实行情都会被分配权重（真实
    案例：三十年国债 ETF 511090 在 2023-06-13 之前完全没有上市数据，2020~
    2023 年中的回测里，这部分权重每天都"押"在一个不存在的标的上吃 0% 收益，
    不报错、不留痕）。现在 closes 里完全没有 BOND30 时，它原本该拿到的权重
    （35% 固定档 + 都不达标时的额外 15%）要全部转给确认有数据的 BOND
    （十年国债），不能凭空分配给一个不存在的标的。"""
    closes_no_bond30 = {BOND: _up(), BANK: [1.0] * 5, GOLD: [1.0] * 5}
    weights = low_volatility_targets(closes_no_bond30)
    assert BOND30 not in weights
    # 70%（30年+10年档）全部转给 10 年国债，再加黄金/银行都不达标时的 30%，
    # 这部分同样全部转给 10 年国债——加总应该是 1.0，不是旧 bug 那样只有 0.3。
    assert weights[BOND] == pytest.approx(1.0)
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_both_bonds_missing_drops_that_weight_without_crashing():
    """30 年/10 年国债都没有数据时（理论场景，目前没有真实标的会触发），
    这部分权重彻底不分配——不能凭空造一个标的接住它，但也不能崩。"""
    weights = low_volatility_targets({BANK: _up(), GOLD: _up()})
    assert BOND30 not in weights
    assert BOND not in weights
    assert weights[GOLD] == WEIGHT_SLEEVE
    # 只有黄金那 30% 真正分配出去了，其余 70% 因为两只国债都没数据而放弃。
    assert sum(weights.values()) == pytest.approx(WEIGHT_SLEEVE)
