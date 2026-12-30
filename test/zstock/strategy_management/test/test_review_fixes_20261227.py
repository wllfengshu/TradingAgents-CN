"""2026-12-27 review 修复回归：T+1 开盘卖出、波动率口径、滑点、缺数据不放行、状态文件。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd
import pytest

from test.zstock.strategy_management.test.conftest import make_offline_pipeline
from zstock.strategy_management.market_book import BOOK_LOOKBACK_CALENDAR_DAYS
from zstock.strategy_management.script.backtester import Backtester
from zstock.strategy_management.strategy_section.funnel import SignalFunnelMixin
from zstock.strategy_management.strategy_section.turnover_controller import TurnoverController

D1, D2 = "2025-03-03", "2025-03-04"
A, B = "600000", "600036"


def _bar(day, open_, close):
    return pd.DataFrame(
        [{"trade_date": day, "open": open_, "high": max(open_, close),
          "low": min(open_, close), "close": close}]
    )


def _bt():
    return Backtester(strategy_pipeline=make_offline_pipeline())


def _held(code, weight):
    return pd.DataFrame(
        [{"code": code, "weight": weight, "score": 1.0,
          "entry_date": "2025-02-03", "entry_price": 10.0}]
    )


def _rebalance(bt, old, target, prices):
    new = bt._attach_entry_meta(target, old, prices, {}, D1)
    return bt._commit_holdings(new, prices, {}, D1, previous=old)


def test_exit_is_filled_at_next_open_and_bears_overnight_gap():
    bt = _bt()
    holdings, prices = _rebalance(
        bt, _held(A, 0.4), pd.DataFrame([{"code": B, "weight": 0.4, "score": 1.0}]), {A: 10.0}
    )
    day = {A: _bar(D2, 9.5, 11.0), B: _bar(D2, 20.0, 21.0)}
    out, rets, _bases, prices, _n = bt._mark_to_market_and_fill_entries(holdings, prices, day, D2)
    assert list(out["code"]) == [B]
    assert out.attrs["open_sell_returns"][A] == pytest.approx(0.4 * -0.05)  # 开盘价，不是收盘价
    assert rets[B] == pytest.approx(0.05)  # 新买只吃开盘到收盘
    assert A not in prices


def test_reduction_sells_only_the_reduced_part_at_open():
    bt = _bt()
    holdings, prices = _rebalance(
        bt, _held(A, 0.4), pd.DataFrame([{"code": A, "weight": 0.1, "score": 1.0}]), {A: 10.0}
    )
    out, rets, _b, _p, _n = bt._mark_to_market_and_fill_entries(
        holdings, prices, {A: _bar(D2, 9.8, 10.2)}, D2
    )
    assert float(out["weight"].iloc[0]) == pytest.approx(0.1)
    assert rets[A] == pytest.approx(0.02)
    assert out.attrs["open_sell_returns"][A] == pytest.approx(0.3 * -0.02)


@pytest.mark.parametrize("bar", [None, _bar(D2, 9.0, 9.0)], ids=["suspended", "limit_down_open"])
def test_unsellable_exit_is_kept_and_shrinks_buys(bar):
    bt = _bt()
    holdings, prices = _rebalance(
        bt, _held(A, 0.6), pd.DataFrame([{"code": B, "weight": 1.0, "score": 1.0}]), {A: 10.0}
    )
    day = {B: _bar(D2, 20.0, 20.0)}
    if bar is not None:
        day[A] = bar
    out, _r, _b, _p, _n = bt._mark_to_market_and_fill_entries(holdings, prices, day, D2)
    weights = dict(zip(out["code"], out["weight"]))
    assert weights[A] == pytest.approx(0.6)
    assert weights[B] == pytest.approx(0.4)
    assert sum(weights.values()) <= 1.0 + 1e-9


@pytest.mark.asyncio
async def test_vol_brake_sees_same_day_index_close():
    """灯和波动率刹车必须用同一份含当日收盘的指数序列。"""
    pipe = make_offline_pipeline()
    bt = Backtester(strategy_pipeline=pipe)
    lights, vols = [], []
    orig_note, orig_exec = pipe.market_grade, pipe.execute_full_pipeline

    async def _note(td, **kw):
        lights.append(list(kw["index_closes"]))
        return await orig_note(td, **kw)

    async def _exec(**kw):
        vols.append(list(kw["index_closes"]))
        return await orig_exec(**kw)

    pipe.market_grade, pipe.execute_full_pipeline = _note, _exec
    closes = {D1: 4000.0, D2: 4100.0}
    bt._ohlcv_full = {
        "399300": pd.DataFrame([{"trade_date": d, "close": c} for d, c in closes.items()])
    }
    await bt.run(
        start_date=D1, end_date=D2, rebalance_freq=1, verbose=False,
        ohlcv_provider=lambda td: {"399300": _bar(td, closes[td], closes[td])},
    )
    assert all(v in lights for v in vols)
    assert vols[-1][-1] == 4100.0


def test_book_lookback_covers_vol_percentile_window():
    # 20 日波动 + 252 日分位 + 确认期，按每年约 242 个交易日折算
    assert BOOK_LOOKBACK_CALENDAR_DAYS * 242 / 365 > 20 + 252 + 60


def test_slippage_only_where_fill_differs_from_open():
    """股票/行业 ETF 只在买入时收滑点；国债/黄金买卖都按更小的滑点收，且没有佣金。"""
    tc = TurnoverController(
        fee_rate=0.001, etf_fee_rate=0.001, stamp_tax=0.002,
        slippage_buy_bps=10, slippage_low_vol_bps=2,
    )
    empty = pd.DataFrame(columns=["code", "weight"])

    def cost(code, *, buy):
        held = pd.DataFrame([{"code": code, "weight": 1.0}])
        pair = (empty, held) if buy else (held, empty)
        return tc.estimate_trading_costs(*pair)["cost_pct"]

    assert cost("600000", buy=True) == pytest.approx(0.001 + 0.001)
    assert cost("600000", buy=False) == pytest.approx(0.001 + 0.002)
    assert cost("512880", buy=True) == pytest.approx(0.001 + 0.001)
    assert cost("512880", buy=False) == pytest.approx(0.001)
    for code in ("511260", "518880"):
        assert cost(code, buy=True) == pytest.approx(0.0002)
        assert cost(code, buy=False) == pytest.approx(0.0002)


@pytest.mark.asyncio
async def test_precomputed_candidates_get_5d_return():
    days = pd.bdate_range(end=D2, periods=8).strftime("%Y-%m-%d")
    frame = pd.DataFrame({"trade_date": days, "close": [10, 10, 10, 10, 10, 10, 10, 9.0]})
    stale = frame.iloc[:-1]

    class _QS:
        async def get_ohlcv_batch(self, codes, start, end, **_kw):
            return {A: frame, B: stale}

    host = SimpleNamespace(_query_service=_QS())
    cands = [{"code": A, "stock_return_5d": float("nan")}, {"code": B, "stock_return_5d": float("nan")}]
    await SignalFunnelMixin._fill_stock_return_5d(host, D2, cands)
    assert cands[0]["stock_return_5d"] == pytest.approx(-0.1)
    assert cands[1]["stock_return_5d"] != cands[1]["stock_return_5d"]  # 当日停牌：保持 NaN


@pytest.mark.asyncio
async def test_quote_failure_blocks_all_new_buys():
    class _QS:
        async def get_ohlcv_batch(self, *_a, **_k):
            raise RuntimeError("db down")

    pipe = make_offline_pipeline()
    pipe._query_service = _QS()
    out = await pipe._drop_untradable_stocks(
        pd.DataFrame({"code": [A, B], "rank": [1, 2]}), D2
    )
    assert out.empty


def _state_pipe(path):
    pipe = make_offline_pipeline()
    pipe.bind_runtime_state(str(path))
    return pipe


def test_runtime_state_falls_back_to_backup_then_refuses(tmp_path):
    path = tmp_path / "runtime_state.json"
    pipe = _state_pipe(path)
    pipe._load_runtime_file()  # 首次运行：没有文件是正常的
    pipe._entry_prices = {A: 10.0}
    pipe._save_runtime_file()
    pipe._entry_prices = {A: 11.0}
    pipe._save_runtime_file()
    assert json.loads(path.read_text(encoding="utf-8"))["entry_prices"] == {A: 11.0}

    path.write_text('{"entry_prices": {', encoding="utf-8")
    restored = _state_pipe(path)
    restored._load_runtime_file()
    assert restored._entry_prices == {A: 10.0}

    # 主文件已坏时保存，不能把坏文件复制成备份
    restored._save_runtime_file()
    backup = path.with_name(path.name + ".bak")
    assert json.loads(backup.read_text(encoding="utf-8"))["entry_prices"] == {A: 10.0}

    path.write_text("broken", encoding="utf-8")
    backup.write_text("broken", encoding="utf-8")
    with pytest.raises(RuntimeError, match="拒绝用空状态继续"):
        _state_pipe(path)._load_runtime_file()


