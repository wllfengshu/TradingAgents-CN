"""研究脚本（非生产因子，不接入任何 pipeline）：ΔROE（同比）信号检验。

目的：在把 ΔROE 真正接入 dragon 层打分之前，先用 2024/2025 两个**没有被本次
调参动过**的年份做样本外 IC 检验，判断这个因子是否值得投入"改代码 + 重跑
预计算 + 回测"的完整工程量。只有 IC 明显非零才值得继续；否则直接记录结论,
省掉几小时的预计算重跑。

方法：
1. 从 zstock_fundamental_pershare 按 code 取 (ann_date, roe) 时间序列。
2. 对每条记录，找同一只股票 320~410 天前最近的一条记录，算同比差
   ΔROE = roe_t - roe_{t-1y}（这是标准的"去年同期"对比，不是环比，避免被
   季节性的 Q1/Q4 累计口径差异污染）。
3. 按公告日 forward-fill 到每个交易日（PIT：只用公告日已经披露的最新值）。
4. 复用 factor_evaluation.py::FactorEvaluation 的 _calc_ic_series /
   _calc_ic_summary（和生产因子测评同一套 IC 计算逻辑，不另起一套口径）。

用法：
  python -m zstock.factor_management.script.research_roe_yoy_ic
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import datetime, timedelta
from typing import Dict, List

import numpy as np
import pandas as pd

from zstock.common.logging_setup import setup_logging

logger = logging.getLogger(__name__)

_YOY_MIN_DAYS = 320
_YOY_MAX_DAYS = 410


def _compute_roe_yoy_by_code(pershare_docs: List[Dict]) -> pd.DataFrame:
    """返回长表 [code, ann_date, roe_yoy]，ann_date 为该次 ΔROE 的生效日。"""
    by_code: Dict[str, List[tuple]] = {}
    for d in pershare_docs:
        code = d.get("code")
        ann = d.get("ann_date")
        roe = d.get("roe")
        if not code or not ann or roe is None:
            continue
        try:
            roe_f = float(roe)
        except (TypeError, ValueError):
            continue
        if not np.isfinite(roe_f):
            continue
        by_code.setdefault(code, []).append((str(ann), roe_f))

    rows = []
    for code, records in by_code.items():
        records.sort(key=lambda x: x[0])
        dates = [datetime.strptime(r[0], "%Y-%m-%d") for r in records]
        roes = [r[1] for r in records]
        n = len(records)
        for i in range(n):
            target_lo = dates[i] - timedelta(days=_YOY_MAX_DAYS)
            target_hi = dates[i] - timedelta(days=_YOY_MIN_DAYS)
            # 从后往前找最近落在 [target_lo, target_hi] 区间的一条（同比，不是环比）。
            best_j = None
            for j in range(i - 1, -1, -1):
                if dates[j] < target_lo:
                    break
                if target_lo <= dates[j] <= target_hi:
                    best_j = j
                    break
            if best_j is None:
                continue
            rows.append(
                {
                    "code": code,
                    "ann_date": records[i][0],
                    "roe_yoy": roes[i] - roes[best_j],
                }
            )
    return pd.DataFrame(rows)


def _build_daily_panel(
    yoy_long: pd.DataFrame, trade_dates: List[str]
) -> pd.DataFrame:
    """把 [code, ann_date, roe_yoy] 长表按公告日 forward-fill 到每个交易日。"""
    if yoy_long.empty:
        return pd.DataFrame(index=pd.to_datetime(trade_dates))
    idx = pd.to_datetime(sorted(trade_dates))
    panel = {}
    for code, g in yoy_long.groupby("code"):
        g = g.sort_values("ann_date")
        s = pd.Series(
            g["roe_yoy"].to_numpy(), index=pd.to_datetime(g["ann_date"])
        )
        # 公告当天才生效：reindex 到交易日历后 ffill，当天之前永远是 NaN。
        s2 = s.reindex(s.index.union(idx)).sort_index().ffill().reindex(idx)
        panel[code] = s2.to_numpy()
    return pd.DataFrame(panel, index=idx)


async def _run_year(year: int, db, FactorEvaluation) -> pd.Series:
    start = f"{year}-01-01"
    end = f"{year}-12-31"

    logger.info("拉取全市场 roe 历史（截至 %s）", end)
    pershare_docs = await db.query(
        "zstock_fundamental_pershare",
        {"ann_date": {"$lte": end}, "roe": {"$ne": None}},
        projection={"_id": 0, "code": 1, "ann_date": 1, "roe": 1},
    )
    logger.info("共 %d 条 pershare 记录", len(pershare_docs))

    yoy_long = _compute_roe_yoy_by_code(pershare_docs)
    # 只保留生效日落在本年区间内的 ΔROE 记录（样本外窗口本身）。
    yoy_long = yoy_long[(yoy_long["ann_date"] >= start) & (yoy_long["ann_date"] <= end)]
    logger.info("%s 年内落地 %d 条 ΔROE 记录，覆盖 %d 只股票", year, len(yoy_long), yoy_long["code"].nunique())
    if yoy_long.empty:
        logger.warning("%s 年无 ΔROE 数据，跳过", year)
        return pd.Series(dtype=float)

    stock_info = await db.query(
        "zstock_stock_info",
        {},
        projection={"_id": 0, "code": 1, "is_st": 1, "is_mainboard": 1},
    )
    valid_codes = {
        d["code"]
        for d in stock_info
        if d.get("code") and not d.get("is_st") and d.get("is_mainboard")
    }
    yoy_long = yoy_long[yoy_long["code"].isin(valid_codes)]
    codes = sorted(yoy_long["code"].unique())
    logger.info("过滤 ST/非主板后剩 %d 只股票", len(codes))
    if len(codes) < 30:
        logger.warning("%s 年可用股票数过少（%d），跳过", year, len(codes))
        return pd.Series(dtype=float)

    ohlcv_docs = await db.query(
        "zstock_ohlcv",
        {
            "code": {"$in": codes},
            "trade_date": {"$gte": start, "$lte": end},
            "period": "D",
        },
        projection={"_id": 0, "trade_date": 1},
    )
    trade_dates = sorted({d["trade_date"] for d in ohlcv_docs})
    logger.info("%s 年共 %d 个交易日", year, len(trade_dates))
    if len(trade_dates) < 30:
        logger.warning("%s 年交易日过少，跳过", year)
        return pd.Series(dtype=float)

    factor_panel = _build_daily_panel(yoy_long, trade_dates)
    factor_panel = factor_panel.dropna(axis=1, how="all")
    codes = list(factor_panel.columns)
    logger.info("因子面板：%d 交易日 × %d 标的", factor_panel.shape[0], len(codes))

    fe = FactorEvaluation(start, end, period=20, invert_negative=False)
    await fe._init_services()
    price_panels = await fe.load_price_panel(codes)
    if not price_panels:
        logger.warning("%s 年价格面板为空，跳过", year)
        return pd.Series(dtype=float)
    common = factor_panel.columns.intersection(price_panels["close"].columns)
    factor_panel = factor_panel[common]

    ic_series = fe._calc_ic_series(factor_panel, price_panels, period=20)
    summary = fe._calc_ic_summary(ic_series)
    return summary


async def async_main() -> int:
    setup_logging("research_roe_yoy_ic", console_fmt="%(message)s")
    from zstock.common.utils.db_utils import init_zstock_database, close_zstock_database
    from zstock.data_management.query_service import get_data_query_service
    from zstock.factor_management.script.factor_evaluation import FactorEvaluation

    await init_zstock_database()
    try:
        db = get_data_query_service()
        results = {}
        for year in (2024, 2025):
            summary = await _run_year(year, db, FactorEvaluation)
            results[year] = summary
            logger.info("=== %s 年 ΔROE(同比) IC 汇总 ===\n%s", year, summary.to_string())

        print("\n\n################ ΔROE(同比) 样本外 IC 检验结果 ################")
        for year, summary in results.items():
            if summary.empty:
                print(f"{year}: 无结果（数据不足）")
                continue
            print(
                f"{year}: IC_Mean={summary['IC_Mean']:.4f}  Rank_IC_Mean={summary['Rank_IC_Mean']:.4f}  "
                f"Rank_ICIR={summary['Rank_ICIR']:.4f}  IC_Positive_Ratio={summary['IC_Positive_Ratio']:.2f}  "
                f"p={summary['IC_p_value']:.4f}  N={int(summary['N_Periods'])}"
            )
        return 0
    finally:
        await close_zstock_database()


def main() -> int:
    return asyncio.run(async_main())


if __name__ == "__main__":
    sys.exit(main())
