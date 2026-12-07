"""2025 牛市截面对照。生产配置不动，只在这一晚的进程里改旋钮。

方向：
  base       当前生产配置
  absent5    漏斗缺席 5 天才卖，少把还在主线里的票换掉
  absent8    漏斗缺席 8 天才卖，和最短持有对齐
  hold8      绿灯最短持有和换手控制器都改成 8 天
  coop05     合力门槛一律 0.5%，牛市里少被 1% 挡住
  hard8      打开相对买入价 -8% 的个股止损
  budget45   股票预算 45%，用来区分「没选对」和「仓位只有 30%」
  sector10   主线强度改用 10 日而不是 20 日

用法：
  python -m zstock.strategy_management.script.run_xs_bull_night --workers 2
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger("xs_bull_night")
END_2026 = "2026-11-13"

_SECTOR_10 = [
    {"field": "f21_rps_10d", "weight": 0.45, "polarity": "positive"},
    {"field": "f28_consistency", "weight": 0.35, "polarity": "positive"},
    {"field": "f30_sector_concentration", "weight": 0.2, "polarity": "positive"},
]


def _years() -> List[tuple[str, str, str]]:
    return [
        ("2025", "2025-01-01", "2025-12-31"),
        ("2026", "2026-01-01", END_2026),
    ]


def _knobs() -> List[Dict[str, Any]]:
    coop = {
        "threshold_pct": 0.005,
        "by_regime": {
            "momentum": {"threshold_pct": 0.005},
            "reversal": {"threshold_pct": 0.005},
            "neutral": {"threshold_pct": 0.005},
        },
    }
    return [
        {"id": "base", "override": {}},
        {"id": "coop05", "override": {"cooperative_force": coop}},
        {"id": "hard8", "override": {"exit_rules": {"hard_stop_enabled": True}}},
        {"id": "budget45", "override": {"book_regime": {"stock_budget": 0.45}}},
        {
            "id": "sector10",
            "override": {
                "active_factors": {
                    "sector": {
                        "momentum": deepcopy(_SECTOR_10),
                        "reversal": deepcopy(_SECTOR_10),
                    }
                }
            },
        },
    ]


def _experiments() -> List[Dict[str, Any]]:
    rows = []
    for year, start, end in _years():
        for knob in _knobs():
            rows.append(
                {
                    "id": f"{knob['id']}_{year}",
                    "knob": knob["id"],
                    "year": year,
                    "start": start,
                    "end": end,
                    "override": knob["override"],
                }
            )
    return rows


async def _run_one_async(exp: Dict[str, Any], output_root: str, log: logging.Logger) -> Dict[str, Any]:
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.strategy_management.pipeline import StrategyPipeline
    from zstock.strategy_management.script.backtester import Backtester

    exp_id = exp["id"]
    t0 = time.time()
    out_dir = f"output/night_xs_bull/{exp_id}"
    summary: Dict[str, Any] = {
        "id": exp_id,
        "knob": exp["knob"],
        "year": exp["year"],
        "start": exp["start"],
        "end": exp["end"],
        "status": "running",
        "started_at": datetime.now().isoformat(timespec="seconds"),
    }
    try:
        await init_zstock_database()
        pipe = StrategyPipeline(config_override=deepcopy(exp.get("override") or {}))
        fee = float((pipe.config.get("backtest") or {}).get("fee_rate", 0.0015))
        capital = float((pipe.config.get("backtest") or {}).get("initial_capital", 10_000_000))
        bt = Backtester(strategy_pipeline=pipe, initial_capital=capital, fee_rate=fee)
        result = await bt.run_real_data(
            exp["start"],
            exp["end"],
            use_precomputed_factors=True,
            strategy_config=pipe.config,
            output_dir=out_dir,
            verbose=False,
            save_outputs=True,
            ohlcv_query_concurrency=4,
            ohlcv_batch_size=60,
        )
        metrics = result.metrics or {}
        summary.update(
            {
                "status": "ok",
                "elapsed_sec": round(time.time() - t0, 1),
                "total_return": float(metrics.get("total_return", 0.0)),
                "annualized_return": float(metrics.get("annualized_return", 0.0)),
                "max_drawdown": float(metrics.get("max_drawdown", 0.0)),
                "sharpe": float(metrics.get("sharpe", 0.0)),
                "total_cost": float(metrics.get("total_cost", 0.0)),
                "total_return_gross": float(metrics.get("total_return_gross", 0.0)),
                "avg_turnover": float(metrics.get("avg_turnover", 0.0)),
                "output_dir": out_dir,
            }
        )
        log.info(
            "ok %s ret=%.2f%% cost=%.2f%% mdd=%.2f%%",
            exp_id,
            100 * summary["total_return"],
            100 * summary["total_cost"],
            100 * summary["max_drawdown"],
        )
    except Exception as exc:
        summary["status"] = "error"
        summary["error"] = f"{type(exc).__name__}: {exc}"
        summary["traceback"] = traceback.format_exc()
        summary["elapsed_sec"] = round(time.time() - t0, 1)
        log.error("fail %s %s", exp_id, exc)
    finally:
        try:
            await close_zstock_database()
        except Exception:
            pass
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    with open(root / f"{exp_id}.json", "w", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)
    return summary


def _run_one(exp: Dict[str, Any], output_root: str) -> Dict[str, Any]:
    os.environ["PYTHONPATH"] = str(PROJECT_ROOT)
    os.environ.setdefault("ZSTOCK_OHLCV_CONCURRENCY", "4")
    os.environ.setdefault("ZSTOCK_OHLCV_BATCH", "60")
    from zstock.common.logging_setup import setup_logging

    exp_id = exp["id"]
    setup_logging(
        f"xs_bull_{exp_id}",
        stamped=False,
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    log = logging.getLogger(f"xs_bull_{exp_id}")
    return asyncio.run(_run_one_async(exp, output_root, log))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="2025 牛市截面过夜对照")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--only", default="", help="逗号分隔实验 id，例如 base_2025,absent5_2025")
    args = parser.parse_args(argv)

    from zstock.common.logging_setup import setup_logging

    setup_logging(
        "xs_bull_night",
        stamped=False,
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    exps = _experiments()
    if args.only.strip():
        allow = {item.strip() for item in args.only.split(",") if item.strip()}
        exps = [row for row in exps if row["id"] in allow]
    workers = max(1, min(int(args.workers), 2))
    out_root = Path(__file__).resolve().parent / "output" / "night_xs_bull"
    out_root.mkdir(parents=True, exist_ok=True)
    meta = {
        "workers": workers,
        "n_experiments": len(exps),
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "ids": [row["id"] for row in exps],
    }
    with open(out_root / "_meta.json", "w", encoding="utf-8") as handle:
        json.dump(meta, handle, ensure_ascii=False, indent=2)
    logger.info("启动 n=%s workers=%s → %s", len(exps), workers, out_root)
    results: List[Dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_run_one, exp, str(out_root)): exp["id"] for exp in exps}
        for fut in as_completed(futures):
            exp_id = futures[fut]
            try:
                results.append(fut.result())
            except Exception as exc:
                logger.error("worker %s %s", exp_id, exc)
                results.append({"id": exp_id, "status": "error", "error": str(exc)})
    frame = pd.DataFrame(results)
    if "id" in frame.columns:
        frame = frame.sort_values(["knob", "year"] if "knob" in frame.columns else ["id"])
    frame.to_csv(out_root / "summary.csv", index=False, encoding="utf-8-sig")
    with open(out_root / "summary.json", "w", encoding="utf-8") as handle:
        json.dump(results, handle, ensure_ascii=False, indent=2)
    meta["finished_at"] = datetime.now().isoformat(timespec="seconds")
    meta["ok"] = int((frame.get("status") == "ok").sum()) if "status" in frame.columns else 0
    meta["error"] = int((frame.get("status") == "error").sum()) if "status" in frame.columns else 0
    with open(out_root / "_meta.json", "w", encoding="utf-8") as handle:
        json.dump(meta, handle, ensure_ascii=False, indent=2)
    logger.info("结束 ok=%s error=%s → %s", meta["ok"], meta["error"], out_root / "summary.csv")
    return 0 if meta["error"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
