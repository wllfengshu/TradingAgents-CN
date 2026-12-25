"""2026-12-10：新买入要求最近 liquidity_window 日均成交额达标（min_avg_amount）。

只挡新买入，不强制卖已持有；历史不够/取不到行情都按"不能悄悄放行"处理，
和股价缺失走同一个原则（见 pipeline.py::_drop_untradable_stocks）。
"""

from __future__ import annotations

import pandas as pd
import pytest

from test.zstock.strategy_management.test.conftest import make_offline_pipeline

WINDOW = 20
FLOOR = 20_000_000.0


def _bars(trade_date_end: str, n: int, amount: float, close: float = 10.0) -> pd.DataFrame:
    dates = pd.bdate_range(end=trade_date_end, periods=n).strftime("%Y-%m-%d").tolist()
    return pd.DataFrame(
        {
            "trade_date": dates,
            "open": [close] * n,
            "close": [close] * n,
            "amount": [amount] * n,
        }
    )


class _FakeQS:
    def __init__(self, frames: dict):
        self._frames = frames
        self.calls: list[list[str]] = []

    async def get_ohlcv_batch(self, codes, start, end, **kwargs):
        self.calls.append(list(codes))
        return {c: self._frames[c] for c in codes if c in self._frames}


def _signals(codes: list[str]) -> pd.DataFrame:
    return pd.DataFrame(
        [{"code": c, "final_score": 1.0, "rank": i + 1} for i, c in enumerate(codes)]
    )


@pytest.mark.asyncio
async def test_liquid_stock_passes_illiquid_stock_blocked():
    pipe = make_offline_pipeline()
    td = "2024-06-14"
    pipe._query_service = _FakeQS(
        {
            "600000": _bars(td, WINDOW, amount=FLOOR * 2),  # 流动性充足
            "600001": _bars(td, WINDOW, amount=FLOOR * 0.1),  # 流动性不足
        }
    )
    out = await pipe._drop_untradable_stocks(_signals(["600000", "600001"]), td)
    assert set(out["code"]) == {"600000"}


@pytest.mark.asyncio
async def test_insufficient_history_blocked_not_silently_allowed():
    pipe = make_offline_pipeline()
    td = "2024-06-14"
    pipe._query_service = _FakeQS(
        {
            # 只有 5 天历史，不够 liquidity_window=20 天，即使这 5 天金额很大也不能放行
            "600000": _bars(td, 5, amount=FLOOR * 100),
        }
    )
    out = await pipe._drop_untradable_stocks(_signals(["600000"]), td)
    assert out.empty


@pytest.mark.asyncio
async def test_missing_quote_entirely_blocked_when_liquidity_check_enabled():
    pipe = make_offline_pipeline()
    td = "2024-06-14"
    # get_ohlcv_batch 对这只代码完全没返回数据（比如停牌/数据源缺失）
    pipe._query_service = _FakeQS({})
    out = await pipe._drop_untradable_stocks(_signals(["600000"]), td)
    assert out.empty


@pytest.mark.asyncio
async def test_liquidity_check_disabled_when_min_avg_amount_is_zero():
    pipe = make_offline_pipeline()
    pipe.config.setdefault("exit_rules", {})["min_avg_amount"] = 0
    td = "2024-06-14"
    pipe._query_service = _FakeQS(
        {"600000": _bars(td, WINDOW, amount=1.0)}  # 流动性极差，但检查已关闭
    )
    out = await pipe._drop_untradable_stocks(_signals(["600000"]), td)
    assert set(out["code"]) == {"600000"}


@pytest.mark.asyncio
async def test_price_floor_still_enforced_alongside_liquidity_check():
    pipe = make_offline_pipeline()
    td = "2024-06-14"
    pipe._query_service = _FakeQS(
        {"600000": _bars(td, WINDOW, amount=FLOOR * 2, close=2.0)}  # 流动性够，但股价<5元
    )
    out = await pipe._drop_untradable_stocks(_signals(["600000"]), td)
    assert out.empty


@pytest.mark.asyncio
async def test_etf_and_bond_codes_are_not_subject_to_liquidity_check():
    """非股票代码（ETF/国债等）不走这条流动性筛选，它们的流动性在池子筛选阶段已经把关过。"""
    pipe = make_offline_pipeline()
    td = "2024-06-14"
    pipe._query_service = _FakeQS({})
    out = await pipe._drop_untradable_stocks(_signals(["511260"]), td)
    # 511260（十年国债）不是 is_stock()，_drop_untradable_stocks 一开始就把它从
    # codes 里过滤掉了，不会发起行情查询，原样放行。
    assert set(out["code"]) == {"511260"}
