"""逐年独立重置回测：每年各自用一个全新的 Backtester（净值从 1.0 重新起跑），
不和其他年份共享复利基数。用于判断调参年份（2025/2026）和干净年份（2020-2023）
之间的表现差距是不是过拟合假象，和"连续7年回测按日历年切片"是两种不同的
统计口径——后者的回撤/收益会带着前一年末的净值基数和运行最高点延续下来，
前者每年都从同一个起点（1.0）重新算，不会互相污染。

用法：
    python zstock/strategy_management/script/run_yearly_independent.py \
        --years 2020 2021 2022 2023 2024 2025 2026
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

logger = logging.getLogger(__name__)

OUT_ROOT = Path(__file__).resolve().parent / "output" / "yearly_independent"


async def run_one_year(year: int, today: str) -> Dict[str, Any]:
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.strategy_management.script.backtester import Backtester

    start = f"{year}-01-02"
    end_of_year = f"{year}-12-31"
    end = min(end_of_year, today)

    await init_zstock_database()
    try:
        # 每年都新建一个 Backtester：净值独立从 1.0 起跑，不复用上一年的
        # StrategyPipeline/TurnoverController 状态（entry_price 缓存、
        # 换手缓冲历史等），避免跨年状态泄漏污染"独立重置"这个前提。
        bt = Backtester(initial_capital=10_000_000)
        result = await bt.run_real_data(
            start_date=start,
            end_date=end,
            use_precomputed_factors=True,
            save_outputs=False,
            verbose=False,
        )
    finally:
        await close_zstock_database()

    m = dict(result.metrics)
    m["year"] = year
    m["start"] = start
    m["end"] = end
    m["trading_days"] = len(result.equity_curve)
    m["is_partial_year"] = end != end_of_year
    return m


async def run(years: List[int], today: str, *, out_root: Path | None = None) -> Path:
    rows = []
    root = out_root or OUT_ROOT
    root.mkdir(parents=True, exist_ok=True)
    csv_path = root / "yearly_independent.csv"

    for year in years:
        logger.info("跑 %s 年独立回测...", year)
        m = await run_one_year(year, today)
        rows.append(m)
        pd.DataFrame(rows).to_csv(csv_path, index=False)
        logger.info(
            "%s: 年化=%.2f%% 最大回撤=%.2f%% 夏普=%.3f 交易日=%d%s",
            year,
            float(m.get("annualized_return", 0.0)) * 100,
            float(m.get("max_drawdown", 0.0)) * 100,
            float(m.get("sharpe", 0.0)),
            m["trading_days"],
            "（不完整年）" if m["is_partial_year"] else "",
        )

    df = pd.DataFrame(rows)
    df.to_csv(csv_path, index=False)

    md_lines = [
        "# 逐年独立重置回测（每年净值从1.0重新起跑，不共享复利基数）",
        "",
        "| 年份 | 年化收益 | 累计收益 | 最大回撤 | 夏普 | 交易日 | 备注 |",
        "|---|---|---|---|---|---|---|",
    ]
    for _, r in df.iterrows():
        note = "不完整年" if r["is_partial_year"] else ""
        md_lines.append(
            f"| {int(r['year'])} | {float(r.get('annualized_return', 0.0)) * 100:.2f}% | "
            f"{float(r.get('total_return', 0.0)) * 100:.2f}% | "
            f"{float(r.get('max_drawdown', 0.0)) * 100:.2f}% | "
            f"{float(r.get('sharpe', 0.0)):.3f} | {int(r['trading_days'])} | {note} |"
        )
    md_path = root / "yearly_independent.md"
    md_path.write_text("\n".join(md_lines), encoding="utf-8")
    logger.info("已写出: %s / %s", csv_path, md_path)
    return csv_path


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="逐年独立重置回测")
    parser.add_argument("--years", type=int, nargs="+", default=[2020, 2021, 2022, 2023, 2024, 2025, 2026])
    parser.add_argument("--today", default="2026-11-13", help="当前可用数据的最后日期，超过这天的年份会被截断")
    parser.add_argument(
        "--output-dir",
        default=None,
        help="结果目录（默认 script/output/yearly_independent）",
    )
    args = parser.parse_args()
    out = Path(args.output_dir) if args.output_dir else None
    asyncio.run(run(args.years, args.today, out_root=out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
