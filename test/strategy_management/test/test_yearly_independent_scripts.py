"""逐年独立回测、逐年分腿汇总与 ETF 持仓对比脚本的离线 UT。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from zstock.strategy_management.script import (
    compare_etf_holdings_runs as cmp_holdings,
    run_yearly_independent as yi,
    run_yearly_sleeve_ledger as ysl,
)


def _fake_backtester(monkeypatch):
    import zstock.common.utils.db_utils as db_utils
    import zstock.strategy_management.script.backtester as bt_mod

    async def _noop():
        return None

    class _BT:
        def __init__(self, initial_capital=None):
            self.initial_capital = initial_capital

        async def run_real_data(self, **kwargs):
            return SimpleNamespace(
                metrics={"total_return": 0.08, "annualized_return": 0.07, "max_drawdown": -0.05, "sharpe": 1.2},
                equity_curve=[1.0, 1.02, 1.05],
                trades=[
                    {
                        "trade_date": "2024-01-02", "stock_day_ret": 0.01, "stock_cost_pct": 0.001,
                        "stock_turnover": 0.3, "etf_day_ret": 0.002, "etf_cost_pct": 0.0,
                        "etf_turnover": 0.0, "lowvol_day_ret": 0.0, "lowvol_cost_pct": 0.0,
                        "lowvol_turnover": 0.0,
                    }
                ],
                holdings_log=[{"holdings": [{"code": "600000", "weight": 0.8}, {"code": "511090", "weight": 0.2}]}],
            )

    monkeypatch.setattr(db_utils, "init_zstock_database", _noop)
    monkeypatch.setattr(db_utils, "close_zstock_database", _noop)
    monkeypatch.setattr(bt_mod, "Backtester", _BT)
    return _BT


@pytest.mark.asyncio
async def test_run_one_year_truncates_partial_year(monkeypatch):
    _fake_backtester(monkeypatch)
    full = await yi.run_one_year(2023, "2026-11-13")
    assert full["year"] == 2023
    assert full["start"] == "2023-01-02"
    assert full["end"] == "2023-12-31"
    assert full["trading_days"] == 3
    assert full["is_partial_year"] is False

    partial = await yi.run_one_year(2026, "2026-06-15")
    assert partial["end"] == "2026-06-15"
    assert partial["is_partial_year"] is True


@pytest.mark.asyncio
async def test_yearly_independent_run_and_main(tmp_path, monkeypatch, capsys):
    _fake_backtester(monkeypatch)
    csv_path = await yi.run([2023, 2026], "2026-06-15", out_root=tmp_path)
    assert csv_path == tmp_path / "yearly_independent.csv"
    md = (tmp_path / "yearly_independent.md").read_text(encoding="utf-8")
    assert "逐年独立重置回测" in md
    assert "不完整年" in md
    assert len(pd.read_csv(csv_path)) == 2


def test_yearly_independent_main(monkeypatch, tmp_path):
    monkeypatch.setattr(yi, "run", lambda *a, **k: asyncio.sleep(0, result=tmp_path / "x.csv"))
    monkeypatch.setattr("sys.argv", ["run_yearly_independent", "--years", "2023", "--today", "2026-06-15"])
    assert yi.main() == 0


@pytest.mark.asyncio
async def test_yearly_sleeve_one_year_and_main(tmp_path, monkeypatch, capsys):
    _fake_backtester(monkeypatch)
    row = await ysl.one_year(2024)
    assert row["year"] == 2024
    assert row["combined_return"] == pytest.approx(0.08)
    assert row["stock_return"] == pytest.approx(0.009)
    assert row["stock_avg_weight"] == pytest.approx(0.8)
    assert row["lowvol_avg_weight"] == pytest.approx(0.2)

    monkeypatch.setattr(ysl, "OUT", tmp_path)
    monkeypatch.setattr(ysl, "YEARS", [2024])
    await ysl.main()
    assert (tmp_path / "by_year.csv").is_file()
    assert "year 2024..." in capsys.readouterr().out


def test_compare_etf_holdings_runs_all_branches(tmp_path):
    etf_a, etf_b = sorted(cmp_holdings.ETF)[:2]
    old = pd.DataFrame({
        "trade_date": ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"],
        "code": [etf_a, etf_a, etf_a, "600000", etf_a],
        "weight": [0.10, 0.10, 0.10, 0.20, 0.10],
    })
    new = pd.DataFrame({
        "trade_date": ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05", "2024-01-08"],
        "code": [etf_a, etf_b, "600000", etf_a, etf_a],
        "weight": [0.15, 0.10, 0.20, 0.10, 0.11],
    })
    old_path, new_path = tmp_path / "old.csv", tmp_path / "new.csv"
    old.to_csv(old_path, index=False)
    new.to_csv(new_path, index=False)

    report = cmp_holdings.compare(old_path, new_path, "2024-01-01", "2024-01-31")
    assert "交易日 5" in report
    assert "标的相同: 2 天" in report
    assert "总权重差>2pp: 1 天" in report
    assert "两边都有、标的不同: 1 天" in report
    assert "仅新版有行业ETF: 1 天" in report
    assert "仅旧版有行业ETF: 1 天" in report


def test_compare_etf_holdings_main(tmp_path, monkeypatch, capsys):
    df = pd.DataFrame({"trade_date": ["2024-01-02"], "code": [sorted(cmp_holdings.ETF)[0]], "weight": [0.1]})
    p = tmp_path / "h.csv"
    df.to_csv(p, index=False)
    monkeypatch.setattr("sys.argv", ["compare_etf_holdings_runs", "--old", str(p), "--new", str(p)])
    assert cmp_holdings.main() == 0
    assert "标的相同: 1 天" in capsys.readouterr().out
