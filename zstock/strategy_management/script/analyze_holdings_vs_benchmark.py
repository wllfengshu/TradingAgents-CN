"""只读分析脚本：从 night_bt 回测产出的 holdings CSV 重建个股持仓区间，
计算每笔持仓的实际涨跌幅，并与沪深300同期收益对比。

不修改任何策略代码/配置，只读 PostgreSQL 和已有 CSV 产出。

用法：
  python -m zstock.strategy_management.script.analyze_holdings_vs_benchmark \
      --holdings output/night_bt/year_2025/backtest_holdings_20261206_084447.csv \
      --label year_2025
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

INDEX_CODE = "399300"
# 国债/政金债/黄金等防御资产，不是选股结果，剔除出个股统计。
# 2026-12-13：银行(512800)重新加入行业 ETF 轮动池（取代移出的标普500
# 513500，见 book_codes.py 的改动说明），从这里移到 INDUSTRY_ETFS。
DEFENSE_CODES = {"511260", "511010", "511090", "511520", "518880"}
INDUSTRY_ETFS = {
    "159928", "512010", "512880", "512660", "512400", "512480",
    "515220", "561170", "561360", "512800",
}


def _reconstruct_holding_periods(holdings: pd.DataFrame) -> pd.DataFrame:
    """按 code 把连续出现的交易日聚合成一次持仓区间。

    holdings 需含列：trade_date, code, weight, entry_price, entry_date
    """
    holdings = holdings.copy()
    holdings["trade_date"] = pd.to_datetime(holdings["trade_date"])
    holdings = holdings.sort_values(["code", "trade_date"])

    periods: List[Dict] = []
    for code, grp in holdings.groupby("code"):
        grp = grp.sort_values("trade_date").reset_index(drop=True)
        dates = grp["trade_date"].tolist()
        # 用交易日序号的连续性切分区间（原始CSV已是逐个交易日快照，不含非交易日）
        start_idx = 0
        for i in range(1, len(dates) + 1):
            is_break = i == len(dates) or (dates[i] - dates[i - 1]).days > 7
            if is_break:
                seg = grp.iloc[start_idx:i]
                entry_row = seg.iloc[0]
                entry_price = entry_row.get("entry_price")
                # entry_price 可能在区间内第二行才写入（建仓次日才记录成交价），向后找第一个非空
                if pd.isna(entry_price):
                    nonnull = seg["entry_price"].dropna()
                    entry_price = nonnull.iloc[0] if len(nonnull) else None
                periods.append(
                    {
                        "code": code,
                        "first_seen": seg["trade_date"].iloc[0],
                        "last_seen": seg["trade_date"].iloc[-1],
                        "n_days": len(seg),
                        "entry_price": entry_price,
                        "max_weight": seg["weight"].max(),
                    }
                )
                start_idx = i
    return pd.DataFrame(periods)


async def _fetch_ohlcv_map(codes: List[str], start: str, end: str) -> Dict[str, pd.DataFrame]:
    from zstock.data_management.query_service import get_data_query_service

    qs = get_data_query_service()
    result = await qs.get_ohlcv_batch(codes, start, end, period="daily", batch_size=50)
    return result


async def main_async(holdings_path: str, label: str, out_csv: Optional[str]) -> None:
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database

    holdings = pd.read_csv(holdings_path)
    stock_holdings = holdings[~holdings["code"].astype(str).str.zfill(6).isin(
        DEFENSE_CODES | INDUSTRY_ETFS
    )].copy()
    stock_holdings["code"] = stock_holdings["code"].astype(str).str.zfill(6)

    periods = _reconstruct_holding_periods(stock_holdings)
    periods = periods[periods["entry_price"].notna() & (periods["entry_price"] > 0)]
    print(f"[{label}] 重建出 {len(periods)} 笔个股持仓区间（已剔除国债/行业ETF）")

    overall_start = periods["first_seen"].min().strftime("%Y-%m-%d")
    overall_end = (periods["last_seen"].max() + pd.Timedelta(days=10)).strftime("%Y-%m-%d")

    await init_zstock_database()
    try:
        codes = sorted(periods["code"].unique().tolist())
        ohlcv_map = await _fetch_ohlcv_map(codes, overall_start, overall_end)
        bench_map = await _fetch_ohlcv_map([INDEX_CODE], overall_start, overall_end)
        bench_df = bench_map.get(INDEX_CODE)
        if bench_df is not None:
            bench_df = bench_df.copy()
            bench_df["trade_date"] = pd.to_datetime(bench_df["trade_date"])
            bench_df = bench_df.sort_values("trade_date").set_index("trade_date")

        rows = []
        for _, row in periods.iterrows():
            code = row["code"]
            df = ohlcv_map.get(code)
            if df is None or df.empty:
                continue
            df = df.copy()
            df["trade_date"] = pd.to_datetime(df["trade_date"])
            df = df.sort_values("trade_date").set_index("trade_date")

            exit_date = row["last_seen"] + pd.Timedelta(days=1)
            future = df[df.index > row["last_seen"]]
            exit_price = future["close"].iloc[0] if len(future) else df["close"].iloc[-1]
            exit_date_actual = future.index[0] if len(future) else df.index[-1]

            entry_price = row["entry_price"]
            if entry_price is None or entry_price <= 0 or pd.isna(exit_price):
                continue
            stock_ret = float(exit_price) / float(entry_price) - 1.0

            bench_ret = None
            if bench_df is not None:
                bench_future = bench_df[bench_df.index >= row["first_seen"]]
                bench_exit = bench_df[bench_df.index >= exit_date_actual]
                if len(bench_future) and len(bench_exit):
                    b0 = float(bench_future["close"].iloc[0])
                    b1 = float(bench_exit["close"].iloc[0])
                    bench_ret = b1 / b0 - 1.0

            rows.append(
                {
                    "code": code,
                    "entry_date": row["first_seen"].strftime("%Y-%m-%d"),
                    "exit_date": exit_date_actual.strftime("%Y-%m-%d") if hasattr(exit_date_actual, "strftime") else str(exit_date_actual),
                    "hold_days": row["n_days"],
                    "entry_price": entry_price,
                    "exit_price": float(exit_price),
                    "stock_return": stock_ret,
                    "hs300_return": bench_ret,
                    "excess_return": (stock_ret - bench_ret) if bench_ret is not None else None,
                }
            )

        result_df = pd.DataFrame(rows)
        if result_df.empty:
            print(f"[{label}] 没有算出任何有效持仓区间收益")
            return

        n = len(result_df)
        win_rate = float((result_df["stock_return"] > 0).mean())
        avg_ret = float(result_df["stock_return"].mean())
        median_ret = float(result_df["stock_return"].median())
        valid_excess = result_df["excess_return"].dropna()
        avg_excess = float(valid_excess.mean()) if len(valid_excess) else None
        win_vs_bench = float((valid_excess > 0).mean()) if len(valid_excess) else None

        print(f"\n===== {label} 个股持仓收益统计（n={n}笔）=====")
        print(f"平均单笔收益: {avg_ret:.2%}  中位数: {median_ret:.2%}  胜率(>0): {win_rate:.1%}")
        if avg_excess is not None:
            print(f"平均相对沪深300超额收益: {avg_excess:.2%}  跑赢大盘比例: {win_vs_bench:.1%}  (有效对比 {len(valid_excess)} 笔)")
        print(f"平均持仓天数: {result_df['hold_days'].mean():.1f}")

        if out_csv:
            result_df.to_csv(out_csv, index=False, encoding="utf-8-sig")
            print(f"明细已保存: {out_csv}")
    finally:
        await close_zstock_database()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--holdings", required=True)
    parser.add_argument("--label", default="run")
    parser.add_argument("--out-csv", default=None)
    args = parser.parse_args(argv)
    asyncio.run(main_async(args.holdings, args.label, args.out_csv))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
