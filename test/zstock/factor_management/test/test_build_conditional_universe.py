"""条件宇宙构造与因子评测脚本的离线 UT。"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime

import pytest

from zstock.factor_management.script import build_conditional_universe_and_eval as bc


def test_weighted_minmax_combine_positive_and_negative():
    values = {
        "a": {"S1": 10.0, "S2": 20.0},
        "b": {"S1": 1.0, "S2": 0.0},
        "missing": {},
    }
    configs = [
        {"field": "a", "weight": 0.5, "polarity": "positive"},
        {"field": "b", "weight": 0.5, "polarity": "negative"},
        {"field": "missing", "weight": 0.2},
        {"field": "", "weight": 0.1},
    ]
    out = bc._weighted_minmax_combine(values, configs)
    assert set(out) == {"S1", "S2"}
    assert out["S1"] == pytest.approx(0.0)
    assert out["S2"] == pytest.approx(100.0)
    assert bc._weighted_minmax_combine({}, configs) == {}
    assert bc._weighted_minmax_combine(values, [{"field": "a", "weight": 0.0}]) == {
        "S1": 50.0, "S2": 50.0
    }


def test_score_top_sectors_ranks_and_handles_bad_values():
    docs = [
        {"sector_code": "S1", "f21_rps": 10.0, "f28_consistency": 1.0, "f30_sector_concentration": 5.0},
        {"sector_code": "S2", "f21_rps_20d": 20.0, "f28_consistency": 0.5, "f30_sector_concentration": "bad"},
        {"sector_code": "S3", "f21_rps_20d": float("nan"), "f28_consistency": None},
        {"sector_code": "", "f21_rps_20d": 99.0},
    ]
    top = bc._score_top_sectors(docs, 2)
    assert len(top) == 2
    assert top[0] == "S2"  # 动量更高、拥挤度缺失
    assert bc._score_top_sectors([], 3) == []
    assert bc._score_top_sectors([{"sector_code": "S1"}], 3) == []


def test_apply_main_board_nonst_filters_listing_and_delisting():
    info = {
        "600000": {"name": "浦发银行", "list_date": "19991110", "delist_date": None, "is_st": False},
        "600001": {"name": "旧股票", "list_date": "19990101", "delist_date": "20240101", "is_st": False},
        "600002": {"name": "新股票", "list_date": "20270101", "delist_date": None, "is_st": False},
        "300750": {"name": "宁德时代", "list_date": "20180611", "delist_date": None, "is_st": False},
        "600003": {"name": "ST测试", "list_date": "20100101", "delist_date": None, "is_st": True},
        "600004": {"name": "坏日期", "list_date": "bad", "delist_date": "bad", "is_st": False},
    }
    codes = list(info)
    out = bc._apply_main_board_nonst(codes, info, "2025-01-01")
    assert "600000" in out
    assert "600001" not in out  # 已退市
    assert "600002" not in out  # 尚未上市
    assert "300750" not in out  # 非主板
    assert "600003" in out  # 历史日期不做 ST 文本过滤
    assert "600004" not in out  # 非法日期字符串按字典序晚于 ref，被上市日过滤

    today = datetime.now().strftime("%Y-%m-%d")
    live_out = bc._apply_main_board_nonst(["600003", "600000"], info, today)
    assert "600003" not in live_out  # live 模式过滤 ST
    assert "600000" in live_out
    assert bc._apply_main_board_nonst(["600000"], {}, "") == {"600000"}


@pytest.mark.asyncio
async def test_fetch_stock_info_map_skips_missing_code(monkeypatch):
    from test.store_fakes import FakeMarketStore

    market = FakeMarketStore()
    market.stock_info_rows.extend([
        {"code": "600000", "name": "A"},
        {"name": "NO_CODE"},
    ])
    market.install(monkeypatch)
    assert await bc._fetch_stock_info_map() == {"600000": {"code": "600000", "name": "A"}}


@pytest.mark.asyncio
async def test_build_universe_by_date_skips_empty_days(monkeypatch):
    from test.store_fakes import FakeFactorStore, FakeMarketStore
    from zstock.data_management.stores import factor_store

    market = FakeMarketStore()
    market.stock_info_rows.extend([
        {"code": "600000", "name": "浦发银行", "list_date": "19991110"},
    ])
    market.install(monkeypatch)

    factor = FakeFactorStore()
    factor.factor_sectors.extend([
        {"trade_date": "2025-01-02", "sector_code": "S1", "f21_rps_20d": 10.0,
         "f28_consistency": 1.0, "f30_sector_concentration": 1.0},
        {"trade_date": "2025-01-02", "sector_code": "S2", "f21_rps_20d": 1.0,
         "f28_consistency": 0.0, "f30_sector_concentration": 5.0},
        {"trade_date": "2025-01-03"},  # 空板块文档
    ])
    factor.factor_dragons.extend([
        {"trade_date": "2025-01-02", "sector_code": "S1", "code": "600000"},
        {"trade_date": "2025-01-02", "sector_code": "S1", "code": "300750"},
    ])
    factor.install(monkeypatch)

    async def _factor_trade_dates(kind, start, end):
        assert kind == "factor_sector"
        return ["2025-01-02", "2025-01-03"]

    monkeypatch.setattr(factor_store, "factor_trade_dates", _factor_trade_dates)
    out = await bc.build_universe_by_date("2025-01-01", "2025-01-31", top_n=1)
    assert out == {"2025-01-02": {"600000"}}


@pytest.mark.asyncio
async def test_main_async_guards_empty_universe_and_forwards_args(monkeypatch):
    from zstock.data_management.db import connection as db_conn
    from zstock.factor_management.script import factor_evaluation as fe

    lifecycle = []
    monkeypatch.setattr(db_conn, "init_storage", lambda: lifecycle.append("init"))
    monkeypatch.setattr(db_conn, "close_storage", lambda: lifecycle.append("close"))
    monkeypatch.setattr(bc, "build_universe_by_date", lambda *a, **k: asyncio.sleep(0, result={}))
    args = argparse.Namespace(
        start="2025-01-01", end="2025-12-31", top_n=3, years="2025,2026",
        period=5, quantiles=5, invert=True, output="out", layer="dragon", field=None,
        workers=None, year_parallel=2,
    )
    assert await bc._main_async(args) == 1
    assert lifecycle == ["init", "close"]

    monkeypatch.setattr(
        bc, "build_universe_by_date",
        lambda *a, **k: asyncio.sleep(0, result={"2025-01-02": {"600000"}}),
    )
    captured = {}

    async def _run_batch(years, **kwargs):
        captured.update(years=years, **kwargs)

    monkeypatch.setattr(fe.FactorEvaluation, "run_batch_years", _run_batch)
    assert await bc._main_async(args) == 0
    assert captured["years"] == [2025, 2026]
    assert captured["universe_by_date"] == {"2025-01-02": {"600000"}}
    assert captured["decay_max"] == 0
    assert lifecycle == ["init", "close", "init", "close"]


def test_main_parses_args(monkeypatch):
    captured = {}

    async def _fake_main(args):
        captured.update(vars(args))
        return 0

    monkeypatch.setattr(bc, "_main_async", _fake_main)
    assert bc.main(["--start", "2025-01-01", "--end", "2025-06-30", "--top-n", "2", "--no-invert"]) == 0
    assert captured["top_n"] == 2
    assert captured["invert"] is False
    assert captured["layer"] == "dragon"
