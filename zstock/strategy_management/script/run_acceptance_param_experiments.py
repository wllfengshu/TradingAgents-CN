"""单参数对照实验：在磁盘 strategy_params.json 基线上 deep-merge 一项改动，跑全样本 launch_acceptance。

用法（项目根）：
    python -m zstock.strategy_management.script.run_acceptance_param_experiments
    python -m zstock.strategy_management.script.run_acceptance_param_experiments --only exp2_etf_ma20_exit
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zstock.strategy_management.script.launch_acceptance import (
    AcceptanceThresholds,
    _evaluate,
    _load_strategy_meta,
    _write_reports,
)

_STRATEGY_PARAMS = PROJECT_ROOT / "zstock" / "common" / "config" / "strategy_params.json"
_DEFAULT_END = "2026-11-13"
_DEFAULT_START = "2020-01-02"

# 基线 = 当前生产 JSON（1.38.3）；每项实验只改一个旋钮。
EXPERIMENTS: List[Tuple[str, Dict[str, Any]]] = [
    (
        "exp1_stock_min_hold_2",
        {
            "turnover_control": {"min_hold_days": 2},
            "_experiment_note": "turnover_control.min_hold_days: 0 -> 2",
        },
    ),
    (
        "exp2_etf_ma20_exit",
        {
            "book_regime": {"industry_exit_below_ma20": True},
            "_experiment_note": "book_regime.industry_exit_below_ma20: false -> true",
        },
    ),
    (
        "exp3_etf_exit_confirm_2",
        {
            "book_regime": {"industry_exit_confirm_days": 2},
            "_experiment_note": "book_regime.industry_exit_confirm_days: 1 -> 2",
        },
    ),
    (
        "exp4_style_scale_no_cap",
        {
            "style_switching": True,
            "book_regime": {
                "equity_scale": {
                    "light": {"green": 1.0, "yellow": 0.5, "red": 0.0},
                    "style": {"momentum": 1.0, "neutral": 0.5, "reversal": 0.2},
                },
            },
            "style_detector": {
                "momentum_threshold": 0.10,
                "reversal_threshold": -0.10,
                "release": 0.0,
                "short_window": 20,
                "base_window": 120,
                "price_window": 20,
                "price_band": 0.02,
                "confirm_days": 5,
            },
            "_experiment_note": "灯×风格 equity_scale（无 cap 0.4），其余同生产 1.38.3",
        },
    ),
]

logger = logging.getLogger(__name__)


def _deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    from zstock.common.config.strategy_config import _deep_merge_dicts

    out = json.loads(json.dumps(base, ensure_ascii=False))
    patch_clean = {k: v for k, v in patch.items() if not str(k).startswith("_")}
    return _deep_merge_dicts(out, patch_clean)


async def _run_one(
    label: str,
    override: Dict[str, Any],
    start: str,
    end: str,
    thresholds: AcceptanceThresholds,
    output_dir: Path,
    use_precomputed: bool,
    verbose: bool,
) -> int:
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.strategy_management.script.backtester import Backtester

    base = _load_strategy_meta()
    merged = _deep_merge(base, override)
    note = override.get("_experiment_note", "")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = output_dir / f"launch_acceptance_{label}_{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "strategy_params_effective.json").write_text(
        json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    shutil.copy2(_STRATEGY_PARAMS, run_dir / "strategy_params_baseline_snapshot.json")
    meta = {
        "experiment": label,
        "note": note,
        "baseline_version": base.get("version"),
        "override": {k: v for k, v in override.items() if not str(k).startswith("_")},
    }
    (run_dir / "experiment_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    cfg = merged
    bt_section = cfg.get("backtest") or {}
    capital = float(bt_section.get("initial_capital", 10_000_000))

    await init_zstock_database()
    try:
        bt = Backtester(initial_capital=capital)
        result = await bt.run_real_data(
            start_date=start,
            end_date=end,
            use_precomputed_factors=use_precomputed,
            save_outputs=True,
            output_dir=str(run_dir / "backtest"),
            verbose=verbose,
            strategy_config=merged,
        )
    except Exception:
        logger.exception("实验 %s 回测失败", label)
        return 2
    finally:
        await close_zstock_database()

    verdict = _evaluate(result.metrics, thresholds)
    verdict.start = start
    verdict.end = end
    summary = result.summary()
    payload_path = run_dir / "acceptance_summary.json"
    _write_reports(run_dir, verdict, summary_text=summary)
    extra = json.loads(payload_path.read_text(encoding="utf-8"))
    extra["experiment"] = label
    extra["experiment_note"] = note
    extra["baseline_version"] = base.get("version")
    payload_path.write_text(json.dumps(extra, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== {label} ===")
    print(summary)
    print(f"验收: {'PASS' if verdict.pass_ else 'FAIL'}  ->  {run_dir}")
    for c in verdict.checks:
        print(f"  - {c['id']}: {c['actual']:.4%}  ({'OK' if c['pass'] else 'FAIL'})")
    return 0 if verdict.pass_ else 1


async def _main_async(args: argparse.Namespace) -> int:
    output_dir = Path(args.output_dir)
    thresholds = AcceptanceThresholds(
        min_annualized_return=float(args.min_annualized),
        max_drawdown=float(args.max_drawdown),
    )
    selected = EXPERIMENTS
    if args.only:
        want = set(args.only)
        selected = [e for e in EXPERIMENTS if e[0] in want]
        missing = want - {e[0] for e in selected}
        if missing:
            logger.error("未知实验名: %s", sorted(missing))
            return 2

    exit_code = 0
    for label, override in selected:
        code = await _run_one(
            label,
            override,
            args.start,
            args.end,
            thresholds,
            output_dir,
            use_precomputed=not args.no_precomputed,
            verbose=not args.quiet,
        )
        if code != 0:
            exit_code = max(exit_code, code)
    return exit_code


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="三组单参数对照全样本验收")
    parser.add_argument("--start", default=_DEFAULT_START)
    parser.add_argument("--end", default=_DEFAULT_END)
    parser.add_argument("--min-annualized", type=float, default=0.10)
    parser.add_argument("--max-drawdown", type=float, default=-0.20)
    parser.add_argument("--no-precomputed", action="store_true")
    parser.add_argument(
        "--output-dir",
        default=str(Path(__file__).resolve().parent / "output"),
    )
    parser.add_argument("-q", "--quiet", action="store_true")
    parser.add_argument(
        "--only",
        nargs="+",
        help="只跑指定实验，如 exp1_stock_min_hold_2",
    )
    args = parser.parse_args()
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    sys.exit(main())
