"""资产类型判定：新实现（asset_kind）与旧实现（sleeve_combine）逐码比对。

B1 的第一步只做"对照单测"：新模块已经就位，但调用点还没切换。这个用例的
职责是证明 `classify()` 系列在**全部已知代码 + 随机代码**上和旧实现完全
等价，切换时才能保证回测数字不动。
"""

from __future__ import annotations

import random

import pytest

from zstock.common.book_codes import (
    BANK,
    BOND,
    BOND30,
    BOND_FALLBACK,
    GOLD,
    INDEX_CODE,
    INDUSTRY_ETFS,
    MARKET_INDEXES,
    POLICY,
)
from zstock.common import asset_kind
from zstock.strategy_management import sleeve_combine as old

# 已知代码：池子全集 + 常见的"边界"代码（指数、非池内 ETF、主板/创业板/科创/北交所）
_KNOWN = [
    *INDUSTRY_ETFS,
    BANK,
    BOND,
    BOND_FALLBACK,
    BOND30,
    GOLD,
    POLICY,
    INDEX_CODE,
    "159928",  # 消费（低波候选）
    "510300",  # 沪深300ETF（不在任何名单）
    "600000",
    "601998",
    "000001",
    "002202",
    "300750",
    "301001",
    "688981",
    "920001",
]


def _random_codes(n: int = 2000) -> list:
    rng = random.Random(20261215)
    out = []
    for _ in range(n):
        prefix = rng.choice(["00", "30", "60", "68", "51", "15", "56", "58", "39", "89"])
        out.append(prefix + "".join(str(rng.randint(0, 9)) for _ in range(4)))
    return out


@pytest.mark.parametrize("code", _KNOWN)
def test_known_codes_match_legacy(code):
    assert asset_kind.is_stock(code) == old.is_stock(code)
    assert asset_kind.is_risky(code) == old.is_risky(code)
    assert asset_kind.sleeve_of(code) == old.sleeve_of(code)


def test_random_codes_match_legacy():
    # 指数（含新增的四个）是一次有意的行为变更，不参与旧新比对，单独断言。
    indexes = set(MARKET_INDEXES)
    codes = [c for c in _random_codes() if c not in indexes]
    diff_stock = [c for c in codes if asset_kind.is_stock(c) != old.is_stock(c)]
    diff_risky = [c for c in codes if asset_kind.is_risky(c) != old.is_risky(c)]
    diff_sleeve = [c for c in codes if asset_kind.sleeve_of(c) != old.sleeve_of(c)]
    assert diff_stock == []
    assert diff_risky == []
    assert diff_sleeve == []


def test_classify_returns_expected_kind():
    assert asset_kind.classify("512480") == asset_kind.KIND_INDUSTRY_ETF
    assert asset_kind.classify(GOLD) == asset_kind.KIND_DEFENSIVE
    assert asset_kind.classify(BOND) == asset_kind.KIND_DEFENSIVE
    assert asset_kind.classify(INDEX_CODE) == asset_kind.KIND_INDEX
    assert asset_kind.classify("600000") == asset_kind.KIND_STOCK


def test_sleeve_of_keeps_legacy_index_bucket():
    """index 归到低波桶是旧实现的既有归类，切换前必须保持一致。"""
    assert asset_kind.sleeve_of(INDEX_CODE) == "low_vol_or_bond_or_gold"
    assert old.sleeve_of(INDEX_CODE) == "low_vol_or_bond_or_gold"


def test_universe_override_takes_effect():
    """新增能力：显式 universe 时按给定池子判定行业 ETF。

    这是 B1 的核心价值——将来"当日配置里有哪些行业 ETF"可以直接作为
    universe 传入，不再依赖模块常量。旧实现没有这个入口。
    """
    code = INDUSTRY_ETFS[0]
    assert asset_kind.classify(code) == asset_kind.KIND_INDUSTRY_ETF
    assert asset_kind.classify(code, universe=()) == asset_kind.KIND_STOCK
    assert asset_kind.classify(code, universe=[code]) == asset_kind.KIND_INDUSTRY_ETF


def test_non_hs300_indexes_are_now_index_kind():
    """2026-12-15 修复：除沪深300外的指数不再被判成个股。

    旧实现只把 INDEX_CODE(399300) 当指数，其余四个会被判为个股（可交易、
    计入风险仓）。这是有意的行为变更，单独断言，不参与旧新等价比对。
    """
    for code in MARKET_INDEXES:
        assert asset_kind.classify(code) == asset_kind.KIND_INDEX
        assert asset_kind.is_stock(code) is False
        assert asset_kind.is_risky(code) is False
        assert asset_kind.sleeve_of(code) == "low_vol_or_bond_or_gold"
    # 记录差异来源：旧规则是"不在 INDUSTRY ∪ 债金 ∪ {399300} 里就算个股"，
    # 这四个代码在旧规则下都不在排除集合里，因此会被判成个股（可交易）。
    legacy_not_stock = {*INDUSTRY_ETFS, BOND, BOND_FALLBACK, BOND30, GOLD, POLICY, INDEX_CODE}
    for code in ("399001", "399006", "000688", "899050"):
        assert code not in legacy_not_stock


def test_defensive_codes_are_not_risky():
    for code in (BOND, BOND_FALLBACK, BOND30, GOLD, POLICY):
        assert asset_kind.is_risky(code) is False
        assert asset_kind.is_stock(code) is False
