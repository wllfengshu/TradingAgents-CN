"""外层（灯 × 波动）怎么作用到三个子策略：目标仓的端到端行为。"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pandas as pd
import pytest

from test.zstock.strategy_management.test.conftest import make_offline_pipeline

STOCKS = [f"60000{i}" for i in range(4)]
ETFS = ["159928", "512010", "515220"]
NO_BRAKE = {"book_regime": {"volatility_brake": {"enabled": False}}}


def _signals(codes=STOCKS, sectors=None):
    df = pd.DataFrame(
        [
            {"code": c, "signal_type": "buy", "final_score": 100.0 - i, "rank": i + 1,
             "sector_code": (sectors or {}).get(c, f"SEC{i}")}
            for i, c in enumerate(codes)
        ],
        columns=["code", "signal_type", "final_score", "rank", "sector_code"],
    )
    return df


def _held(weights, entry_date="2023-12-01", entry_price=10.0):
    return pd.DataFrame(
        [{"code": c, "weight": w, "entry_date": entry_date, "entry_price": entry_price}
         for c, w in weights.items()]
    )


async def _targets(pipe, grade, day="2024-01-02", *, signals=None, held=None, etf=None, config=NO_BRAKE, **kw):
    pipe.market_grade = AsyncMock(return_value=grade)
    out = await pipe.execute_full_pipeline(
        trade_date=day,
        precomputed_signals=_signals() if signals is None else signals,
        current_positions=held,
        config=config,
        industry_weights=dict.fromkeys(ETFS, 1 / 3) if etf is None else etf,
        low_vol_weights={"511260": 1.0},
        **kw,
    )
    frame = out["results"]["final_holdings"]
    weights = dict(zip(frame["code"].astype(str), frame["weight"].astype(float)))
    assert sum(weights.values()) == pytest.approx(1.0)
    return weights, out


def _sum(weights, codes):
    return sum(weights.get(c, 0.0) for c in codes)


@pytest.mark.asyncio
async def test_yellow_halves_stocks_and_etf_alike():
    held = _held(dict.fromkeys(STOCKS, 0.1))
    green, _ = await _targets(make_offline_pipeline(), "green", held=held)
    yellow, out = await _targets(make_offline_pipeline(), "yellow", held=held)
    assert _sum(green, STOCKS) == pytest.approx(0.4)
    assert _sum(green, ETFS) == pytest.approx(0.6)
    for code in STOCKS + ETFS:
        assert yellow[code] == pytest.approx(green[code] * 0.5)
    assert yellow["511260"] == pytest.approx(0.5)
    assert out["results"]["risk_scale"] == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_yellow_opens_no_new_stock_but_etf_may():
    weights, _ = await _targets(make_offline_pipeline(), "yellow")
    assert _sum(weights, STOCKS) == 0.0
    assert _sum(weights, ETFS) == pytest.approx(0.3)


@pytest.mark.asyncio
async def test_light_and_volatility_multiply():
    held = _held(dict.fromkeys(STOCKS, 0.1))
    # 没有指数历史 → 按高波档 0.5
    weights, out = await _targets(make_offline_pipeline(), "yellow", held=held, config=None)
    assert out["results"]["risk_scale"] == pytest.approx(0.25)
    assert _sum(weights, STOCKS + ETFS) == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_red_clears_everything_risky_even_bought_today():
    held = _held({"600000": 0.1, "512010": 0.2}, entry_date="2024-01-02")
    weights, _ = await _targets(make_offline_pipeline(), "red", held=held)
    assert weights == {"511260": pytest.approx(1.0)}


@pytest.mark.asyncio
async def test_scale_change_beats_the_band_and_rerun_gives_the_same_answer():
    pipe = make_offline_pipeline()
    wide = {"book_regime": {"volatility_brake": {"enabled": False}, "rebalance_band": 0.9}}
    kw = {"config": wide, "respect_book_rebalance_band": True}
    full, _ = await _targets(pipe, "green", "2024-01-02", **kw)
    held = _held(full)
    _, same = await _targets(pipe, "green", "2024-01-03", held=held, **kw)
    assert same["book_rebalance_skipped"] is True
    for _ in range(2):  # 同一天重跑
        weights, out = await _targets(pipe, "yellow", "2024-01-04", held=held, **kw)
        assert out["book_rebalance_skipped"] is False
        assert _sum(weights, STOCKS + ETFS) == pytest.approx(0.5)
    # 重启进程后从状态文件恢复，结论不变
    fresh = make_offline_pipeline()
    fresh.load_runtime_state(pipe.export_runtime_state())
    _, again = await _targets(fresh, "yellow", "2024-01-04", held=held, **kw)
    assert again["book_rebalance_skipped"] is False


@pytest.mark.asyncio
async def test_held_stock_off_todays_list_still_counts_toward_sector_cap():
    pipe = make_offline_pipeline()
    etf = {"512480": 0.5, "512010": 0.5}
    await _targets(pipe, "green", "2024-01-02", signals=_signals(["600000"], {"600000": "SW2半导体"}), etf=etf)
    weights, _ = await _targets(
        pipe, "green", "2024-01-03", signals=_signals(["600001"]), held=_held({"600000": 0.1}), etf=etf
    )
    assert weights["600000"] > 0
    assert weights["512480"] == pytest.approx(0.1)  # 20% 减去半导体股票的 10%
    assert weights["512010"] == pytest.approx(0.2)


@pytest.mark.asyncio
async def test_close_stop_sells_and_keeps_selling_until_gone():
    pipe = make_offline_pipeline()
    bars = pd.DataFrame(
        {"trade_date": ["2024-01-02", "2024-01-03", "2024-01-04"],
         "low": [9.0, 9.1, 9.9], "close": [9.9, 9.15, 10.0]}
    )
    held = _held({"600000": 0.1})
    kw = {"held": held, "ohlcv_by_code": {"600000": bars}}
    day1, _ = await _targets(pipe, "green", "2024-01-02", **kw)
    assert "600000" in day1  # 盘中跌破 8% 但收盘收回
    day2, _ = await _targets(pipe, "green", "2024-01-03", **kw)
    assert "600000" not in day2  # 收盘跌破
    day3, _ = await _targets(pipe, "green", "2024-01-04", **kw)
    assert "600000" not in day3  # 跌停没卖掉，次日反弹也继续卖


def test_production_decides_every_day(strategy_params):
    assert int(strategy_params["backtest"]["rebalance_freq"]) == 1
    assert strategy_params["book_regime"]["yellow_risk_scale"] == 0.5
