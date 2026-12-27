"""
市场波动检测 CLI（三档：低波 / 常态 / 高波）

逐日重放沪深300波动率在自身历史中的分位，并按 strategy_params 里
book_regime.volatility_brake 的切点映射为三档；与生产 resolve_volatility_brake 同一套逻辑。
含 volatility_brake.confirm_days 确认期（默认 5 日，与灯色同一套 apply_confirm_days 规则）。

用法：
  python -m zstock.strategy_management.script.run_volatility_detector \
      --start 2025-01-01 --end 2026-07-01 --plot
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import List

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

for _font in ("Microsoft YaHei", "SimHei", "PingFang SC", "DejaVu Sans"):
    try:
        plt.rcParams["font.sans-serif"] = [_font]
        plt.rcParams["axes.unicode_minus"] = False
        break
    except Exception:
        continue
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger(__name__)

_DEFAULT_INDEX = "399300"

# 与灯色检测 run_light_detector 同色：低波=绿、常态=黄、高波=红
_REGIME_COLORS = {
    "low": "#2ecc71",
    "normal": "#f1c40f",
    "high": "#e74c3c",
}
# 与灯色子图一致：绿在上(1)、黄(0)、红在下(-1)
_REGIME_LEVEL = {"high": -1, "normal": 0, "low": 1}


def _get_trading_dates(start: str, end: str, df: pd.DataFrame) -> List[str]:
    if "trade_date" not in df.columns:
        return []
    dates = sorted(df["trade_date"].astype(str).unique())
    return [d for d in dates if start <= d <= end]


async def _run_detection(start_date: str, end_date: str, index_code: str = _DEFAULT_INDEX) -> List[dict]:
    from zstock.common.config.strategy_config import load_strategy_params
    from zstock.data_management.query_service import get_data_query_service
    from zstock.strategy_management.market_book import (
        VOLATILITY_REGIME_LABELS,
        replay_volatility_brake,
        volatility_regime_thresholds,
    )

    params = load_strategy_params()
    brake = (params.get("book_regime") or {}).get("volatility_brake") or {}
    enabled_brake = {**brake, "enabled": True}
    lookback = int(brake.get("lookback_days", 252) or 252)
    vol_window = int(brake.get("vol_window", 20) or 20)
    need_calendar = int(lookback * 1.6) + vol_window + 30
    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    load_start = (start_dt - timedelta(days=need_calendar)).strftime("%Y-%m-%d")

    qs = get_data_query_service()
    logger.info("加载指数 %s: %s ~ %s", index_code, load_start, end_date)
    df, source = await qs.get_ohlcv(index_code, load_start, end_date, period="daily")
    logger.info("数据源 %s, 共 %d 条", source, len(df) if df is not None else 0)

    if df is None or df.empty or "close" not in df.columns:
        raise RuntimeError(f"指数 {index_code} 无可用行情: {load_start}~{end_date}")

    df = df.copy()
    df["trade_date"] = df["trade_date"].astype(str)
    df = df.sort_values("trade_date").reset_index(drop=True)
    closes_full = [float(v) for v in pd.to_numeric(df["close"], errors="coerce").tolist()]
    dates_full = df["trade_date"].tolist()
    trading_dates = _get_trading_dates(start_date, end_date, df)
    date_to_idx = {d: i for i, d in enumerate(dates_full)}
    results: List[dict] = []

    def _abort_checkpoint() -> None:
        try:
            from zstock.common.job_context import check_job_aborted

            check_job_aborted()
        except ImportError:
            return

    _abort_checkpoint()
    replay_path = replay_volatility_brake(closes_full, enabled_brake)

    for i, td in enumerate(trading_dates):
        _abort_checkpoint()
        idx = date_to_idx.get(td)
        if idx is None:
            continue
        snap = replay_path[idx]
        if snap is None:
            continue
        regime = snap.confirmed_regime
        row = {
            "trade_date": td,
            "volatility_regime": regime,
            "regime_label": VOLATILITY_REGIME_LABELS.get(regime, regime),
            "risk_scale": round(float(snap.scale), 4),
            "vol_percentile": round(snap.percentile, 6),
            "volatility_regime_raw": snap.raw_regime,
            "regime_label_raw": VOLATILITY_REGIME_LABELS.get(snap.raw_regime, snap.raw_regime),
        }
        results.append(row)
        if (i + 1) % 50 == 0 or i == 0 or i == len(trading_dates) - 1:
            logger.info(
                "[%d/%d] %s: regime=%s scale=%.2f",
                i + 1,
                len(trading_dates),
                td,
                regime,
                snap.scale,
            )

    return results


def _regime_summary(results: List[dict]) -> dict:
    total = len(results)
    counts = {"low": 0, "normal": 0, "high": 0}
    for r in results:
        key = str(r.get("volatility_regime") or "normal")
        if key not in counts:
            counts[key] = 0
        counts[key] += 1
    return {
        "total_days": total,
        "regime_counts": counts,
        "regime_pct": {
            k: (round(v / total * 100, 1) if total else 0.0) for k, v in counts.items()
        },
    }


def _save_results(results: List[dict], output_dir: Path) -> Path:
    df = pd.DataFrame(results)
    csv_path = output_dir / "volatility_detection.csv"
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    logger.info("市场波动检测结果: %s", csv_path)
    summary = _regime_summary(results)
    for regime in ("low", "normal", "high"):
        logger.info(
            "  %s: %d 天 (%.1f%%)",
            regime,
            summary["regime_counts"].get(regime, 0),
            summary["regime_pct"].get(regime, 0.0),
        )
    return csv_path


def _plot_results(results: List[dict], output_dir: Path) -> Path:
    dates = [r["trade_date"] for r in results]
    regimes = [str(r.get("volatility_regime") or "normal") for r in results]
    levels = [_REGIME_LEVEL.get(g, 1) for g in regimes]
    colors = [_REGIME_COLORS.get(g, "#95a5a6") for g in regimes]

    from zstock.common.config.strategy_config import load_strategy_params
    from zstock.strategy_management.market_book import volatility_regime_thresholds

    brake = (load_strategy_params().get("book_regime") or {}).get("volatility_brake") or {}
    low_max, high_min = volatility_regime_thresholds(brake)
    pcts = []
    for r in results:
        raw = r.get("vol_percentile")
        try:
            pcts.append(float(raw) if raw is not None else float("nan"))
        except (TypeError, ValueError):
            pcts.append(float("nan"))

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(16, 10), sharex=True)
    x = range(len(dates))
    ax1.bar(x, pcts, color=colors, width=1.0, alpha=0.8)
    ax1.axhline(y=low_max, color="#7f8c8d", linestyle="--", alpha=0.7)
    ax1.axhline(y=high_min, color="#c0392b", linestyle="--", alpha=0.7)
    ax1.set_ylabel("波动率历史分位 (0~1)")
    ax1.set_title("市场波动：沪深300波动率历史分位（柱色=确认后档位）")
    ymax = float(np.nanmax(pcts)) if pcts and not all(np.isnan(pcts)) else 1.0
    ax1.set_ylim(0, max(1.05, ymax * 1.05))
    ax1.grid(alpha=0.3)
    from matplotlib.lines import Line2D

    ax1.legend(
        handles=[
            Line2D([0], [0], color="#7f8c8d", linestyle="--"),
            Line2D([0], [0], color="#c0392b", linestyle="--"),
        ],
        labels=[f"低波上界 {low_max:.0%}", f"高波下界 {high_min:.0%}"],
        loc="upper right",
        fontsize=8,
    )
    ax2.bar(x, levels, color=colors, width=1.0, alpha=0.85)
    ax2.set_ylabel("波动档位")
    ax2.set_title("市场波动三档（经 confirm_days 确认）")
    ax2.set_yticks([-1, 0, 1])
    ax2.set_yticklabels(["红(高波)", "黄(常态)", "绿(低波)"])
    ax2.set_xlabel("交易日")
    tick_step = max(1, len(dates) // 15)
    tick_positions = list(range(0, len(dates), tick_step))
    ax2.set_xticks(tick_positions)
    ax2.set_xticklabels([dates[i] for i in tick_positions], rotation=45, ha="right", fontsize=8)
    ax2.grid(alpha=0.3)
    plt.tight_layout()
    plot_path = output_dir / "volatility_detection.png"
    fig.savefig(plot_path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    return plot_path


async def run_volatility_detection(
    start_date: str,
    end_date: str,
    *,
    index_code: str = _DEFAULT_INDEX,
    plot: bool = False,
    output_dir: Path | None = None,
    init_db: bool = True,
) -> dict:
    if init_db:
        from zstock.data_management.db.connection import init_storage

        await asyncio.to_thread(init_storage)

    if output_dir is None:
        output_dir = Path(__file__).resolve().parent / "output" / datetime.now().strftime("%Y%m%d_%H%M%S")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    results = await _run_detection(start_date, end_date, index_code)
    if not results:
        raise RuntimeError("无检测结果")

    csv_path = _save_results(results, output_dir)
    plot_path = _plot_results(results, output_dir) if plot else None
    summary = _regime_summary(results)
    latest = results[-1]

    return {
        "ok": True,
        "kind": "volatility_detector",
        "start": start_date,
        "end": end_date,
        "index": index_code,
        "run_id": output_dir.name,
        "csv_name": csv_path.name,
        "plot_name": plot_path.name if plot_path else None,
        "total_days": summary["total_days"],
        "regime_counts": summary["regime_counts"],
        "regime_pct": summary["regime_pct"],
        "latest": {
            "trade_date": latest.get("trade_date"),
            "volatility_regime": latest.get("volatility_regime"),
            "regime_label": latest.get("regime_label"),
            "risk_scale": latest.get("risk_scale"),
        },
        "preview": [
            {
                "trade_date": r.get("trade_date"),
                "volatility_regime": r.get("volatility_regime"),
                "regime_label": r.get("regime_label"),
                "risk_scale": r.get("risk_scale"),
            }
            for r in results[-15:]
        ],
    }


async def main(argv: list[str] | None = None) -> int:
    from zstock.common.logging_setup import setup_logging

    setup_logging("run_volatility_detector", console_fmt="%(message)s")
    parser = argparse.ArgumentParser(description="市场波动检测 CLI")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--index", default=_DEFAULT_INDEX)
    parser.add_argument("--plot", action="store_true")
    args = parser.parse_args(argv)
    try:
        await run_volatility_detection(
            args.start, args.end, index_code=args.index, plot=bool(args.plot), init_db=True
        )
    except Exception as e:
        logging.error("市场波动检测失败: %s", e)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
