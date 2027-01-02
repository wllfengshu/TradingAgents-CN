"""当前 1.40.0 在指定区间的对照回测。不改生产配置。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
from zstock.strategy_management.script.backtester import Backtester


async def run(start: str, end: str, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    await init_zstock_database()
    try:
        bt = Backtester()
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2024-01-02")
    parser.add_argument("--end", default="2026-12-31")
    parser.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parent / "baseline_140"),
    )
    args = parser.parse_args()
    asyncio.run(run(args.start, args.end, Path(args.out)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
