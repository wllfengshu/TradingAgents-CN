"""绕开 factor_evaluation.py::async_main 里 sys.modules[...] 的已知 bug
（-m 方式运行时 KeyError），直接调用 FactorEvaluation.run_batch_years。
只读评测脚本的包装层，不修改 factor_evaluation.py 本身。

用法：
  python -m zstock.factor_management.script.run_eval_2025_2026 \
      --layer sector --years 2025,2026 --output zstock/factor_management/script/output/eval_2025_2026_manual/sector
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


async def _main_async(args: argparse.Namespace) -> int:
    from zstock.common.utils import db_utils as db_module
    from zstock.factor_management.script.factor_evaluation import FactorEvaluation

    await db_module.db_manager.init_mongodb()
    years = [int(y.strip()) for y in args.years.split(",") if y.strip()]
    try:
        await FactorEvaluation.run_batch_years(
            years,
            period=args.period,
            n_quantiles=args.quantiles,
            invert_negative=bool(args.invert),
            plot=False,
            output_root=args.output,
            decay_max=0,
            layer=args.layer,
            field=args.field,
            workers=args.workers,
            year_parallel=int(args.year_parallel),
        )
    finally:
        await db_module.db_manager.close_connections()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--years", required=True, help="逗号分隔，如 2025,2026")
    parser.add_argument("--layer", choices=["sector", "dragon", "force"], default=None)
    parser.add_argument("--field", default=None)
    parser.add_argument("--period", type=int, default=5)
    parser.add_argument("--quantiles", type=int, default=5)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--year-parallel", type=int, default=2)
    parser.add_argument("--no-invert", dest="invert", action="store_false", default=True)
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
