"""研究脚本（非生产因子，不接入任何 pipeline）：ETF 轮动候选新因子的 IC 检验。

背景：行业 ETF 轮动池（book_codes.INDUSTRY_ETFS）只有 10 只标的，用
factor_evaluation.py 那套"每天横截面排序"的 IC 方法不可靠——横截面只有 10 个
观测，稍微缺几个数据点就跌破最小样本量。这里改用"面板 IC"：把所有
(交易日, 标的) 观测对池化在一起，直接算因子值和前瞻收益的 Spearman 相关，
样本量 = 交易日数 × 10，足够算出有统计意义的结果。

候选因子（只用 OHLCV，和现有 etf_mom/etf_rel_strength/etf_vol 同一个数据源，
不依赖任何还没接入的新数据）：
  1. mom_vol_adj = etf_mom / etf_vol（风险调整动量，类似滚动 Sharpe）
  2. trend_consistency = 窗口内上涨天数占比（过滤靠少数几天跳空堆出来的
     动量，偏爱平稳爬升）

和生产现有因子 etf_mom（纯动量）放在同一张表里对比，同一套前瞻收益口径，
避免"新因子看起来好"只是因为评测口径选得有利。

用法：
  python -m zstock.factor_management.script.research_etf_rotation_ic
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
from scipy import stats

from zstock.common.book_codes import INDEX_CODE, INDUSTRY_ETFS
from zstock.common.logging_setup import setup_logging
from zstock.factor_management.factors_etf import EtfFactors

logger = logging.getLogger(__name__)

_MOM_WINDOW = 20
_VOL_WINDOW = 20
_FORWARD_WINDOWS = (10, 20)
_YEARS = (2023, 2024, 2025, 2026)


def _trend_consistency(series: List[float], i: int, window: int) -> Optional[float]:
    """窗口内上涨天数占比（不是 etf_vol 那种离散度，是方向稳定性）。"""
    if i - window < 0 or i >= len(series):
        return None
    chunk = series[i - window : i + 1]
    if any(v is None or v <= 0 for v in chunk):
        return None
    ups = sum(1 for k in range(1, len(chunk)) if chunk[k] > chunk[k - 1])
    return ups / float(window)


_skip_momentum = EtfFactors.etf_mom_skip  # 2026-12-12：已注册成生产因子，不再本地重复实现


async def _load_all_closes(start: str, end: str) -> Dict[str, List[float]]:
    from zstock.common.utils.common_utils import normalize_code
    from zstock.data_management.query_service import get_data_query_service

    qs = get_data_query_service()
    codes = [INDEX_CODE, *INDUSTRY_ETFS]
    frames = await qs.get_ohlcv_batch(list(codes), start, end, period="daily")
    out: Dict[str, List[float]] = {}
    out_dates: Dict[str, List[str]] = {}
    for code, frame in (frames or {}).items():
        if frame is None or getattr(frame, "empty", True) or "close" not in frame.columns:
            continue
        view = frame.sort_values("trade_date") if "trade_date" in frame.columns else frame
        closes, dates = [], []
        for _, row in view.iterrows():
            try:
                px = float(row["close"])
            except (TypeError, ValueError):
                continue
            if px > 0:
                closes.append(px)
                dates.append(str(row.get("trade_date", ""))[:10])
        if closes:
            out[normalize_code(str(code))] = closes
            out_dates[normalize_code(str(code))] = dates
    return out, out_dates


def _build_panel_rows(
    closes: Dict[str, List[float]],
    dates: Dict[str, List[str]],
    index_code: str,
    forward_window: int,
) -> pd.DataFrame:
    """对每只 ETF，逐日算三个候选因子 + 前瞻收益，拼成长表。"""
    rows = []
    index_series = closes.get(index_code) or []
    max_lookback = max(_MOM_WINDOW, _VOL_WINDOW, 120 + 10)
    for code in INDUSTRY_ETFS:
        series = closes.get(code)
        day_list = dates.get(code)
        if not series or not day_list:
            continue
        n = len(series)
        for i in range(n):
            if i - max_lookback < 0:
                continue
            if i + forward_window >= n:
                continue
            etf_mom = EtfFactors.etf_mom(series, i, _MOM_WINDOW)
            etf_vol = EtfFactors.etf_vol(series, i, _VOL_WINDOW)
            trend = _trend_consistency(series, i, _MOM_WINDOW)
            mom_60_skip5 = _skip_momentum(series, i, formation=60, skip=5)
            mom_120_skip10 = _skip_momentum(series, i, formation=120, skip=10)
            if etf_mom is None or etf_vol is None or trend is None:
                continue
            if etf_vol <= 1e-6:
                continue
            mom_vol_adj = etf_mom / etf_vol
            fwd_ret = series[i + forward_window] / series[i] - 1.0
            rows.append(
                {
                    "date": day_list[i],
                    "code": code,
                    "etf_mom": etf_mom,
                    "mom_vol_adj": mom_vol_adj,
                    "trend_consistency": trend,
                    "mom_60_skip5": mom_60_skip5,
                    "mom_120_skip10": mom_120_skip10,
                    "fwd_ret": fwd_ret,
                }
            )
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows)


def _panel_ic(df: pd.DataFrame, factor_col: str) -> Dict[str, float]:
    """池化 (日期,代码) 全量样本算 Spearman IC，附加按日横截面 IC 的均值/win率
    作为交叉验证——两种口径都看，避免单一口径的偶然性。"""
    sub = df[[factor_col, "fwd_ret"]].dropna()
    if len(sub) < 30:
        return {"n": len(sub), "pooled_rank_ic": float("nan"), "pooled_p": float("nan")}
    rank_ic, p = stats.spearmanr(sub[factor_col], sub["fwd_ret"])

    daily_ics = []
    for _, g in df.groupby("date"):
        gg = g[[factor_col, "fwd_ret"]].dropna()
        if len(gg) < 5 or gg[factor_col].nunique() < 2:
            continue
        ic, _ = stats.spearmanr(gg[factor_col], gg["fwd_ret"])
        if np.isfinite(ic):
            daily_ics.append(ic)
    daily_mean = float(np.mean(daily_ics)) if daily_ics else float("nan")
    daily_win = float(np.mean([x > 0 for x in daily_ics])) if daily_ics else float("nan")

    return {
        "n": len(sub),
        "pooled_rank_ic": float(rank_ic),
        "pooled_p": float(p),
        "daily_ic_mean": daily_mean,
        "daily_ic_win_ratio": daily_win,
        "daily_ic_days": len(daily_ics),
    }


async def async_main() -> int:
    setup_logging("research_etf_rotation_ic", console_fmt="%(message)s")

    from zstock.common.utils.db_utils import init_zstock_database, close_zstock_database

    await init_zstock_database()
    try:
        # 覆盖 2023 年初到现在，前面多留 400 天做动量/波动窗口的历史缓冲。
        start = "2022-06-01"
        end = "2026-12-11"
        logger.info("拉取 ETF 池 + 指数 OHLCV（%s ~ %s）", start, end)
        closes, dates = await _load_all_closes(start, end)
        logger.info(
            "拿到 %d 个代码的收盘序列：%s", len(closes), {k: len(v) for k, v in closes.items()}
        )

        results = []
        for year in _YEARS:
            y_start, y_end = f"{year}-01-01", f"{year}-12-31"
            for fwd in _FORWARD_WINDOWS:
                # 按年切片：只取该年落地的交易日，forward_ret 窗口向后看，
                # 不跨年污染（2026 只到 12-11，用实际数据长度自然截断）。
                panel = _build_panel_rows(closes, dates, INDEX_CODE, fwd)
                if panel.empty:
                    continue
                panel_y = panel[(panel["date"] >= y_start) & (panel["date"] <= y_end)]
                if panel_y.empty:
                    logger.warning("%s 年（fwd=%d）无样本，跳过", year, fwd)
                    continue
                for factor_col in (
                    "etf_mom",
                    "mom_vol_adj",
                    "trend_consistency",
                    "mom_60_skip5",
                    "mom_120_skip10",
                ):
                    stat = _panel_ic(panel_y, factor_col)
                    stat.update({"year": year, "fwd": fwd, "factor": factor_col})
                    results.append(stat)

        print("\n\n################ ETF 轮动候选因子 面板 IC 检验结果 ################")
        header = (
            f"{'year':<6}{'fwd':<5}{'factor':<20}{'n':<8}{'pooled_IC':<12}"
            f"{'pooled_p':<10}{'daily_IC_mean':<15}{'daily_win%':<12}"
        )
        print(header)
        for r in results:
            print(
                f"{r['year']:<6}{r['fwd']:<5}{r['factor']:<20}{r['n']:<8}"
                f"{r['pooled_rank_ic']:<12.4f}{r['pooled_p']:<10.4f}"
                f"{r.get('daily_ic_mean', float('nan')):<15.4f}"
                f"{r.get('daily_ic_win_ratio', float('nan')) * 100:<12.1f}"
            )
        return 0
    finally:
        await close_zstock_database()


def main() -> int:
    return asyncio.run(async_main())


if __name__ == "__main__":
    sys.exit(main())
