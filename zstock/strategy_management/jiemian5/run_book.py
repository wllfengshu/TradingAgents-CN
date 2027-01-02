"""把 jiemian2 月度名单放进当前三腿账本。不改生产配置。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
from zstock.strategy_management.jiemian5.signals import MonthRankSignals, build_month_ranks
from zstock.strategy_management.pipeline import StrategyPipeline
from zstock.strategy_management.script.backtester import Backtester
from zstock.strategy_management.strategy_section import rank_hold


def _sell_names_outside_month(signals: MonthRankSignals) -> None:
    """月度名单之外的持仓卖掉。生产 rank_hold 默认留着已持仓，这里只改本次研究进程。"""
    original = rank_hold.rank_stock_weights

    def wrapped(signals_df, held, **kwargs):
        trade_date = ""
        if signals_df is not None and not getattr(signals_df, "empty", True):
            trade_date = str(signals_df["trade_date"].iloc[0])[:10]
        target = signals.target_codes(trade_date, 8) if trade_date else set()
        leaving = set()
        if target:
            leaving = {
                str(code).zfill(6)
                for code in held
                if str(code).zfill(6) not in target and str(code) not in target
            }
        exit_codes = set(kwargs.get("exit_codes") or [])
        kwargs["exit_codes"] = exit_codes | leaving
        return original(signals_df, held, **kwargs)

    rank_hold.rank_stock_weights = wrapped

OUT = Path(__file__).resolve().parent / "out_2024_2026"


async def run(start: str, end: str, load_start: str, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    print("building month ranks", flush=True)
    ranks = build_month_ranks(load_start, end)
    signals = MonthRankSignals(ranks)
    _sell_names_outside_month(signals)
    await init_zstock_database()
    try:
        bt = Backtester(
            strategy_pipeline=StrategyPipeline(),
            signal_pipeline=signals,
        )
        result = await bt.run_real_data(
            start_date=start,
            end_date=end,
            use_precomputed_factors=True,
            save_outputs=True,
            output_dir=str(out / "backtest"),
            verbose=False,
        )
    finally:
        await close_zstock_database()
    metrics = dict(result.metrics or {})
    payload = {
        "start": start,
        "end": end,
        "annualized_return": metrics.get("annualized_return"),
        "max_drawdown": metrics.get("max_drawdown"),
        "total_return": metrics.get("total_return"),
        "sharpe": metrics.get("sharpe"),
    }
    (out / "metrics.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(result.summary())
    print(json.dumps(payload, ensure_ascii=False))
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2024-01-02")
    parser.add_argument("--end", default="2026-12-31")
    parser.add_argument("--load-start", default="2023-06-01")
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args()
    asyncio.run(run(args.start, args.end, args.load_start, Path(args.out)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
