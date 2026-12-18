"""低波策略：国债各 35%，其余 30% 只看黄金，不达标则平分给 30 年/10 年国债。

2026-12-13（用户确认）：银行不再是这档的备选——银行已经移进行业 ETF 轮动池
（见 book_codes.py 的改动说明），低波这边黄金不达标时不再退而求其次看银行的
双均线状态，直接平分给两只国债。

2026-12-18：默认配置 strategy_params.json 里 gold_price_confirm_days 已改回 0
（仅双均线金叉/死叉，关闭价格确认层）。下面「方案 A」那几组用例要覆盖价格层
本身的实现，必须显式传 params 把该值开成 2，否则会跟着磁盘默认配置退化成
仅双均线、断言失真；test_gold_price_confirm_days_zero_restores_dual_ma_only
则专门验证配置关掉价格层时的对照行为。
"""

import pytest

from zstock.common.book_codes import BOND, BOND30, GOLD
from zstock.factor_management.factors_low import LowFactors
from zstock.strategy_management.strategy_low.allocation import (
    WEIGHT_10Y,
    WEIGHT_30Y,
    WEIGHT_SLEEVE,
    low_volatility_targets,
)


def _up(n: int = 80) -> list[float]:
    return [float(i + 1) for i in range(n)]


# 方案 A（价格确认层）开启时的配置：与磁盘默认配置（0，仅双均线）解耦，
# 让下面几个用例测的是价格层实现本身，而不是当天 strategy_params.json 的值。
_SCHEME_A_PARAMS = {"book_regime": {"gold_price_confirm_days": 2}}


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


def test_scheme_a_ignores_single_day_close_dip_below_short_ma():
    """方案 A：仅 1 日收盘跌破 20 日均线、双均线仍多头 → 仍配黄金。"""
    series = [100.0]
    for _ in range(84):
        series.append(series[-1] * 1.01)
    series.append(series[-1] * 0.85)  # 单日大跳水，跌破20日均线，但20日均线仍远高于60日均线

    weights = low_volatility_targets(
        {**_both_bonds(), GOLD: series}, params=_SCHEME_A_PARAMS
    )
    assert weights[GOLD] == WEIGHT_SLEEVE


def test_scheme_a_exits_after_two_days_below_short_ma_while_dual_ma_holds():
    """方案 A：均线仍多头时，连续 2 日收盘低于 20 日均线 → 机动档不配黄金。"""
    series = [100.0]
    for _ in range(84):
        series.append(series[-1] * 1.01)
    series.append(series[-1] * 0.82)
    series.append(series[-1] * 0.96)

    assert LowFactors.dual_ma_trend(series, len(series) - 1, 20, 60) is True
    assert (
        LowFactors.gold_sleeve_ok(series, len(series) - 1, 20, 60, 2) is False
    )

    weights = low_volatility_targets(
        {**_both_bonds(), GOLD: series}, params=_SCHEME_A_PARAMS
    )
    assert GOLD not in weights
    assert weights[BOND30] == pytest.approx(WEIGHT_30Y + WEIGHT_SLEEVE / 2.0)
    assert weights[BOND] == pytest.approx(WEIGHT_10Y + WEIGHT_SLEEVE / 2.0)
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_scheme_a_reentry_needs_two_days_above_short_ma():
    """曾被价格规则踢出后，仅 1 日站上 20 日均线不足以重新配满机动档。"""
    series = [100.0]
    for _ in range(84):
        series.append(series[-1] * 1.01)
    series.append(series[-1] * 0.82)
    series.append(series[-1] * 0.96)
    series.append(series[-1] * 1.08)

    i = len(series) - 1
    assert LowFactors.dual_ma_trend(series, i, 20, 60) is True
    assert LowFactors.gold_sleeve_ok(series, i, 20, 60, 2) is False

    weights = low_volatility_targets(
        {**_both_bonds(), GOLD: series}, params=_SCHEME_A_PARAMS
    )
    assert GOLD not in weights
    assert weights[BOND30] == pytest.approx(WEIGHT_30Y + WEIGHT_SLEEVE / 2.0)
    assert abs(sum(weights.values()) - 1.0) < 1e-8


def test_gold_price_confirm_days_zero_restores_dual_ma_only():
    """gold_price_confirm_days=0 时退化为仅双均线（对照/关停价格层）。"""
    series = [100.0]
    for _ in range(84):
        series.append(series[-1] * 1.01)
    series.append(series[-1] * 0.82)
    series.append(series[-1] * 0.96)
    params = {"book_regime": {"gold_price_confirm_days": 0}}
    weights = low_volatility_targets(
        {**_both_bonds(), GOLD: series}, params=params
    )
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
