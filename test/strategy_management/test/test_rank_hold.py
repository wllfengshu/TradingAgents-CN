"""连续出现在要买的名单里才买。卖掉只看调用方标出的走势退出。"""

import pandas as pd
import pytest

from zstock.strategy_management.strategy_section.rank_hold import (
    closes_asof,
    intended_buys,
    rank_stock_weights,
    trail_from_high_broken,
)


def _signals():
    return pd.DataFrame(
        {
            "code": ["600001", "600002", "600003", "600004", "600005", "600006"],
            "rank": [1, 2, 3, 4, 5, 8],
        }
    )


def test_buys_top_n_at_single_name_cap():
    weights = rank_stock_weights(_signals(), [], n=3, cap=0.2)
    assert list(weights) == ["600001", "600002", "600003"]
    assert abs(sum(weights.values()) - 0.6) < 1e-8


def test_keeps_held_name_still_on_the_list_even_past_n():
    weights = rank_stock_weights(
        _signals(),
        ["600006", "600002", "600003"],
        n=3,
        cap=0.2,
        confirmed=[],
    )
    assert set(weights) == {"600006", "600002", "600003"}


def test_keeps_held_name_missing_from_the_list_until_its_trend_breaks():
    weights = rank_stock_weights(
        _signals(),
        ["600009", "600002"],
        n=3,
        cap=0.2,
        confirmed=["600001", "600002", "600003"],
    )
    assert set(weights) == {"600009", "600002", "600001"}


def test_trend_break_sells_a_name_that_is_still_on_the_list():
    weights = rank_stock_weights(
        _signals(),
        ["600002"],
        n=3,
        cap=0.2,
        exit_codes=["600002"],
        confirmed=["600001", "600003"],
    )
    assert "600002" not in weights
    assert set(weights) == {"600001", "600003"}


def test_trail_sells_a_winner_on_the_pullback_and_ignores_a_single_close():
    assert trail_from_high_broken([10.0], -0.08) is False
    assert trail_from_high_broken([10.0, 15.0, 13.9], -0.08) is False
    assert trail_from_high_broken([10.0, 15.0, 13.8], -0.08) is True
    assert trail_from_high_broken([10.0, 9.2], -0.08) is True


def test_trail_requires_profit_before_arming():
    entry = 10.0
    trail = -0.05
    # 从未浮盈：不因从开盘价回撤而卖
    assert (
        trail_from_high_broken(
            [10.0, 9.5, 9.0], trail, entry_price=entry
        )
        is False
    )
    # 曾浮盈、回撤触发
    assert (
        trail_from_high_broken(
            [10.0, 11.0, 10.3], trail, entry_price=entry
        )
        is True
    )
    # 要求至少 5% 浮盈才武装：涨到 4% 不卖
    assert (
        trail_from_high_broken(
            [10.0, 10.4, 9.7],
            trail,
            entry_price=entry,
            arm_min_profit_pct=0.05,
        )
        is False
    )


def test_closes_asof_uses_the_latest_date_when_rows_are_unsorted():
    frame = pd.DataFrame(
        {
            "trade_date": ["2025-07-29", "2025-06-18", "2025-07-21"],
            "close": [19.72, 19.45, 20.78],
        }
    )
    closes = closes_asof(frame, "2025-07-29", "2025-06-18")
    assert closes[-1] == pytest.approx(19.72)
    assert max(closes) == pytest.approx(20.78)
    assert trail_from_high_broken(closes, -0.05) is True


def test_unconfirmed_name_is_not_bought():
    weights = rank_stock_weights(
        _signals(),
        [],
        n=3,
        cap=0.2,
        confirmed=["600002"],
    )
    assert list(weights) == ["600002"]


def test_exit_code_is_not_kept_or_bought():
    weights = rank_stock_weights(
        _signals(),
        ["600001", "600002"],
        n=3,
        cap=0.2,
        exit_codes=["600001"],
        confirmed=["600001", "600003"],
    )
    assert "600001" not in weights
    assert set(weights) == {"600002", "600003"}


def test_sector_cap_backfills_past_the_blocked_rank():
    signals = _signals()
    signals["sector_code"] = ["A", "A", "A", "B", "B", "B"]
    assert intended_buys(signals, 3, 2) == ["600001", "600002", "600004"]
    weights = rank_stock_weights(
        signals,
        [],
        n=3,
        cap=0.2,
        max_per_sector=2,
        confirmed=["600001", "600002", "600004"],
    )
    assert list(weights) == ["600001", "600002", "600004"]


def test_full_book_of_names_still_listed_does_not_swap_in_a_new_one():
    weights = rank_stock_weights(
        _signals(),
        ["600004", "600005", "600006"],
        n=3,
        cap=0.2,
        confirmed=["600001"],
    )
    assert set(weights) == {"600004", "600005", "600006"}
