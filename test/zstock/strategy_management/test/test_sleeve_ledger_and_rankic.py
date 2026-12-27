"""分腿记账与现用因子 RankIC 研究脚本的离线 UT。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from zstock.strategy_management.script import rankic_live_fields as rlf
from zstock.strategy_management.script import sleeve_ledger as sl


# ---------------------------------------------------------------- sleeve_ledger


def _trades():
    return pd.DataFrame({
        "trade_date": ["2024-01-02", "2024-01-03", "2024-01-04"],
        "stock_day_ret": [0.01, -0.005, 0.002],
        "stock_cost_pct": [0.001, 0.0, 0.001],
        "stock_turnover": [0.5, 0.0, 0.2],
        "etf_day_ret": [0.002, 0.001, 0.0],
        "etf_cost_pct": [0.0, 0.0, 0.0002],
        "etf_turnover": [0.0, 0.0, 0.1],
        "lowvol_day_ret": [-0.001, 0.001, 0.0005],
        "lowvol_cost_pct": [0.0, 0.0, 0.0],
        "lowvol_turnover": [0.0, 0.0, 0.0],
    })


def test_sleeve_curve_compounds_net_returns():
    curve = sl._sleeve_curve(_trades(), "stock")
    assert curve["equity_curve"].iloc[0] == pytest.approx(1.009)
    assert curve["daily_returns"].iloc[1] == pytest.approx(-0.005)
    assert curve["gross_returns"].iloc[0] == pytest.approx(0.01)
    assert curve["turnover"] == [0.5, 0.0, 0.2]
    assert curve["rebalance_count"] == 2
    assert curve["drawdown_curve"].iloc[0] == 0.0
    assert curve["drawdown_curve"].iloc[-1] <= 0.0


def test_avg_sleeve_weights_empty_and_populated():
    assert sl._avg_sleeve_weights([]) == {"stock": 0.0, "etf": 0.0, "lowvol": 0.0}
    log = [
        {"holdings": [{"code": "600000", "weight": 0.4}, {"code": "512480", "weight": 0.2}, {"code": "511090", "weight": 0.4}]},
        {"holdings": [{"code": "600000", "weight": 0.6}, {"code": "511090", "weight": 0.4}]},
    ]
    weights = sl._avg_sleeve_weights(log)
    assert weights["stock"] == pytest.approx(0.5)
    assert weights["etf"] == pytest.approx(0.1)
    assert weights["lowvol"] == pytest.approx(0.4)


@pytest.mark.asyncio
async def test_run_writes_ledger_and_trades(tmp_path, monkeypatch):
    import zstock.common.utils.db_utils as db_utils
    import zstock.strategy_management.script.backtester as bt_mod

    async def _noop():
        return None

    trades = _trades()
    result = SimpleNamespace(
        trades=trades.to_dict(orient="records"),
        holdings_log=[{"holdings": [{"code": "600000", "weight": 0.8}, {"code": "511090", "weight": 0.2}]}],
        metrics={"total_return": 0.01, "sharpe": 0.5},
    )

    class _FakeBT:
        def __init__(self, fee_rate=None, etf_fee_rate=None, initial_capital=None):
            self.fee_rate = fee_rate if fee_rate is not None else 0.0003
            self.etf_fee_rate = etf_fee_rate if etf_fee_rate is not None else 0.0001

        async def run_real_data(self, **kwargs):
            return result

        @staticmethod
        def _compute_metrics(equity, daily, gross, turnover, costs, count, dd):
            return {"total_return": float(equity.iloc[-1] - 1.0), "sharpe": 0.7}

    monkeypatch.setattr(db_utils, "init_zstock_database", _noop)
    monkeypatch.setattr(db_utils, "close_zstock_database", _noop)
    monkeypatch.setattr(bt_mod, "Backtester", _FakeBT)
    monkeypatch.setattr(sl, "OUT_ROOT", tmp_path)

    out = await sl.run("2024-01-02", "2024-01-04", precomputed=True, fee_rate=None, etf_fee_rate=None,
                       rebalance_freq=10, label="ut_case")
    assert out == tmp_path / "ut_case"
    assert (out / "sleeve_ledger.csv").is_file()
    assert (out / "trades_with_sleeves.csv").is_file()
    md = (out / "sleeve_ledger.md").read_text(encoding="utf-8")
    assert "分腿记账：2024-01-02 ~ 2024-01-04" in md
    assert "行业ETF" in md and "合成" in md


@pytest.mark.asyncio
async def test_run_rejects_missing_sleeve_columns(tmp_path, monkeypatch):
    import zstock.common.utils.db_utils as db_utils
    import zstock.strategy_management.script.backtester as bt_mod

    async def _noop():
        return None

    class _FakeBT:
        def __init__(self, **kwargs):
            self.fee_rate = 0.0003
            self.etf_fee_rate = 0.0001

        async def run_real_data(self, **kwargs):
            return SimpleNamespace(trades=[{"trade_date": "2024-01-02"}], holdings_log=[], metrics={})

    monkeypatch.setattr(db_utils, "init_zstock_database", _noop)
    monkeypatch.setattr(db_utils, "close_zstock_database", _noop)
    monkeypatch.setattr(bt_mod, "Backtester", _FakeBT)
    monkeypatch.setattr(sl, "OUT_ROOT", tmp_path)

    with pytest.raises(RuntimeError, match="缺少分腿记账字段"):
        await sl.run("2024-01-02", "2024-01-04", precomputed=False, fee_rate=None, etf_fee_rate=None,
                     rebalance_freq=10, label="bad")


def test_sleeve_ledger_main(monkeypatch):
    captured = {}

    async def _fake_run(start, end, **kwargs):
        captured.update(start=start, end=end, **kwargs)

    monkeypatch.setattr(sl, "run", _fake_run)
    monkeypatch.setattr("sys.argv", ["sleeve_ledger", "--start", "2024-01-02", "--end", "2024-01-04"])
    assert sl.main() == 0
    assert captured["label"] == "20240102_20240104"
    assert captured["precomputed"] is True

    monkeypatch.setattr(
        "sys.argv",
        ["sleeve_ledger", "--start", "2024-01-02", "--end", "2024-01-04", "--no-precomputed", "--fee", "0.001", "--label", "custom"],
    )
    assert sl.main() == 0
    assert captured["label"] == "custom"
    assert captured["precomputed"] is False
    assert captured["fee_rate"] == 0.001


# ---------------------------------------------------------------- rankic_live_fields


def test_rank_score_weights_fields():
    frame = pd.DataFrame({
        "f21_rps_20d": [1.0, 2.0, 3.0],
        "f28_consistency": [3.0, 2.0, 1.0],
        "f30_sector_concentration": [2.0, 3.0, 1.0],
    })
    score = rlf._rank_score(frame)
    assert len(score) == 3
    assert score.iloc[0] == pytest.approx(0.45 * (1 / 3) + 0.35 * 1.0 + 0.20 * (2 / 3))


# ---------------------------------------------------------------- rankic_live_fields


def test_rank_score_weights_fields():
    frame = pd.DataFrame({
        "f21_rps_20d": [1.0, 2.0, 3.0],
        "f28_consistency": [3.0, 2.0, 1.0],
        "f30_sector_concentration": [2.0, 3.0, 1.0],
    })
    score = rlf._rank_score(frame)
    assert len(score) == 3
    assert score.iloc[0] == pytest.approx(0.45 * (1 / 3) + 0.35 * 1.0 + 0.20 * (2 / 3))


class _Cursor:
    def __init__(self, rows):
        self.rows = list(rows)

    async def to_list(self, n=None):
        return self.rows[:n] if n else self.rows


class _RankCol:
    def __init__(self, dates, sector_docs, dragon_docs, force_docs):
        self.dates = dates
        self.sector_docs = sector_docs
        self.dragon_docs = dragon_docs
        self.force_docs = force_docs

    async def distinct(self, field, query=None):
        return self.dates

    def find(self, query, projection=None):
        if query.get("trade_date") and len(query) == 1:
            return _Cursor([d for d in self.sector_docs if d["trade_date"] == query["trade_date"]])
        if "sector_code" in query:
            return _Cursor([d for d in self.dragon_docs if d["trade_date"] == query["trade_date"]])
        return _Cursor([d for d in self.force_docs if d["trade_date"] == query["trade_date"]])


@pytest.mark.asyncio
async def test_rankic_main_generates_diagnostics(monkeypatch, capsys):
    import zstock.common.utils.db_utils as db_utils
    from test.store_fakes import FakeFactorStore
    from zstock.data_management.stores import factor_store

    days = ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08", "2024-01-09",
            "2024-01-10", "2024-01-11", "2024-01-12", "2024-01-15", "2024-01-16", "2024-01-17",
            "2024-01-18", "2024-01-19", "2024-01-22", "2024-01-23", "2024-01-24", "2024-01-25",
            "2024-01-26", "2024-01-29", "2024-01-30", "2024-01-31", "2024-02-01", "2024-02-02",
            "2024-02-05", "2024-02-06", "2024-02-07", "2024-02-08"]
    factor = FakeFactorStore()
    factor.factor_sectors.extend(
        {"trade_date": d, "sector_code": f"S{i:02d}", "f21_rps_20d": float(i),
         "f28_consistency": float(10 - i), "f30_sector_concentration": float(i % 5)}
        for d in days for i in range(10)
    )
    factor.factor_dragons.extend(
        {"trade_date": d, "sector_code": f"S{i:02d}", "code": f"6000{j:02d}",
         "f31b_rps_percentile": float(j) + i * 0.01, "f35_bollinger_trend": float((j + i) % 3)}
        for d in days for i in range(10) for j in range(10)
    )
    factor.factor_forces.extend(
        {"trade_date": d, "code": f"6000{j:02d}", "fcoop8_main_flow_trend_5d": float(j),
         "fcoop7_super_large_net_ratio": float(j % 4), "fcoop1_main_net_ratio": float(j % 5),
         "fcoop6_main_force_aggression": float(j % 3), "fcoop5_main_flow_acceleration": float(j % 6)}
        for d in days for j in range(10)
    )
    factor.install(monkeypatch)

    async def _factor_trade_dates(table, start, end):
        assert table == "factor_sector"
        return [d for d in days if str(start) <= d <= str(end)]

    monkeypatch.setattr(factor_store, "factor_trade_dates", _factor_trade_dates)

    px = {
        f"6000{j:02d}": pd.DataFrame({
            "trade_date": days,
            "close": [100.0 + j + k * (1.0 + j * 0.1) for k in range(len(days))],
        })
        for j in range(10)
    }

    async def _noop():
        return None

    async def _get_batch(codes, start, end, **kwargs):
        return px

    # rankic_live_fields 在模块顶层 from ... import init/close_zstock_database，
    # 必须 patch 脚本模块内已绑定的名字（patch db_utils 对已绑定引用无效）。
    monkeypatch.setattr(rlf, "init_zstock_database", _noop)
    monkeypatch.setattr(rlf, "close_zstock_database", _noop)
    monkeypatch.setattr(
        rlf,
        "get_data_query_service",
        lambda: SimpleNamespace(get_ohlcv_batch=_get_batch),
    )

    await rlf.main()
    out = capsys.readouterr().out
    assert "dates" in out and "RankIC" in out and "fcoop8_main_flow_trend_5d" in out
