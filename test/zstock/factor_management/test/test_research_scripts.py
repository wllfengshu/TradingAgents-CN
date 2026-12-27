"""研究脚本离线 UT：ETF 轮动 IC、ΔROE(同比) IC、f41 拥挤度补算。

全部用假 query_service / 假 db 驱动，不连 Mongo、不落盘真实数据。
"""

from __future__ import annotations

import asyncio
import json
import math
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from zstock.factor_management.script import (
    backfill_f41_crowding as bf,
    research_etf_rotation_ic as etf_ic,
    research_roe_yoy_ic as roe_ic,
)


# ---------------------------------------------------------------- ETF 轮动 IC


@pytest.mark.parametrize(
    "series,i,window,expected",
    [
        ([1.0, 2.0, 3.0], 2, 2, 1.0),
        ([1.0, 3.0, 2.0], 2, 2, 0.5),
        ([1.0, 1.0, 1.0], 2, 2, 0.0),
        ([1.0, 2.0, 3.0], 1, 2, None),
        ([1.0, 2.0, 0.0], 2, 2, None),
        ([1.0, None, 3.0], 2, 2, None),
    ],
)
def test_etf_trend_consistency(series, i, window, expected):
    assert etf_ic._trend_consistency(series, i, window) == expected


@pytest.mark.asyncio
async def test_etf_load_all_closes_skips_bad_frames(monkeypatch):
    from zstock.data_management import query_service as qs_mod

    good = pd.DataFrame({
        "trade_date": ["2026-01-02", "2026-01-01"],
        "close": [11.0, 10.0],
        "bad": ["x", "y"],
    })
    bad_df = pd.DataFrame({"other": [1, 2]})
    frames = {
        etf_ic.INDEX_CODE: good,
        etf_ic.INDUSTRY_ETFS[0]: pd.DataFrame({"trade_date": ["2026-01-01"], "close": ["bad"]}),
        "EMPTY": bad_df,
        "NONE": None,
    }

    class _QS:
        async def get_ohlcv_batch(self, codes, start, end, period="daily"):
            return frames

    monkeypatch.setattr(qs_mod, "get_data_query_service", lambda: _QS())
    closes, dates = await etf_ic._load_all_closes("2026-01-01", "2026-01-02")
    assert closes == {etf_ic.INDEX_CODE[-6:]: [10.0, 11.0]} or len(closes) == 1
    assert any(len(v) == 2 for v in dates.values())


def test_etf_build_panel_rows_and_ic():
    from zstock.common.book_codes import INDUSTRY_ETFS

    n = 160
    code = INDUSTRY_ETFS[0]
    series = [100.0 + i * 0.5 for i in range(n)]
    dates = [f"2026-{(i // 22) + 1:02d}-{(i % 22) + 1:02d}" for i in range(n)]
    panel = etf_ic._build_panel_rows({code: series, etf_ic.INDEX_CODE: series}, {code: dates}, etf_ic.INDEX_CODE, 10)
    assert not panel.empty
    assert {"etf_mom", "mom_vol_adj", "trend_consistency", "fwd_ret"} <= set(panel.columns)
    assert etf_ic._build_panel_rows({}, {}, etf_ic.INDEX_CODE, 10).empty

    empty_ic = etf_ic._panel_ic(pd.DataFrame({"factor": [1.0], "fwd_ret": [0.1]}), "factor")
    assert np.isnan(empty_ic["pooled_rank_ic"])

    synthetic = pd.DataFrame({
        "date": ["d1"] * 20 + ["d2"] * 20,
        "factor": list(range(20)) + list(range(20)),
        "fwd_ret": [float(x) for x in range(20)] + [float(19 - x) for x in range(20)],
    })
    ic = etf_ic._panel_ic(synthetic, "factor")
    assert ic["n"] == 40
    assert ic["daily_ic_days"] == 2
    assert ic["pooled_rank_ic"] == pytest.approx(0.0, abs=1e-9)


@pytest.mark.asyncio
async def test_etf_async_main_runs_with_synthetic_panel(monkeypatch, capsys):
    import zstock.common.logging_setup as ls
    from zstock.common.utils import db_utils

    async def _noop():
        return None

    monkeypatch.setattr(ls, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(db_utils, "init_zstock_database", _noop)
    monkeypatch.setattr(db_utils, "close_zstock_database", _noop)
    monkeypatch.setattr(etf_ic, "_load_all_closes", lambda *a: asyncio.sleep(0, result=({}, {})))

    assert await etf_ic.async_main() == 0
    assert "ETF 轮动候选因子" in capsys.readouterr().out


# ---------------------------------------------------------------- ΔROE IC


def test_compute_roe_yoy_by_code_filters_and_pairs_yoy():
    docs = [
        {"code": "600000", "ann_date": "2023-04-01", "roe": 10.0},
        {"code": "600000", "ann_date": "2024-04-01", "roe": 12.5},
        {"code": "600000", "ann_date": "2024-08-30", "roe": "bad"},
        {"code": "600000", "ann_date": "2024-10-01", "roe": None},
        {"code": "", "ann_date": "2024-04-01", "roe": 1.0},
        {"code": "000001", "ann_date": "2024-04-01", "roe": float("nan")},
    ]
    out = roe_ic._compute_roe_yoy_by_code(docs)
    assert len(out) == 1
    assert out.iloc[0]["code"] == "600000"
    assert out.iloc[0]["roe_yoy"] == pytest.approx(2.5)
    assert roe_ic._compute_roe_yoy_by_code([]).empty


def test_build_daily_panel_ffill_only_after_announcement():
    yoy = pd.DataFrame([
        {"code": "600000", "ann_date": "2024-04-01", "roe_yoy": 2.5},
        {"code": "600000", "ann_date": "2025-04-01", "roe_yoy": 3.0},
    ])
    days = ["2024-03-29", "2024-04-01", "2024-04-02", "2025-03-31", "2025-04-01"]
    panel = roe_ic._build_daily_panel(yoy, days)
    assert np.isnan(panel.loc["2024-03-29", "600000"])
    assert panel.loc["2024-04-01", "600000"] == pytest.approx(2.5)
    assert panel.loc["2024-04-02", "600000"] == pytest.approx(2.5)
    assert panel.loc["2025-03-31", "600000"] == pytest.approx(2.5)
    assert panel.loc["2025-04-01", "600000"] == pytest.approx(3.0)
    assert roe_ic._build_daily_panel(pd.DataFrame(), days).shape == (len(days), 0)


def _roe_fake_db(stock_info=None, ohlcv=None):
    rows = stock_info if stock_info is not None else []

    async def _get_all_stocks():
        return rows, None

    async def _get_ohlcv_batch(codes, start, end, **kwargs):
        return ohlcv or {}

    return SimpleNamespace(get_all_stocks=_get_all_stocks, get_ohlcv_batch=_get_ohlcv_batch)


@pytest.mark.asyncio
async def test_roe_run_year_early_exits(monkeypatch):
    from test.store_fakes import FakeMarketStore

    class _FE:
        pass

    market = FakeMarketStore().install(monkeypatch)
    assert (await roe_ic._run_year(2024, _roe_fake_db(), _FE)).empty is True

    # 有 ΔROE 记录，但有效主板股票为空 → 过滤后无标的 → 早退
    for i in range(35):
        market.pershare_rows_data.extend([
            {"code": f"6000{i:02d}", "ann_date": "2024-04-01", "roe": 12.0},
            {"code": f"6000{i:02d}", "ann_date": "2023-04-01", "roe": 10.0},
        ])
    assert (await roe_ic._run_year(2024, _roe_fake_db(stock_info=[]), _FE)).empty is True

    # 有效股票数不足 30 → 跳过
    stock_info = [{"code": "600000", "is_st": False, "is_mainboard": True}]
    assert (await roe_ic._run_year(2024, _roe_fake_db(stock_info=stock_info), _FE)).empty is True


@pytest.mark.asyncio
async def test_roe_async_main_prints_empty_results(monkeypatch, capsys):
    from test.store_fakes import FakeMarketStore
    from zstock.common.utils import db_utils
    from zstock.data_management import query_service as qs_mod

    async def _noop():
        return None

    monkeypatch.setattr(roe_ic, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(db_utils, "init_zstock_database", _noop)
    monkeypatch.setattr(db_utils, "close_zstock_database", _noop)
    monkeypatch.setattr(qs_mod, "get_data_query_service", lambda: _roe_fake_db())
    FakeMarketStore().install(monkeypatch)
    assert await roe_ic.async_main() == 0
    assert "无结果（数据不足）" in capsys.readouterr().out


# ---------------------------------------------------------------- f41 补算


@pytest.mark.asyncio
async def test_f41_build_sector_amount_panel():
    class _QS:
        async def get_ohlcv_batch(self, codes, start, end, period="daily"):
            return {
                "600000": pd.DataFrame({
                    "trade_date": ["2023-01-03", "2023-01-04"],
                    "amount": [100.0, "bad"],
                }),
                "600001": pd.DataFrame({
                    "trade_date": ["2023-01-03", "2023-01-04"],
                    "amount": [50.0, 80.0],
                }),
                "BAD": pd.DataFrame({"trade_date": ["2023-01-03"]}),
                "EMPTY": pd.DataFrame(),
            }

    panel = await bf._build_sector_amount_panel(_QS(), {"SW2": ["600000", "600001", "MISSING"], "NONE": ["EMPTY"]}, "2023-01-01", "2023-01-05")
    assert list(panel.columns) == ["SW2"]
    assert panel.loc[pd.Timestamp("2023-01-03"), "SW2"] == pytest.approx(150.0)
    assert panel.loc[pd.Timestamp("2023-01-04"), "SW2"] == pytest.approx(80.0)


def test_f41_market_sector_ohlcv_asof():
    panel = pd.DataFrame(
        {"SW2": [10.0, 20.0, np.nan]},
        index=pd.to_datetime(["2023-01-03", "2023-01-04", "2023-01-05"]),
    )
    out = bf._market_sector_ohlcv_asof(panel, pd.Timestamp("2023-01-04"))
    assert list(out["SW2"]["amount"]) == [10.0, 20.0]
    assert list(out["SW2"]["trade_date"]) == list(pd.to_datetime(["2023-01-03", "2023-01-04"]))


class _F41QS:
    async def get_sector_list(self):
        return [{"sector_code": "SW2", "stocks": ["600000", ""]}, {"sector_code": ""}], None

    async def get_ohlcv_batch(self, codes, start, end, period="daily"):
        dates = pd.date_range("2022-01-01", "2023-01-03", freq="D")
        return {"600000": pd.DataFrame({"trade_date": dates, "amount": np.arange(len(dates), dtype=float) + 1.0})}


@pytest.mark.asyncio
async def test_f41_verify_against_real_value(monkeypatch):
    import zstock.factor_management.factors_sector as fs
    from zstock.data_management.stores import factor_store

    monkeypatch.setattr(fs.SectorFactors, "f41_sector_turnover_crowding", lambda data, window=252: {"SW2": 0.5})
    day = "2026-12-16"

    def _install(rows):
        async def _sector_rows(trade_date):
            return list(rows)

        monkeypatch.setattr(factor_store, "factor_sector_rows", _sector_rows)

    # 早于口径修复日直接拒绝（旧库值是 ~82 交易日窗口，不能当基准）
    assert await bf.verify_against_real_value(_F41QS(), "2023-01-03") is False

    _install([])
    assert await bf.verify_against_real_value(_F41QS(), day) is False

    _install([{"sector_code": "SW2", "f41_sector_turnover_crowding": 0.5}])
    assert await bf.verify_against_real_value(_F41QS(), day) is True

    _install([{"sector_code": "SW2", "f41_sector_turnover_crowding": 0.9}])
    assert await bf.verify_against_real_value(_F41QS(), day) is False

    _install([{"sector_code": "SW2", "f41_sector_turnover_crowding": None}])
    assert await bf.verify_against_real_value(_F41QS(), day) is False


@pytest.mark.asyncio
async def test_f41_backfill_range_writes_updates(monkeypatch):
    import zstock.factor_management.factors_sector as fs
    from zstock.data_management.stores import factor_store

    monkeypatch.setattr(
        fs.SectorFactors, "f41_sector_turnover_crowding", lambda data, window=252: {"SW2": float("nan")}
    )
    calls = []

    async def _factor_trade_dates(table, start, end):
        assert table == "factor_sector"
        return ["2023-01-03"]

    async def _set_field(td, field, values):
        calls.append((td, field, dict(values)))
        return len(values)

    monkeypatch.setattr(factor_store, "factor_trade_dates", _factor_trade_dates)
    monkeypatch.setattr(factor_store, "set_factor_sector_field", _set_field)

    await bf.backfill_range(_F41QS(), "2023-01-01", "2023-01-05")
    assert len(calls) == 1
    td, field, values = calls[0]
    assert td == "2023-01-03"
    assert field == "f41_sector_turnover_crowding"
    assert set(values) == {"SW2"}
    assert math.isnan(values["SW2"])


@pytest.mark.asyncio
async def test_f41_async_main_verify_and_backfill(monkeypatch):
    from zstock.common.utils import db_utils
    from zstock.data_management import query_service as qs_mod
    from zstock.data_management.stores import factor_store

    async def _noop():
        return None

    monkeypatch.setattr(bf, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(db_utils, "init_zstock_database", _noop)
    monkeypatch.setattr(db_utils, "close_zstock_database", _noop)
    monkeypatch.setattr(qs_mod, "get_data_query_service", lambda: _F41QS())

    async def _trade_dates(table, start, end):
        return ["2026-12-16"]

    monkeypatch.setattr(factor_store, "factor_trade_dates", _trade_dates)
    monkeypatch.setattr(bf, "verify_against_real_value", lambda *a: asyncio.sleep(0, result=True))
    monkeypatch.setattr(bf, "backfill_range", lambda *a: asyncio.sleep(0, result=None))
    monkeypatch.setattr("sys.argv", ["backfill_f41_crowding", "--verify-only"])

    assert await bf.async_main() == 0
    monkeypatch.setattr("sys.argv", ["backfill_f41_crowding"])
    assert await bf.async_main() == 0
