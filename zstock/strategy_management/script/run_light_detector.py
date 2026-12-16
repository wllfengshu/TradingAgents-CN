"""
灯颜色检测 CLI

遍历指定日期范围，逐日重放红/黄/绿灯状态机（和生产 sentiment.py 完全同一套
``score_market_from_closes`` 逻辑：沪深300收盘相对120日均线的距离，离开当前
灯色要连续 confirm_days 天才换），输出 CSV 报告和可选可视化。

和 run_style_detector.py 是同一个模式，专门测灯色而不是测市场风格（两者是
pipeline.py 里独立的两套状态机，灯管仓位缩放，风格管动量/反转权重）。

用法：
  python -m zstock.strategy_management.script.run_light_detector \
      --start 2025-01-01 --end 2026-07-01

  python -m zstock.strategy_management.script.run_light_detector \
      --start 2025-01-01 --end 2026-07-01 --plot

输出：
  zstock/strategy_management/script/output/<timestamp>/light_detection.csv
  zstock/strategy_management/script/output/<timestamp>/light_detection.png（可选 --plot）
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Tuple

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger(__name__)

_DEFAULT_INDEX = "399300"  # 沪深300

_GRADE_COLORS = {
    "green": "#2ecc71",
    "yellow": "#f1c40f",
    "red": "#e74c3c",
}
_GRADE_LEVEL = {"red": -1, "yellow": 0, "green": 1}


def _get_trading_dates(start: str, end: str, df: pd.DataFrame) -> List[str]:
    """从指数数据中提取 start-end 范围内的交易日。"""
    if "trade_date" not in df.columns:
        return []
    dates = sorted(df["trade_date"].astype(str).unique())
    return [d for d in dates if start <= d <= end]


async def _run_detection(
    start_date: str,
    end_date: str,
    index_code: str = _DEFAULT_INDEX,
) -> List[dict]:
    """逐日重放灯色状态机。

    和 run_style_detector.py::_run_detection 同一个模式：先一次性加载整段
    区间的指数收盘序列，再对每个交易日把"到那天为止"的收盘切片喂给
    score_market_from_closes——这正是 pipeline.py 在实盘/回测里传
    index_closes 给它的方式（最后一根是判定日），不是另起一套灯色逻辑。
    """
    from zstock.common.config.strategy_config import get_market_factors_config
    from zstock.data_management.query_service import get_data_query_service
    from zstock.strategy_management.sentiment import score_market_from_closes

    qs = get_data_query_service()
    mc = get_market_factors_config()
    ma_window = int(mc.get("ma_window", 120))
    confirm_days = int(mc.get("confirm_days", 5))
    # ma_window 是交易日，换算成自然日要留足余量（含周末/节假日），
    # 再加 confirm_days 的确认窗口，不能卡着 120 自然日就去掐指数历史。
    lookback_calendar_days = int(ma_window * 1.6) + confirm_days + 30

    end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    start_dt = datetime.strptime(start_date, "%Y-%m-%d")
    load_start = (start_dt - timedelta(days=lookback_calendar_days)).strftime("%Y-%m-%d")

    logger.info(f"加载指数 {index_code} 数据: {load_start} ~ {end_date}")
    df, source = await qs.get_ohlcv(index_code, load_start, end_date, period="daily")
    logger.info(f"  数据源: {source}, 共 {len(df)} 条")

    if df is None or df.empty or "close" not in df.columns:
        raise RuntimeError(f"指数 {index_code} 无可用行情: {load_start}~{end_date}")

    df = df.copy()
    df["trade_date"] = df["trade_date"].astype(str)
    df = df.sort_values("trade_date").reset_index(drop=True)
    closes_full = [float(v) for v in pd.to_numeric(df["close"], errors="coerce").tolist()]
    dates_full = df["trade_date"].tolist()

    trading_dates = _get_trading_dates(start_date, end_date, df)
    logger.info(f"交易日范围: {start_date} ~ {end_date}, 共 {len(trading_dates)} 个交易日")

    date_to_idx = {d: i for i, d in enumerate(dates_full)}
    results: List[dict] = []

    def _abort_checkpoint() -> None:
        try:
            from zstock.common.job_context import check_job_aborted

            check_job_aborted()
        except ImportError:
            return

    for i, td in enumerate(trading_dates):
        _abort_checkpoint()
        idx = date_to_idx.get(td)
        if idx is None:
            continue
        closes_upto = closes_full[: idx + 1]
        result = score_market_from_closes(closes_upto, params=None)
        result["trade_date"] = td
        results.append(result)

        if (i + 1) % 50 == 0 or i == 0 or i == len(trading_dates) - 1:
            logger.info(
                f"  [{i+1}/{len(trading_dates)}] {td}: "
                f"grade={result['market_risk_level']}, "
                f"trend_gap={result['trend_gap']:.4f}, "
                f"score={result['market_composite_score']:.1f}"
            )

    return results


def _grade_summary(results: List[dict]) -> dict:
    total = len(results)
    counts = {"green": 0, "yellow": 0, "red": 0}
    for r in results:
        key = str(r.get("market_risk_level") or "yellow")
        if key not in counts:
            counts[key] = 0
        counts[key] += 1
    return {
        "total_days": total,
        "grade_counts": counts,
        "grade_pct": {
            k: (round(v / total * 100, 1) if total else 0.0) for k, v in counts.items()
        },
    }


def _save_results(results: List[dict], output_dir: Path) -> Path:
    rows = []
    for r in results:
        gap = r.get("trend_gap")
        rows.append({
            "trade_date": r["trade_date"],
            "grade": r.get("market_risk_level"),
            "trend_gap": round(gap, 6) if isinstance(gap, (int, float)) and np.isfinite(gap) else "",
            "score": round(float(r.get("market_composite_score") or 0.0), 2),
            "position_scale_factor": r.get("position_scale_factor"),
        })

    df = pd.DataFrame(rows)
    csv_path = output_dir / "light_detection.csv"
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    logger.info(f"✅ 灯色检测结果已保存: {csv_path}")

    summary = _grade_summary(results)
    logger.info("=" * 60)
    logger.info("灯色统计摘要:")
    for grade in ("green", "yellow", "red"):
        count = summary["grade_counts"].get(grade, 0)
        pct = summary["grade_pct"].get(grade, 0.0)
        logger.info(f"  {grade}: {count} 天 ({pct:.1f}%)")
    logger.info("=" * 60)

    return csv_path


def _plot_results(results: List[dict], output_dir: Path) -> Path:
    dates = [r["trade_date"] for r in results]
    gaps = [r.get("trend_gap") for r in results]
    grades = [str(r.get("market_risk_level") or "yellow") for r in results]

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(16, 10), sharex=True)

    colors = [_GRADE_COLORS.get(g, "#95a5a6") for g in grades]
    ax1.bar(range(len(dates)), gaps, color=colors, width=1.0, alpha=0.8)
    ax1.axhline(y=0, color="black", linestyle="-", alpha=0.3)
    ax1.set_ylabel("trend_gap (close/MA120 - 1)")
    ax1.set_title("Light color: HS300 close vs 120-day MA")
    ax1.grid(alpha=0.3)

    grade_vals = [_GRADE_LEVEL.get(g, 0) for g in grades]
    grade_colors = [_GRADE_COLORS.get(g, "#95a5a6") for g in grades]
    for i, (gv, c) in enumerate(zip(grade_vals, grade_colors)):
        ax2.bar(i, gv, color=c, width=1.0, alpha=0.8)
    ax2.set_ylabel("Grade (1=green, 0=yellow, -1=red)")
    ax2.set_xlabel("Trading Days")
    ax2.set_yticks([-1, 0, 1])
    ax2.set_yticklabels(["Red", "Yellow", "Green"])
    ax2.grid(alpha=0.3)

    tick_step = max(1, len(dates) // 15)
    tick_positions = list(range(0, len(dates), tick_step))
    tick_labels = [dates[i] for i in tick_positions]
    ax2.set_xticks(tick_positions)
    ax2.set_xticklabels(tick_labels, rotation=45, ha="right", fontsize=8)

    plt.tight_layout()
    plot_path = output_dir / "light_detection.png"
    fig.savefig(plot_path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    logger.info(f"✅ 灯色检测图表已保存: {plot_path}")
    return plot_path


async def run_light_detection(
    start_date: str,
    end_date: str,
    *,
    index_code: str = _DEFAULT_INDEX,
    plot: bool = False,
    output_dir: Path | None = None,
    init_db: bool = True,
) -> dict:
    """执行灯色检测并落盘；返回可写入 job.result 的摘要。"""
    if init_db:
        from zstock.common.utils import db_utils as db_module

        await db_module.db_manager.init_mongodb()

    if output_dir is None:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_dir = Path(__file__).resolve().parent / "output" / timestamp
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"灯色检测: {start_date} ~ {end_date}")
    logger.info(f"指数: {index_code}")
    logger.info(f"输出目录: {output_dir}")

    results = await _run_detection(start_date, end_date, index_code)
    if not results:
        raise RuntimeError("无检测结果")

    csv_path = _save_results(results, output_dir)
    plot_path = _plot_results(results, output_dir) if plot else None
    summary = _grade_summary(results)
    latest = results[-1]

    payload = {
        "ok": True,
        "kind": "light_detector",
        "start": start_date,
        "end": end_date,
        "index": index_code,
        "run_id": output_dir.name,
        "csv_name": csv_path.name,
        "plot_name": plot_path.name if plot_path else None,
        "total_days": summary["total_days"],
        "grade_counts": summary["grade_counts"],
        "grade_pct": summary["grade_pct"],
        "latest": {
            "trade_date": latest.get("trade_date"),
            "grade": latest.get("market_risk_level"),
            "trend_gap": latest.get("trend_gap"),
            "score": latest.get("market_composite_score"),
        },
        "preview": [
            {
                "trade_date": r.get("trade_date"),
                "grade": r.get("market_risk_level"),
                "trend_gap": r.get("trend_gap"),
                "score": r.get("market_composite_score"),
            }
            for r in results[-15:]
        ],
    }
    logger.info("✅ 灯色检测完成 run_id=%s", payload["run_id"])
    return payload


async def main(argv: list[str] | None = None) -> int:
    from zstock.common.logging_setup import setup_logging

    setup_logging("run_light_detector", console_fmt="%(message)s")
    parser = argparse.ArgumentParser(description="灯色检测 CLI")
    parser.add_argument("--start", required=True, help="开始日期 YYYY-MM-DD")
    parser.add_argument("--end", required=True, help="结束日期 YYYY-MM-DD")
    parser.add_argument("--index", default=_DEFAULT_INDEX, help=f"指数代码（默认 {_DEFAULT_INDEX}）")
    parser.add_argument("--plot", action="store_true", help="生成可视化图表")
    args = parser.parse_args(argv)

    try:
        await run_light_detection(
            args.start,
            args.end,
            index_code=args.index,
            plot=bool(args.plot),
            init_db=True,
        )
    except Exception as e:
        logging.error("灯色检测失败: %s", e)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
