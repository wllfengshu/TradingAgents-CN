"""逐年独立 + 分腿记账汇总（与 run_yearly_independent 同口径，每年新建 Backtester）。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

YEARS = list(range(2020, 2027))
TODAY = "2026-11-13"
OUT = Path(__file__).resolve().parent / "output" / "yearly_sleeve_independent"


async def one_year(year: int) -> dict:
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.strategy_management.script.backtester import Backtester
    from zstock.strategy_management.script.sleeve_ledger import (
        SLEEVES,
        _avg_sleeve_weights,
        _sleeve_curve,
        _SLEEVE_LABEL,
    )

    start = f"{year}-01-02"
    end = min(f"{year}-12-31", TODAY)
    await init_zstock_database()
    try:
        bt = Backtester(initial_capital=10_000_000)
        result = await bt.run_real_data(
            start_date=start,
            end_date=end,
            use_precomputed_factors=True,
            rebalance_freq=1,
            save_outputs=False,
            verbose=False,
        )
    finally:
        await close_zstock_database()

    trades = pd.DataFrame(result.trades)
    avg_weight = _avg_sleeve_weights(result.holdings_log)
    row: dict = {"year": year, "combined_return": float(result.metrics.get("total_return", 0))}
    for sleeve in SLEEVES:
        curve = _sleeve_curve(trades, sleeve)
        tr = float(curve["equity_curve"].iloc[-1] - 1.0)
        row[f"{sleeve}_return"] = tr
        row[f"{sleeve}_avg_weight"] = avg_weight[sleeve]
    return row


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    for y in YEARS:
        print(f"year {y}...", flush=True)
        rows.append(await one_year(y))
        pd.DataFrame(rows).to_csv(OUT / "by_year.csv", index=False)
    df = pd.DataFrame(rows)
    df.to_csv(OUT / "by_year.csv", index=False)
    print(df.to_string(index=False))


if __name__ == "__main__":
    asyncio.run(main())
