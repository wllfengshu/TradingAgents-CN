"""预计算引擎：用 live_calc + 沪深300 真实行情跑一日全市场原始值。"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pandas as pd
import pytest

from zstock.factor_management.script.precompute_factors import (
    FactorPrecomputeService,
    _apply_resource_budget,
    _compute_day_sync,
    _error_handler,
    _is_stock_code,
    _resolve_worker_count,
    _sort_ohlcv_frame,
    _sort_ohlcv_item,
    compute_day_factor_raws,
)
from test.zstock.data_management.test.conftest import FakeDatabaseService

LIVE = Path(__file__).resolve().parent / "fixtures" / "live_calc_20240102.json"
HS300 = Path(__file__).resolve().parent / "fixtures" / "hs300_ohlcv.json"


def _live_payload():
    if not LIVE.is_file() or not HS300.is_file():
        pytest.skip("缺少 live_calc / hs300 夹具")
    with open(LIVE, encoding="utf-8") as f:
        live = json.load(f)
    with open(HS300, encoding="utf-8") as f:
        hs = json.load(f)
    members = live.get("members") or {}
    ohlcv = {c: pd.DataFrame(rows) for c, rows in (live.get("ohlcv") or {}).items()}
    flow = live.get("flow") or {}
    idx = pd.DataFrame(hs.get("rows") or [])
    if idx.empty or not members or not ohlcv:
        pytest.skip("夹具为空")
    return members, ohlcv, flow, idx


def test_worker_budget_and_sort_helpers(hs300_ohlcv, monkeypatch):
    monkeypatch.delenv("ZSTOCK_PRECOMPUTE_WORKERS", raising=False)
    monkeypatch.setenv("ZSTOCK_PRECOMPUTE_WORKERS", "not-int")
    n = _resolve_worker_count("ZSTOCK_PRECOMPUTE_WORKERS", 4, name="workers")
    assert n == 4
    monkeypatch.setenv("ZSTOCK_PRECOMPUTE_WORKERS", "2")
    assert _resolve_worker_count("ZSTOCK_PRECOMPUTE_WORKERS", 8, name="workers") >= 1
    compute, load, query = _apply_resource_budget(
        resource_fraction=0.25,
        compute_workers=1,
        load_workers=1,
        query_workers=1,
    )
    assert compute == 1 and load == 1 and query == 1
    compute2, _, _ = _apply_resource_budget(
        resource_fraction=0.9,
        compute_workers=None,
        load_workers=None,
        query_workers=None,
    )
    assert compute2 >= 1
    empty = pd.DataFrame()
    code, df = _sort_ohlcv_frame("399300", empty)
    assert code == "399300" and df.empty
    no_date = pd.DataFrame({"close": [1.0]})
    _, df2 = _sort_ohlcv_frame("399300", no_date)
    assert "close" in df2.columns
    _, sorted_df = _sort_ohlcv_item(("399300", hs300_ohlcv.copy()))
    assert list(sorted_df["trade_date"]) == sorted(sorted_df["trade_date"].astype(str))
    with _error_handler("ut", critical=False):
        raise RuntimeError("non-critical")
    with pytest.raises(RuntimeError):
        with _error_handler("ut", critical=True):
            raise RuntimeError("critical")
    assert _is_stock_code("600000")
    assert not _is_stock_code("")
    assert not _is_stock_code("399300")
    assert not _is_stock_code(None)


def test_compute_day_raws_defaults_to_full_universe(hs300_ohlcv):
    raw = compute_day_factor_raws(
        trade_date="2024-01-02",
        all_stocks=["399300"],
        stock_infos={},
        stock_ohlcv={},
        stock_flow_recent={},
        sectors=[],
        sector_stocks={},
        index_ohlcv={"399300": hs300_ohlcv},
        assume_sorted=False,
    )
    assert raw["trade_date"] == "2024-01-02"
    assert raw["market_raw"]
    assert "all_candidates" not in raw


def test_layers_independent_on_live_calc():
    """M4 覆盖宇宙内全部有行情个股，不依赖 M3 是否产出。"""
    members, ohlcv, flow, idx = _live_payload()
    compute_universe = {c for codes in members.values() for c in codes if c in ohlcv}
    compute_sectors = [{"sector_code": k, "sector_name": k} for k in members]
    infos = {
        c: {"code": c, "name": c, "is_mainboard": True, "is_st": False}
        for c in ohlcv
    }
    raw = compute_day_factor_raws(
        trade_date="2024-01-02",
        all_stocks=list(ohlcv),
        stock_infos=infos,
        stock_ohlcv=ohlcv,
        stock_flow_recent=flow,
        sectors=compute_sectors,
        sector_stocks=members,
        index_ohlcv={"399300": idx},
        assume_sorted=False,
        compute_sectors=compute_sectors,
        compute_universe=compute_universe,
        quiet=True,
    )
    assert raw["trade_date"] == "2024-01-02"
    assert raw["market_raw"]
    assert raw["sector_raw"]
    assert raw["dragon_raw_by_sector"]
    assert raw["force_raw"]
    assert raw["stock_last_close"]
    force_codes = {r["code"] for r in raw["force_raw"]}
    assert force_codes == compute_universe


@pytest.mark.asyncio
async def test_slice_and_store_with_live_preload():
    members, ohlcv, flow, idx = _live_payload()
    dates_index = {
        c: sorted(df["trade_date"].astype(str).tolist()) for c, df in ohlcv.items()
    }
    flow_dates = {
        c: sorted(str(d.get("trade_date")) for d in rows) for c, rows in flow.items()
    }
    idx_dates = sorted(idx["trade_date"].astype(str).tolist())
    preload = {
        "flow_days": 5,
        "stock_ohlcv_full": ohlcv,
        "ohlcv_dates_index": dates_index,
        "index_ohlcv_full": {"399300": idx},
        "index_dates_index": {"399300": idx_dates},
        "stock_flow_full": flow,
        "flow_dates_index": flow_dates,
        "stock_lhb_full": {},
        "lhb_dates_index": {},
        "sector_ohlcv_full": {},
        "sector_dates_index": {},
        "all_stocks": list(ohlcv),
        "stock_infos": {c: {"code": c, "name": c} for c in ohlcv},
        "sectors": [{"sector_code": k} for k in members],
        "sector_stocks": members,
        "index_name": "沪深 300",
        "compute_sectors": [{"sector_code": k} for k in members],
        "compute_universe": set(ohlcv),
    }
    sliced = FactorPrecomputeService.slice_preloaded_data(preload, "2024-01-02", 90)
    assert sliced["trade_date"] == "2024-01-02"
    assert sliced["index_ohlcv"]
    assert sliced["stock_ohlcv"]

    raw = compute_day_factor_raws(
        **sliced,
        assume_sorted=True,
        compute_sectors=preload["compute_sectors"],
        compute_universe=preload["compute_universe"],
        quiet=True,
    )
    svc = FactorPrecomputeService.__new__(FactorPrecomputeService)
    svc.query_service = FakeDatabaseService({})
    counts = await svc._store_all("2024-01-02", raw, preload["stock_infos"])
    assert counts["market"] == 1
    assert counts["sector"] >= 1
    assert counts["dragon"] >= 1
    assert counts["force"] >= 1
    empty = await svc._store_all("2024-01-02", {}, {})
    assert empty == {"market": 0, "sector": 0, "dragon": 0, "force": 0}


def test_compute_day_sync_on_live_slice():
    members, ohlcv, flow, idx = _live_payload()
    dates_index = {
        c: sorted(df["trade_date"].astype(str).tolist()) for c, df in ohlcv.items()
    }
    flow_dates = {
        c: sorted(str(d.get("trade_date")) for d in rows) for c, rows in flow.items()
    }
    preload = {
        "flow_days": 5,
        "stock_ohlcv_full": ohlcv,
        "ohlcv_dates_index": dates_index,
        "index_ohlcv_full": {"399300": idx},
        "index_dates_index": {"399300": sorted(idx["trade_date"].astype(str).tolist())},
        "stock_flow_full": flow,
        "flow_dates_index": flow_dates,
        "stock_lhb_full": {},
        "lhb_dates_index": {},
        "sector_ohlcv_full": {},
        "sector_dates_index": {},
        "all_stocks": list(ohlcv),
        "stock_infos": {c: {"code": c, "name": c} for c in ohlcv},
        "sectors": [{"sector_code": k} for k in members],
        "sector_stocks": members,
        "index_name": "沪深 300",
        "compute_sectors": [{"sector_code": k} for k in members],
        "compute_universe": set(ohlcv),
    }
    raw = _compute_day_sync(preload, "2024-01-02", 90, quiet=True)
    assert raw["market_raw"] and raw["sector_raw"]


@pytest.mark.asyncio
async def test_fundamental_for_date_paths():
    svc = FactorPrecomputeService.__new__(FactorPrecomputeService)
    svc._load_fundamentals = False
    assert await svc._fundamental_for_date("2024-01-02") is None
    svc._load_fundamentals = True

    class QS:
        async def get_fundamental_asof(self, td):
            return {"600000": {"bps": 1.0}}

    svc.query_service = QS()
    assert await svc._fundamental_for_date("2024-01-02")

    class BadQS:
        async def get_fundamental_asof(self, td):
            raise RuntimeError("boom")

    svc.query_service = BadQS()
    assert await svc._fundamental_for_date("2024-01-02") is None


@pytest.mark.asyncio
async def test_store_force_drops_score_fields():
    from zstock.data_management.query_service import COL_FACTOR_FORCE

    svc = FactorPrecomputeService.__new__(FactorPrecomputeService)
    svc.query_service = FakeDatabaseService({COL_FACTOR_FORCE: []})
    n = await svc._store_force(
        "2024-01-02",
        {
            "force_raw": [
                {
                    "code": "601921",
                    "sector_code": "SW2出版",
                    "fcoop1_main_net_ratio": 0.12,
                    "final_score": 99.0,
                    "force_composite_score": 80.0,
                    "dragon_score": 70.0,
                }
            ]
        },
        {"601921": {"name": "x"}},
    )
    assert n == 1
    stored = svc.query_service.db[COL_FACTOR_FORCE].docs[0]
    assert stored["fcoop1_main_net_ratio"] == 0.12
    assert "final_score" not in stored
    assert "force_composite_score" not in stored
    assert "dragon_score" not in stored


def test_slice_preloaded_data_sector_ohlcv_matches_index_window():
    """2026-12-14 修复：sector_ohlcv 的切片窗口之前用裸 lookback_days（生产
    默认120日历日≈82交易日），和 index_ohlcv 用的 max(lookback_days,400)
    不一致——f41_sector_turnover_crowding 自称252日滚动分位数，但从未真的
    拿到超过约82天的历史，min(window,60)一过60天就出值，统计含义和文档
    不符。这里验证 sector_ohlcv 现在和 index_ohlcv 用同一套窗口保护：
    即使 lookback_days=90（远小于400），只要 sector_ohlcv_full 里确实有
    超过400天的历史，切出来的 sector_ohlcv 也应该覆盖接近400天，不会被
    裁到只剩90天。"""
    import pandas as pd

    dates = pd.bdate_range("2023-01-02", periods=500).strftime("%Y-%m-%d").tolist()
    td = dates[-1]

    def _mk(seed: float) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "trade_date": dates,
                "close": [100.0 + seed + i * 0.01 for i in range(len(dates))],
                "amount": [1_000_000.0 + seed * 1000 for _ in dates],
            }
        )

    sector_a = _mk(1.0)
    sector_b = _mk(2.0)
    preload = {
        "flow_days": 5,
        "stock_ohlcv_full": {},
        "ohlcv_dates_index": {},
        "index_ohlcv_full": {"399300": _mk(0.0)},
        "index_dates_index": {"399300": dates},
        "stock_flow_full": {},
        "flow_dates_index": {},
        "stock_lhb_full": {},
        "lhb_dates_index": {},
        "sector_ohlcv_full": {"SECA": sector_a, "SECB": sector_b},
        "sector_dates_index": {"SECA": dates, "SECB": dates},
        "all_stocks": [],
        "stock_infos": {},
        "sectors": [{"sector_code": "SECA"}, {"sector_code": "SECB"}],
        "sector_stocks": {},
        "index_name": "沪深 300",
    }
    sliced = FactorPrecomputeService.slice_preloaded_data(preload, td, 90)

    # 修复前：len(sliced["sector_ohlcv"]["SECA"]) 会接近 90 天（lookback_days
    # 本身）；修复后应该接近 400+ 天，和 index_ohlcv 的窗口长度同一量级。
    sector_len = len(sliced["sector_ohlcv"]["SECA"])
    index_len = len(sliced["index_ohlcv"]["399300"])
    # 400 是日历日，样本数据用的是工作日（pd.bdate_range），400 日历日里大约
    # 只有 400*5/7≈286 个工作日——仍然远超 lookback_days=90（约64个工作日），
    # 足以证明窗口确实放宽到了 max(lookback_days,400) 这一档，不是还停在
    # lookback_days 本身。
    assert sector_len > 200, f"sector_ohlcv 只有 {sector_len} 天，仍然被裁到 lookback_days 附近"
    assert sector_len == index_len, "sector_ohlcv 和 index_ohlcv 现在应该用同一套窗口保护"

    # f41 现在能看到接近全部 500 天历史（> window=252），不会因为样本不足
    # 落回 nan——这是本次修复要解决的真正问题：之前 82 天历史下，分位数
    # 統計口径和"252日滚动分位"的文档描述不符。
    from zstock.factor_management.factors_sector import SectorFactors

    f41 = SectorFactors.f41_sector_turnover_crowding(sliced["sector_ohlcv"])
    assert not pd.isna(f41["SECA"])
    assert not pd.isna(f41["SECB"])


@pytest.mark.asyncio
async def test_store_sector_missing_f22_f23_f24_f28_fall_back_to_nan():
    """2026-12-14 修复：f22/f23/f24/f28 这4个字段原来缺值（当天算失败，
    sector_raw 里对应字典没有这个板块的 key）时落 0.0/0，和同一份文档里
    其它字段（f21/f25/f26/f27/f29/f30/f41）统一落 nan 不一致——下游
    minmax_normalize 会正确跳过 nan，但不会跳过"真实的0"，负极性字段
    （f23/f24）的0值minmax反转后会被冲到接近满分，等于算失败的板块被
    优先选中。这里验证缺值现在统一落 nan。"""
    from zstock.data_management.query_service import COL_FACTOR_SECTOR

    svc = FactorPrecomputeService.__new__(FactorPrecomputeService)
    svc.query_service = FakeDatabaseService({COL_FACTOR_SECTOR: []})
    sector_raw = {
        "sector_names": {"SECA": "测试板块A"},
        # SECA 只有 f21，f22/f23/f24/f28 这天全部算失败（字典里没有这个key）
        "f21_rps": {"SECA": 55.0},
    }
    n = await svc._store_sector("2024-01-02", {"sector_raw": sector_raw})
    assert n == 1
    stored = svc.query_service.db[COL_FACTOR_SECTOR].docs[0]
    assert math.isnan(stored["f22_main_flow"])
    assert math.isnan(stored["f23_limit_up_density"])
    assert math.isnan(stored["f24_max_consecutive"])
    assert math.isnan(stored["f28_consistency"])
    # 顺带确认其它字段依然是 nan（没有被这次改动意外改成别的值）。
    assert math.isnan(stored["f27_new_high_ratio"])
    assert math.isnan(stored["f41_sector_turnover_crowding"])
