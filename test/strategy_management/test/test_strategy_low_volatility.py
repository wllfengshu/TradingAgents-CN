"""低波策略：国债各 35%，其余 30% 只看黄金，不达标则平分给 30 年/10 年国债。

2026-12-13（用户确认）：银行不再是这档的备选——银行已经移进行业 ETF 轮动池
（见 book_codes.py 的改动说明），低波这边黄金不达标时不再退而求其次看银行的
双均线状态，直接平分给两只国债。
"""

import pytest

from zstock.common.book_codes import BOND, BOND30, GOLD
from zstock.strategy_management.strategy_low.allocation import (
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


def test_gold_takes_the_sleeve_when_it_trends():
    weights = low_volatility_targets({**_both_bonds(), GOLD: _up()})
    assert weights[BOND30] == WEIGHT_30Y
    assert weights[BOND] == WEIGHT_10Y
    assert weights[GOLD] == WEIGHT_SLEEVE
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_bonds_split_the_sleeve_when_gold_fails():
    """2026-12-13 起黄金不达标直接平分给两只国债，不再看银行。"""
    weights = low_volatility_targets({**_both_bonds(), GOLD: [1.0] * 5})
    assert weights[BOND30] == pytest.approx(WEIGHT_30Y + WEIGHT_SLEEVE / 2.0)
    assert weights[BOND] == pytest.approx(WEIGHT_10Y + WEIGHT_SLEEVE / 2.0)
    assert GOLD not in weights
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_gold_stop_skips_gold_even_when_it_trends():
    """allow_gold=False（比如黄金当天刚止损）时不选黄金，直接平分给两只国债
    ——不再有银行这个中间台阶。"""
    weights = low_volatility_targets(
        {**_both_bonds(), GOLD: _up()}, allow_gold=False
    )
    assert GOLD not in weights
    assert weights[BOND30] == pytest.approx(WEIGHT_30Y + WEIGHT_SLEEVE / 2.0)
    assert weights[BOND] == pytest.approx(WEIGHT_10Y + WEIGHT_SLEEVE / 2.0)


def test_excluded_gold_falls_back_to_bonds():
    """exclude 里有黄金（比如ETF轮动今天已经选中它）时同样不选，直接平分
    给两只国债。"""
    weights = low_volatility_targets(
        {**_both_bonds(), GOLD: _up()}, exclude={"518880"}
    )
    assert GOLD not in weights
    assert weights[BOND30] == pytest.approx(WEIGHT_30Y + WEIGHT_SLEEVE / 2.0)
    assert weights[BOND] == pytest.approx(WEIGHT_10Y + WEIGHT_SLEEVE / 2.0)


def test_dual_ma_state_ignores_single_day_close_dip_below_short_ma():
    """2026-12-10 起趋势判断改成经典金叉/死叉双均线状态（20日均线>60日均线），
    不再额外要求收盘站上20日均线——单日收盘大跳水、跌破20日均线但没把20日均线
    拖到60日均线下方时，仍然算达标，不会因为这一天的回落被临时换出。"""
    series = [100.0]
    for _ in range(84):
        series.append(series[-1] * 1.01)
    series.append(series[-1] * 0.85)  # 单日大跳水，跌破20日均线，但20日均线仍远高于60日均线

    weights = low_volatility_targets({**_both_bonds(), GOLD: series})
    assert weights[GOLD] == WEIGHT_SLEEVE


def test_bond30_missing_history_redirects_weight_to_bond10():
    """2026-12-12 修复：之前 BOND30 不管有没有真实行情都会被分配权重（真实
    案例：三十年国债 ETF 511090 在 2023-06-13 之前完全没有上市数据，2020~
    2023 年中的回测里，这部分权重每天都"押"在一个不存在的标的上吃 0% 收益，
    不报错、不留痕）。现在 closes 里完全没有 BOND30 时，它原本该拿到的权重
    （35% 固定档 + 都不达标时的额外 15%）要全部转给确认有数据的 BOND
    （十年国债），不能凭空分配给一个不存在的标的。"""
    closes_no_bond30 = {BOND: _up(), GOLD: [1.0] * 5}
    weights = low_volatility_targets(closes_no_bond30)
    assert BOND30 not in weights
    # 70%（30年+10年档）全部转给 10 年国债，再加黄金不达标时的 30%，
    # 这部分同样全部转给 10 年国债——加总应该是 1.0，不是旧 bug 那样只有 0.3。
    assert weights[BOND] == pytest.approx(1.0)
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_both_bonds_missing_drops_that_weight_without_crashing():
    """30 年/10 年国债都没有数据时（理论场景，目前没有真实标的会触发），
    这部分权重彻底不分配——不能凭空造一个标的接住它，但也不能崩。"""
    weights = low_volatility_targets({GOLD: _up()})
    assert BOND30 not in weights
    assert BOND not in weights
    assert weights[GOLD] == WEIGHT_SLEEVE
    # 只有黄金那 30% 真正分配出去了，其余 70% 因为两只国债都没数据而放弃。
    assert sum(weights.values()) == pytest.approx(WEIGHT_SLEEVE)


def test_explicit_zero_weight_config_is_respected_not_clobbered_to_default():
    """2026-12-12 回归：_resolve_weights 原来写成
    `float(cfg.get(key, default) or default)`，`0.0 or default` 会把显式
    配成 0 的权重悄悄改回旧默认值——即便 resolve_book_cfg 已经把这个键填
    成了配置里真实的 0.0。

    国债那两档（30年/10年）在两个标的都有数据时，add_bond_pair 按设计
    总是把两者之和平分（不是各自独立生效，只有总和才有意义），所以要验证
    "显式 0 不被静默换回默认值"，必须把两档都配成 0（让总和也是 0），
    不能只把其中一档配成 0、另一档配成非默认值——那样测的是
    add_bond_pair 的平分设计，不是这次要修的 falsy-zero bug。"""
    params = {
        "book_regime": {
            "low_vol_bond30_weight": 0.0,
            "low_vol_bond10_weight": 0.0,
            "low_vol_sleeve_weight": 0.0,
        }
    }
    weights = low_volatility_targets({**_both_bonds(), GOLD: _up()}, params=params)
    # 三档全部显式配成 0：修复前会被静默换回 0.35/0.35/0.30，修复后应该
    # 什么都不分配。
    assert weights == {}
