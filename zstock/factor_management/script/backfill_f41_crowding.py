"""补算 f41_sector_turnover_crowding，仅针对缺这个字段的历史日期（目前已知
是 2020/2021/2022，字段从 2023-01-03 才开始落库）。

不重新发明公式——直接复用生产代码 `SectorFactors.f41_sector_turnover_
crowding`，只是自己按日截断好 market_sector_ohlcv 喂给它，保证和生产
precompute_factors.py 算出来的值完全一致：
- 回看窗口取 400 个日历日（与 precompute_factors._preload_range_data 的
  max(lookback_days, 400) 一致，2026-12-14 起生产口径）；
- 板块成分股先按生产同一套 `_is_stock_code` 过滤（剔除指数类代码），
  否则会多算一个非股票成分的成交额，分位数会整体偏移。

验证口径（--verify-only）：必须拿"当前生产口径（400 日窗口）算出来的库值"
当基准。库里 2023-01-03 ~ 2026-12-11 的 f41 是 2026-12-14 修复前用约 82 个
交易日窗口算的旧口径，和现在的公式含义不同，不能当 ground truth；默认取
2026-12-14 之后的最新交易日比对。

f41 本身只需要板块汇总后的 amount（成交额）序列，不需要个股资金流/龙虎榜/
动量这些重计算，所以这里只拉 OHLCV，一次性聚合好全部板块的 amount 时间
序列，再按日切片调用生产函数——比跑完整 precompute_factors.py（逐股票
循环，之前测过很慢）快得多。

用法：
  # 先验证：对 2026-12-14 之后最新一个有库值的交易日算一次，和库值比对，不写库
  python -m zstock.factor_management.script.backfill_f41_crowding --verify-only
  # 也可显式指定日期（只接受 2026-12-14 及以后，之前是旧窗口口径）
  python -m zstock.factor_management.script.backfill_f41_crowding --verify-only --verify-date 2026-12-24

  # 验证通过后，正式补算并写入 2020-01-01~2022-12-31
  python -m zstock.factor_management.script.backfill_f41_crowding \
      --start 2020-01-01 --end 2022-12-31
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime, timedelta
from typing import Dict, List

import numpy as np
import pandas as pd

from zstock.common.logging_setup import setup_logging

logger = logging.getLogger(__name__)

# 和 precompute_factors.py 的 _preload_range_data 同一个理由：
# f41 需要 252 日滚动分位数，历史不够就恒为 NaN。
# 2026-12-14 起生产统一用 max(lookback_days, 400) 个日历日，这里保持一致。
LOOKBACK_CALENDAR_DAYS = 400
# 生产从这一天起改用 400 日窗口；此前的库值是旧 ~82 交易日窗口，不能用作验证基准。
PRODUCTION_WINDOW_FIX_DATE = "2026-12-14"


def _sector_stocks_filtered(sector_list) -> Dict[str, List[str]]:
    """板块 -> 成分股（按生产同一套 _is_stock_code 过滤，剔除指数类代码）。"""
    from zstock.factor_management.script.precompute_factors import _is_stock_code

    return {
        s["sector_code"]: [c for c in (s.get("stocks") or []) if c and _is_stock_code(c)]
        for s in (sector_list or [])
        if s.get("sector_code")
    }


async def _build_sector_amount_panel(
    qs, sector_stocks: Dict[str, List[str]], start: str, end: str
) -> pd.DataFrame:
    """一次性把全部板块的日度汇总成交额算出来（trade_date 为索引，列为
    sector_code），覆盖 [start, end] 整个区间，供后面按日切片复用。

    成分股 amount 求和的口径和 factors_sector.py::_aggregate_sectors_from_stocks
    一致：members = 这个板块里"有 OHLCV 数据"的成分股，直接求和各自的
    amount 列，不做任何去重/加权（一只股票同时属于多个板块时，在各自板块
    的汇总里都会被计入——和生产代码行为一致，不是这里引入的偏差）。
    """
    all_codes = sorted({c for codes in sector_stocks.values() for c in codes})
    logger.info("板块成分股去重后共 %d 只，开始批量拉取 OHLCV", len(all_codes))
    ohlcv_map = await qs.get_ohlcv_batch(all_codes, start, end, period="daily")
    logger.info("OHLCV 拉取完成：%d 只有数据", len(ohlcv_map or {}))

    amount_by_code: Dict[str, pd.Series] = {}
    for code, df in (ohlcv_map or {}).items():
        if df is None or df.empty or "amount" not in df.columns or "trade_date" not in df.columns:
            continue
        d = df.copy()
        d["trade_date"] = pd.to_datetime(d["trade_date"], errors="coerce")
        d = d.dropna(subset=["trade_date"])
        amt = pd.to_numeric(d["amount"], errors="coerce").fillna(0.0)
        amount_by_code[code] = pd.Series(amt.to_numpy(), index=d["trade_date"].to_numpy())

    sector_series: Dict[str, pd.Series] = {}
    for sector_code, codes in sector_stocks.items():
        members = [c for c in codes if c in amount_by_code]
        if not members:
            continue
        combined = pd.concat([amount_by_code[c] for c in members], axis=1)
        sector_series[sector_code] = combined.sum(axis=1, skipna=True)

    panel = pd.DataFrame(sector_series).sort_index()
    logger.info("板块 amount 面板：%d 个交易日 × %d 个板块", panel.shape[0], panel.shape[1])
    return panel


def _market_sector_ohlcv_asof(panel: pd.DataFrame, as_of: pd.Timestamp) -> Dict[str, pd.DataFrame]:
    """从全量面板里切出 <= as_of 的部分，包成
    SectorFactors.f41_sector_turnover_crowding 要的 {sector_code: DataFrame}
    形状（列名必须是 trade_date / amount，和生产代码的 DataFrame 列名一致）。"""
    sliced = panel.loc[panel.index <= as_of]
    out: Dict[str, pd.DataFrame] = {}
    for sector_code in sliced.columns:
        s = sliced[sector_code].dropna()
        if s.empty:
            continue
        out[sector_code] = pd.DataFrame({"trade_date": s.index, "amount": s.to_numpy()})
    return out


async def verify_against_real_value(qs, target_date: str) -> bool:
    """只对 target_date 这一天算一次 f41，和数据库里已经存的真实值比对。

    只能比对 2026-12-14 及以后的值：那是生产改成 400 日窗口后算出来的，
    和本脚本的窗口口径一致；更早的库值是旧 ~82 交易日窗口的结果，统计
    含义不同，必然对不上。
    """
    if target_date < PRODUCTION_WINDOW_FIX_DATE:
        logger.error(
            "验证日 %s 早于 %s：那之前的 f41 是旧窗口（~82 交易日）口径，不能作为基准，"
            "请用 --verify-date 指定 %s 及以后的交易日",
            target_date, PRODUCTION_WINDOW_FIX_DATE, PRODUCTION_WINDOW_FIX_DATE,
        )
        return False
    from zstock.factor_management.factors_sector import SectorFactors

    sector_list, _ = await qs.get_sector_list()
    sector_stocks = _sector_stocks_filtered(sector_list)

    window_start = (
        datetime.strptime(target_date, "%Y-%m-%d") - timedelta(days=LOOKBACK_CALENDAR_DAYS)
    ).strftime("%Y-%m-%d")
    panel = await _build_sector_amount_panel(qs, sector_stocks, window_start, target_date)

    as_of = pd.Timestamp(target_date)
    market_sector_ohlcv = _market_sector_ohlcv_asof(panel, as_of)
    computed = SectorFactors.f41_sector_turnover_crowding(market_sector_ohlcv, window=252)

    from zstock.data_management.stores import factor_store

    real_docs = await factor_store.factor_sector_rows(target_date)
    real_map = {d["sector_code"]: d["f41_sector_turnover_crowding"] for d in real_docs}

    common = set(computed) & set(real_map)
    logger.info(
        "验证日 %s：算出 %d 个板块，真实值有 %d 个板块，交集 %d 个",
        target_date, len(computed), len(real_map), len(common),
    )
    if not common:
        logger.error("没有可比对的板块，验证失败")
        return False

    diffs = []
    for sc in common:
        a, b = computed[sc], real_map[sc]
        if (a is None or (isinstance(a, float) and np.isnan(a))) and (
            b is None or (isinstance(b, float) and np.isnan(b))
        ):
            continue
        if a is None or b is None:
            diffs.append((sc, a, b))
            continue
        if abs(float(a) - float(b)) > 1e-6:
            diffs.append((sc, a, b))

    if diffs:
        logger.error("有 %d 个板块的值不一致，举例：%s", len(diffs), diffs[:10])
        return False
    logger.info("✅ 全部 %d 个可比板块的值完全一致（误差 < 1e-6）", len(common))
    return True


async def backfill_range(qs, start: str, end: str) -> None:
    from zstock.factor_management.factors_sector import SectorFactors

    sector_list, _ = await qs.get_sector_list()
    sector_stocks = _sector_stocks_filtered(sector_list)

    window_start = (
        datetime.strptime(start, "%Y-%m-%d") - timedelta(days=LOOKBACK_CALENDAR_DAYS)
    ).strftime("%Y-%m-%d")
    panel = await _build_sector_amount_panel(qs, sector_stocks, window_start, end)

    from zstock.data_management.stores import factor_store

    trade_dates = await factor_store.factor_trade_dates("factor_sector", start, end)
    logger.info("共 %d 个交易日需要补算", len(trade_dates))

    total_updates = 0
    for idx, td in enumerate(trade_dates, start=1):
        as_of = pd.Timestamp(td)
        market_sector_ohlcv = _market_sector_ohlcv_asof(panel, as_of)
        computed = SectorFactors.f41_sector_turnover_crowding(market_sector_ohlcv, window=252)
        if not computed:
            continue
        total_updates += await factor_store.set_factor_sector_field(
            td, "f41_sector_turnover_crowding", computed
        )
        if idx % 20 == 0 or idx == len(trade_dates):
            logger.info("进度 %d/%d（%s），累计更新 %d 条", idx, len(trade_dates), td, total_updates)

    logger.info("✅ 补算完成：%d 个交易日，累计更新 %d 条文档", len(trade_dates), total_updates)


async def async_main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument(
        "--verify-date",
        default="",
        help="验证基准日；留空取 %s 之后最新一个有 factor_sector 的交易日" % PRODUCTION_WINDOW_FIX_DATE,
    )
    parser.add_argument("--start", default="2020-01-01")
    parser.add_argument("--end", default="2022-12-31")
    args = parser.parse_args()

    setup_logging("backfill_f41_crowding", console_fmt="%(message)s")

    from zstock.common.utils.db_utils import init_zstock_database, close_zstock_database
    from zstock.data_management.query_service import get_data_query_service

    await init_zstock_database()
    try:
        qs = get_data_query_service()
        if args.verify_only:
            verify_date = args.verify_date
            if not verify_date:
                from zstock.data_management.stores import factor_store

                dates = await factor_store.factor_trade_dates(
                    "factor_sector", PRODUCTION_WINDOW_FIX_DATE, "2099-12-31"
                )
                if not dates:
                    logger.error("找不到 %s 之后的 factor_sector 日期，无法验证", PRODUCTION_WINDOW_FIX_DATE)
                    return 1
                verify_date = dates[-1]
            ok = await verify_against_real_value(qs, verify_date)
            return 0 if ok else 1
        await backfill_range(qs, args.start, args.end)
        return 0
    finally:
        await close_zstock_database()


def main() -> int:
    return asyncio.run(async_main())


if __name__ == "__main__":
    sys.exit(main())
