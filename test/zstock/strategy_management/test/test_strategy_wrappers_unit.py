"""低波 / 行业 ETF 策略类的取数包装单测：假 query_service 注入，不连库不拉行情。

重点覆盖此前未被单测触达的 ``Strategy.select``、``_load_closes``、``_trade_day``
以及 ``industry_targets`` 的早退分支。
"""
from __future__ import annotations

from datetime import datetime

import pandas as pd
import pytest

from zstock.common.book_codes import BOND, BOND30, GOLD
from zstock.strategy_management.strategy_etf import rotation as rot
from zstock.strategy_management.strategy_low import allocation as alloc


class FakeQueryService:
    def __init__(self, frames):
        self.frames = frames
        self.calls = []

    async def get_ohlcv_batch(self, codes, start, end, period="daily"):
        self.calls.append((list(codes), start, end, period))
        return {str(c): self.frames.get(str(c)) for c in codes}


def _frame(days, closes):
    return pd.DataFrame({"trade_date": days, "close": closes})


# ===========================================================================
# 低波：allocation
# ===========================================================================
def test_low_vol_trade_day_and_load_closes_branches():
    assert alloc._trade_day("2026-01-02") == "2026-01-02"
    assert alloc._trade_day(None) == datetime.now().strftime("%Y-%m-%d")

    frames = {
        BOND30: _frame(["2026-01-01", "2026-01-02", "2026-01-03"], [10.0, "bad", 12.0]),
        BOND: _frame(["2026-01-01", "2026-01-02"], [-1.0, 0.0]),
        GOLD: None,
        "EMPTY": pd.DataFrame(columns=["trade_date"]),
        "NOCLOSE": pd.DataFrame({"trade_date": ["2026-01-01"], "other": [1]}),
    }
    import asyncio

    qs = FakeQueryService(frames)
    out = asyncio.run(alloc._load_closes(qs, [BOND30, BOND, GOLD, "EMPTY", "NOCLOSE"], "2026-01-02"))
    # 2026-01-03 晚于 end 被过滤；"bad" 被跳过；负价/零价被跳过 -> BOND 无有效收盘被丢弃
    assert out == {BOND30: [10.0]}
    assert qs.calls[0][3] == "daily"
    assert qs.calls[0][1] == "2024-08-20"  # end - 500 days


def test_low_vol_select_uses_injected_query_service():
    up = [float(i + 1) for i in range(80)]
    days = [f"2026-01-{i + 1:02d}" for i in range(30)]
    frames = {
        BOND30: _frame(days, up[:30]),
        BOND: _frame(days, up[:30]),
        GOLD: _frame(days, up[:30]),
    }
    qs = FakeQueryService(frames)
    strategy = alloc.LowVolatilityStrategy(qs)
    weights = __import__("asyncio").run(
        strategy.select("2026-01-30", params={"book_regime": {"gold_price_confirm_days": 0}}, allow_gold=False)
    )
    assert BOND30 in weights and BOND in weights
    assert GOLD not in weights
    assert abs(sum(weights.values()) - 1.0) < 1e-8
    assert qs.calls and set(qs.calls[0][0]) == {BOND30, BOND, GOLD}


def test_low_vol_select_falls_back_to_default_query_service(monkeypatch):
    up = [float(i + 1) for i in range(80)]
    seen = {}

    def fake_default():
        seen["qs"] = FakeQueryService({BOND30: _frame(["2026-01-02"] * 30, up[:30]),
                                       BOND: _frame(["2026-01-02"] * 30, up[:30]),
                                       GOLD: _frame(["2026-01-02"] * 30, up[:30])})
        return seen["qs"]

    monkeypatch.setattr(alloc, "get_data_query_service", fake_default)
    strategy = alloc.LowVolatilityStrategy()
    weights = __import__("asyncio").run(
        strategy.select(None, params={"book_regime": {"gold_price_confirm_days": 0}}, allow_gold=False)
    )
    assert BOND30 in weights and BOND in weights
    assert "qs" in seen


def test_low_vol_only_bond30_available():
    """只有一个国债有行情时，另一个国债那半份权重全部并入唯一可用的那只。"""
    up = [float(i + 1) for i in range(80)]
    weights = alloc.low_volatility_targets({BOND30: up}, allow_gold=False)
    assert weights == {BOND30: pytest.approx(1.0)}


# ===========================================================================
# 行业 ETF：rotation
# ===========================================================================
def test_industry_trade_day():
    assert rot._trade_day("2026-01-02") == "2026-01-02"
    assert rot._trade_day(None) == datetime.now().strftime("%Y-%m-%d")


def test_industry_targets_empty_closes_returns_empty():
    assert rot.industry_targets({}) == {}
    assert rot.industry_targets({"399300": [1.0] * 100}) == {}


def test_industry_targets_chosen_but_vol_history_too_short_returns_empty():
    """入选后若波动窗口数据不够（trailing_chunk 返回 None）应跳过，全部跳过返回空。"""
    n = 8
    closes = {
        "512480": [100.0 * (1.01 ** i) for i in range(n)],
        "399300": [100.0] * n,
    }
    params = {
        "book_regime": {
            "industry_etfs": ["512480"],
            "top_n": 1,
            "rank_buffer": 0,
            "mom_window": 3,
            "vol_window": 10,  # 需要 11 根，只有 8 根 -> trailing_chunk None
            "min_history": 6,
            "industry_rel_index_gate": 0.0,
            "industry_exit_confirm_days": 0,
        }
    }
    assert rot.industry_targets(closes, params=params) == {}


def test_industry_select_uses_injected_query_service():
    n = 40
    days = [str(d)[:10] for d in pd.date_range("2025-12-01", periods=n)]
    strong = [100.0 * (1.02 ** i) * (1.01 if i % 2 else 0.99) for i in range(n)]
    index = [100.0] * n
    frames = {
        "512480": _frame(days, strong),
        "399300": _frame(days, index),
    }
    qs = FakeQueryService(frames)
    strategy = rot.IndustryEtfStrategy(qs)
    params = {
        "book_regime": {
            "industry_etfs": ["512480"],
            "index_code": "399300",
            "top_n": 1,
            "rank_buffer": 0,
            "mom_window": 5,
            "vol_window": 5,
            "min_history": 6,
            "industry_rel_index_gate": 0.0,
            "industry_exit_confirm_days": 0,
        }
    }
    weights = __import__("asyncio").run(strategy.select("2026-02-09", held=None, params=params))
    assert set(weights) == {"512480"}
    assert weights["512480"] == pytest.approx(1.0)
    assert qs.calls and "512480" in qs.calls[0][0]


def test_industry_select_load_closes_filters_bad_rows():
    n = 40
    days = [str(d)[:10] for d in pd.date_range("2025-12-01", periods=n)]
    closes = [100.0 + i for i in range(n - 2)] + ["bad", None]
    frames = {
        "512480": _frame(days, closes),
        "399300": _frame(days, [100.0] * n),
    }
    import asyncio

    out = asyncio.run(rot._load_closes(FakeQueryService(frames), ["512480", "399300"], "2026-02-09"))
    assert len(out["512480"]) == n - 2
    assert out["512480"][0] == 100.0
    assert len(out["399300"]) == n


def test_industry_select_falls_back_to_default_query_service(monkeypatch):
    n = 40
    days = [str(d)[:10] for d in pd.date_range("2025-12-01", periods=n)]
    frames = {
        "512480": _frame(days, [100.0 * (1.02 ** i) * (1.01 if i % 2 else 0.99) for i in range(n)]),
        "399300": _frame(days, [100.0] * n),
    }
    monkeypatch.setattr(rot, "get_data_query_service", lambda: FakeQueryService(frames))
    params = {
        "book_regime": {
            "industry_etfs": ["512480"],
            "index_code": "399300",
            "top_n": 1,
            "rank_buffer": 0,
            "mom_window": 5,
            "vol_window": 5,
            "min_history": 6,
            "industry_rel_index_gate": 0.0,
            "industry_exit_confirm_days": 0,
        }
    }
    weights = __import__("asyncio").run(rot.IndustryEtfStrategy().select("2026-02-09", params=params))
    assert set(weights) == {"512480"}
