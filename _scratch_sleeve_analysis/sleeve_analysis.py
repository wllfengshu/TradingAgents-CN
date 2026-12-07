"""只读分析脚本：拆分 股票仓/行业ETF仓/低波仓 的逐日贡献、互补性、反事实等。

不修改 zstock 下任何文件。只读 CSV + MongoDB OHLCV。

用法 (必须用 -I 跑，避免当前目录脚本污染)：
  python -I E:\TradingAgents-CN\_scratch_sleeve_analysis\sleeve_analysis.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Dict, List

import numpy as np
import pandas as pd

PROJECT_ROOT = Path("E:/TradingAgents-CN")
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# ---------------- 仓位代码分类 ----------------
INDUSTRY_ETFS = {"159928", "512010", "512880", "512660", "512400", "512800", "512480"}
LOW_VOL_FIXED = {"511090", "511260"}  # 30年国债, 10年国债 (固定70%)
LOW_VOL_SLEEVE_OPTIONS = {"518880", "512800", "511520"}  # 黄金/银行/政金债 (趋势择一30%)
LOW_VOL_CODES = LOW_VOL_FIXED | LOW_VOL_SLEEVE_OPTIONS  # 511090,511260,518880,512800,511520
INDEX_CODE = "399300"

# 512800 归属处理方案：
#   512800 同时是"行业ETF轮动候选池"的一员，也是"低波仓30%趋势择一"的候选之一。
#   合并后的 holdings CSV 对同一个 trade_date 下的 512800 只有一行 weight(两来源已加总，无来源标签)，
#   从现有数据/代码的合并逻辑(sleeve_combine.combine_by_light 对 industry 和 low_vol 都是先 _fit/_fill
#   再 _add 简单相加，没有保留来源字段)上，确认【不可逆向区分】。
#   采用保守方案：512800 全部归入"行业ETF仓"统计。理由见最终报告。
BANK_CODE = "512800"
ATTRIBUTE_BANK_TO = "industry_etf"  # 'industry_etf' or 'low_vol'

DATASETS = {
    "year_2025": {
        "holdings": r"E:\TradingAgents-CN\zstock\strategy_management\script\output\night_bt\year_2025\backtest_holdings_20261206_164458.csv",
        "trades": r"E:\TradingAgents-CN\zstock\strategy_management\script\output\night_bt\year_2025\backtest_trades_20261206_164458.csv",
        "curve": r"E:\TradingAgents-CN\zstock\strategy_management\script\output\night_bt\year_2025\backtest_curve_20261206_164458.csv",
    },
    "year_2026": {
        "holdings": r"E:\TradingAgents-CN\zstock\strategy_management\script\output\night_bt\year_2026\backtest_holdings_20261206_163549.csv",
        "trades": r"E:\TradingAgents-CN\zstock\strategy_management\script\output\night_bt\year_2026\backtest_trades_20261206_163549.csv",
        "curve": r"E:\TradingAgents-CN\zstock\strategy_management\script\output\night_bt\year_2026\backtest_curve_20261206_163549.csv",
    },
}

OUT_DIR = Path("E:/TradingAgents-CN/_scratch_sleeve_analysis")


def classify(code: str) -> str:
    code = str(code).zfill(6)
    if code == BANK_CODE:
        return ATTRIBUTE_BANK_TO
    if code in INDUSTRY_ETFS:
        return "industry_etf"
    if code in LOW_VOL_CODES:
        return "low_vol"
    return "stock"


async def _fetch_ohlcv_map(codes: List[str], start: str, end: str) -> Dict[str, pd.DataFrame]:
    from zstock.data_management.query_service import get_data_query_service

    qs = get_data_query_service()
    result = await qs.get_ohlcv_batch(codes, start, end, period="daily", batch_size=50)
    return result


def build_sleeve_weight_timeseries(holdings: pd.DataFrame) -> pd.DataFrame:
    """每个 trade_date 下三类仓位权重合计 + cash。"""
    h = holdings.copy()
    h["code"] = h["code"].astype(str).str.zfill(6)
    h["sleeve"] = h["code"].map(classify)
    pivot = h.groupby(["trade_date", "sleeve"])["weight"].sum().unstack(fill_value=0.0)
    for col in ["stock", "industry_etf", "low_vol"]:
        if col not in pivot.columns:
            pivot[col] = 0.0
    pivot["total"] = pivot[["stock", "industry_etf", "low_vol"]].sum(axis=1)
    pivot["cash"] = 1.0 - pivot["total"]
    pivot = pivot.sort_index()
    return pivot


async def build_code_returns(holdings: pd.DataFrame, label: str) -> pd.DataFrame:
    """批量查询 holdings 里出现过的所有 code 的日线，算出 pct_change 收益率矩阵
    (index=trade_date, columns=code)。"""
    codes = sorted(holdings["code"].astype(str).str.zfill(6).unique().tolist())
    start = (pd.to_datetime(holdings["trade_date"].min()) - pd.Timedelta(days=15)).strftime("%Y-%m-%d")
    end = (pd.to_datetime(holdings["trade_date"].max()) + pd.Timedelta(days=15)).strftime("%Y-%m-%d")
    ohlcv_map = await _fetch_ohlcv_map(codes, start, end)
    print(f"[{label}] 查到 {len(ohlcv_map)}/{len(codes)} 个代码的OHLCV")
    missing = set(codes) - set(ohlcv_map.keys())
    if missing:
        print(f"[{label}] 缺OHLCV的代码: {sorted(missing)}")

    close_frames = {}
    for code, df in ohlcv_map.items():
        if df is None or df.empty:
            continue
        df = df.copy()
        df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
        df = df.drop_duplicates("trade_date").set_index("trade_date")["close"].astype(float)
        close_frames[code] = df
    close_mat = pd.DataFrame(close_frames).sort_index()
    ret_mat = close_mat.pct_change()
    return ret_mat, close_mat


def align_weights_to_returns(holdings: pd.DataFrame, trade_dates: List[str]) -> pd.DataFrame:
    """构建 code x trade_date 权重矩阵 (wide)。"""
    h = holdings.copy()
    h["code"] = h["code"].astype(str).str.zfill(6)
    wide = h.pivot_table(index="trade_date", columns="code", values="weight", aggfunc="sum", fill_value=0.0)
    wide = wide.reindex(trade_dates, fill_value=0.0)
    return wide


async def analyze_one(label: str, paths: Dict[str, str]) -> Dict:
    holdings = pd.read_csv(paths["holdings"])
    holdings["trade_date"] = pd.to_datetime(holdings["trade_date"]).dt.strftime("%Y-%m-%d")
    trades = pd.read_csv(paths["trades"])
    trades["trade_date"] = pd.to_datetime(trades["trade_date"]).dt.strftime("%Y-%m-%d")
    curve = pd.read_csv(paths["curve"])
    curve["date"] = pd.to_datetime(curve["date"]).dt.strftime("%Y-%m-%d")

    trade_dates = sorted(holdings["trade_date"].unique().tolist())
    print(f"\n========== {label}: {len(trade_dates)} 个交易日 ({trade_dates[0]} ~ {trade_dates[-1]}) ==========")

    # Step 1: sleeve weight time series
    sleeve_w = build_sleeve_weight_timeseries(holdings)
    sleeve_w = sleeve_w.reindex(trade_dates, fill_value=0.0)

    # sanity check vs trades csv n_holdings (just print a quick comparison for a few rows, not required to match)
    merged_check = sleeve_w.join(trades.set_index("trade_date")[["n_holdings", "market_grade", "regime"]])
    red_days = merged_check[merged_check["market_grade"] == "red"]
    if len(red_days):
        red_stock_etf_sum = red_days[["stock", "industry_etf"]].sum().sum()
        print(f"[{label}] red灯交易日数={len(red_days)}, 期间股票+ETF仓合计权重应为0, 实际合计={red_stock_etf_sum:.6f}")

    # Step 2: fetch OHLCV & compute code-level returns
    import zstock.data_management.query_service as _qs_mod  # noqa
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database

    await init_zstock_database()
    try:
        ret_mat, close_mat = await build_code_returns(holdings, label)
    finally:
        await close_zstock_database()

    weight_wide = align_weights_to_returns(holdings, trade_dates)
    # align return matrix to trade_dates too (the ret_mat index is full calendar OHLCV dates incl.
    # possibly extra dates outside trade_dates; we only need values ON trade_dates since ret_mat[t]
    # = close[t]/close[t-1]-1 using consecutive rows in the OHLCV df, which for liquid ETFs/stocks on
    # trading days should match the trade_dates calendar used by the backtester).
    ret_on_td = ret_mat.reindex(trade_dates)

    codes_all = sorted(set(weight_wide.columns) | set(ret_on_td.columns))
    weight_wide = weight_wide.reindex(columns=codes_all, fill_value=0.0)
    ret_on_td = ret_on_td.reindex(columns=codes_all)

    # alignment assumption: weight on trade_date T is the TARGET weight established at T's rebalance
    # (holdings CSV row for T = post-rebalance book), and that weight earns the price return realized
    # from T's close to T+1's close (confirmed via backtester.py: day T first marks LAST holdings to
    # market using T's return, THEN rebalances and records the NEW target as T's row). So contribution
    # realized on T+1 = weight(T) * return(T -> T+1), i.e. shift weight forward by 1 day to align with return.
    weight_shifted = weight_wide.shift(1)  # weight_shifted.loc[T] = weight set at T-1, used for return T-1->T

    contrib_per_code = weight_shifted * ret_on_td.fillna(0.0)
    # restrict to codes with any nonzero weight ever (avoid phantom small numerical noise)
    contrib_per_code = contrib_per_code.fillna(0.0)

    code_to_sleeve = {c: classify(c) for c in codes_all}
    sleeve_daily_contrib = pd.DataFrame(index=trade_dates)
    for sleeve in ["stock", "industry_etf", "low_vol"]:
        cols = [c for c, s in code_to_sleeve.items() if s == sleeve]
        sleeve_daily_contrib[sleeve] = contrib_per_code[cols].sum(axis=1) if cols else 0.0
    sleeve_daily_contrib["total_contrib"] = sleeve_daily_contrib[["stock", "industry_etf", "low_vol"]].sum(axis=1)

    # Step: numeric validation vs curve.csv daily_return
    curve_idx = curve.set_index("date")["daily_return"]
    curve_aligned = curve_idx.reindex(trade_dates)
    diff = sleeve_daily_contrib["total_contrib"] - curve_aligned
    mae = diff.abs().mean()
    max_abs_err = diff.abs().max()
    max_abs_err_date = diff.abs().idxmax() if len(diff.dropna()) else None

    # cumulative compare
    cum_from_contrib = (1.0 + sleeve_daily_contrib["total_contrib"].fillna(0.0)).cumprod()
    equity_curve = curve.set_index("date")["equity"].reindex(trade_dates)
    equity_from_curve_total_return = equity_curve.iloc[-1] / equity_curve.iloc[0] - 1.0 if len(equity_curve.dropna()) else None
    total_return_from_contrib = cum_from_contrib.iloc[-1] - 1.0

    # Step 3: annual sleeve contributions (compound / simple)
    sleeve_cum = {}
    for sleeve in ["stock", "industry_etf", "low_vol"]:
        s = sleeve_daily_contrib[sleeve].fillna(0.0)
        compound = (1.0 + s).prod() - 1.0
        simple_sum = s.sum()
        sleeve_cum[sleeve] = {"compound_return": compound, "simple_sum_return": simple_sum}

    total_compound = (1.0 + sleeve_daily_contrib["total_contrib"].fillna(0.0)).prod() - 1.0

    # utilization (avg weight)
    utilization = {
        "stock": sleeve_w["stock"].mean(),
        "industry_etf": sleeve_w["industry_etf"].mean(),
        "low_vol": sleeve_w["low_vol"].mean(),
        "cash": sleeve_w["cash"].mean(),
    }

    # Step 4: low-vol sleeve standalone performance (100% allocated, i.e. weights WITHIN low-vol normalized to 1)
    low_vol_codes_cols = [c for c, s in code_to_sleeve.items() if s == "low_vol"]
    low_vol_weight_within = weight_wide[low_vol_codes_cols].div(
        weight_wide[low_vol_codes_cols].sum(axis=1).replace(0, np.nan), axis=0
    )
    # For days where low-vol weight sum is 0 (shouldn't happen since low-vol always gets filled to 100% in red
    # or fills residual otherwise -> actually low-vol is always present as the "fill" sleeve in combine_by_light,
    # so it should virtually never be exactly 0). Forward-fill any gap just in case.
    low_vol_weight_within = low_vol_weight_within.ffill().bfill()
    low_vol_weight_within_shifted = low_vol_weight_within.shift(1)
    low_vol_standalone_daily = (low_vol_weight_within_shifted * ret_on_td[low_vol_codes_cols].fillna(0.0)).sum(axis=1)
    low_vol_standalone_daily = low_vol_standalone_daily.fillna(0.0)
    low_vol_standalone_total_return = (1.0 + low_vol_standalone_daily).prod() - 1.0
    low_vol_standalone_vol_annualized = low_vol_standalone_daily.std() * np.sqrt(252)

    # Step 5: industry ETF rotation standalone performance, broken down by code
    etf_codes_cols = [c for c, s in code_to_sleeve.items() if s == "industry_etf"]
    etf_detail = []
    for code in etf_codes_cols:
        held_days = int((weight_wide[code] > 1e-8).sum())
        contrib = contrib_per_code[code].sum() if code in contrib_per_code.columns else 0.0
        compound_contrib = (1.0 + contrib_per_code[code].fillna(0.0)).prod() - 1.0 if code in contrib_per_code.columns else 0.0
        etf_detail.append({
            "code": code,
            "held_days": held_days,
            "simple_sum_contrib_to_account": contrib,
            "compound_contrib_to_account": compound_contrib,
            "attributed_bank": code == BANK_CODE,
        })
    etf_detail_df = pd.DataFrame(etf_detail).sort_values("held_days", ascending=False)

    # Step 6: complementarity
    stock_c = sleeve_daily_contrib["stock"]
    etf_c = sleeve_daily_contrib["industry_etf"]
    lowv_c = sleeve_daily_contrib["low_vol"]

    complement_mask = (stock_c < -1e-9) & ((etf_c > 1e-9) | (lowv_c > 1e-9))
    all_positive_mask = (stock_c > 1e-9) & (etf_c > 1e-9) & (lowv_c > 1e-9)
    all_negative_mask = (stock_c < -1e-9) & (etf_c < -1e-9) & (lowv_c < -1e-9)
    same_direction_mask = all_positive_mask | all_negative_mask

    complement_days = int(complement_mask.sum())
    same_direction_days = int(same_direction_mask.sum())
    complement_scale = sleeve_daily_contrib.loc[complement_mask, "total_contrib"].sum()
    same_direction_scale = sleeve_daily_contrib.loc[same_direction_mask, "total_contrib"].sum()

    # Step 6b: counterfactual - zero out stock sleeve, rescale etf+low_vol to fill 100%
    stock_w = weight_wide[[c for c, s in code_to_sleeve.items() if s == "stock"]].sum(axis=1)
    etf_w_total = sleeve_w["industry_etf"].reindex(trade_dates, fill_value=0.0)
    lowv_w_total = sleeve_w["low_vol"].reindex(trade_dates, fill_value=0.0)
    cash_w_total = sleeve_w["cash"].reindex(trade_dates, fill_value=0.0)

    other_total = etf_w_total + lowv_w_total
    # budget freed from stock = stock_w (today's stock weight). Distribute proportionally to etf:low_vol
    # current ratio, scaled up so that stock_w + etf + low_vol + cash stays same total (i.e. etf/low_vol
    # absorb the stock budget keeping cash unchanged). This matches "按比例放大剩余两仓至填满stock原来占的空间"
    with np.errstate(divide="ignore", invalid="ignore"):
        etf_share = np.where(other_total > 1e-12, etf_w_total / other_total, 0.5)
    etf_share = pd.Series(etf_share, index=trade_dates)
    cf_etf_w = etf_w_total + stock_w * etf_share
    cf_lowv_w = lowv_w_total + stock_w * (1.0 - etf_share)
    # when other_total == 0 (shouldn't really happen) assign 50/50 as a fallback; it's already handled above.

    cf_etf_w_shifted = cf_etf_w.shift(1)
    cf_lowv_w_shifted = cf_lowv_w.shift(1)
    # counterfactual etf contribution: scale actual etf-sleeve contribution proportionally by weight ratio per day
    # since etf sleeve may hold multiple codes with different weights, we need per-code scaling.
    etf_cols = [c for c, s in code_to_sleeve.items() if s == "industry_etf"]
    lowv_cols = [c for c, s in code_to_sleeve.items() if s == "low_vol"]

    # scale factor per day = cf_total_w / actual_total_w (apply to each code's weight proportionally,
    # assuming internal composition of each sleeve unchanged, only its overall size grows)
    etf_scale = (cf_etf_w / etf_w_total.replace(0, np.nan)).fillna(0.0)
    lowv_scale = (cf_lowv_w / lowv_w_total.replace(0, np.nan)).fillna(0.0)
    # On red-light days stock_w is already ~0, so scale should be ~1 (no change). Where etf_w_total==0 but
    # cf_etf_w>0 (e.g. no ETF selected that day but stock budget freed) -- edge case: just skip, keep 0 contribution
    # (can't invent an ETF holding that didn't exist on that date, so fallback: route 100% of extra to low_vol then)
    no_etf_but_cf_extra = (etf_w_total <= 1e-12) & (cf_etf_w > 1e-12)
    # reroute: when etf had 0 base to scale from, push that day's whole freed stock budget into low_vol instead
    cf_lowv_w2 = cf_lowv_w.copy()
    cf_etf_w2 = cf_etf_w.copy()
    cf_lowv_w2[no_etf_but_cf_extra] = lowv_w_total[no_etf_but_cf_extra] + stock_w[no_etf_but_cf_extra]
    cf_etf_w2[no_etf_but_cf_extra] = etf_w_total[no_etf_but_cf_extra]
    etf_scale2 = (cf_etf_w2 / etf_w_total.replace(0, np.nan)).fillna(0.0)
    lowv_scale2 = (cf_lowv_w2 / lowv_w_total.replace(0, np.nan)).fillna(0.0)

    cf_contrib_etf = (contrib_per_code[etf_cols].sum(axis=1) * etf_scale2.shift(1).fillna(0.0)) if etf_cols else pd.Series(0.0, index=trade_dates)
    cf_contrib_lowv = (contrib_per_code[lowv_cols].sum(axis=1) * lowv_scale2.shift(1).fillna(0.0)) if lowv_cols else pd.Series(0.0, index=trade_dates)
    cf_daily_total = (cf_contrib_etf + cf_contrib_lowv).fillna(0.0)
    cf_total_return = (1.0 + cf_daily_total).prod() - 1.0

    actual_total_return_from_contrib = total_compound

    # Step 7: industry_budget=0.2 cap-hit check
    etf_w_series = sleeve_w["industry_etf"].reindex(trade_dates, fill_value=0.0)
    near_cap_days = int((etf_w_series >= 0.2 - 1e-6).sum())
    total_days_etf_nonzero = int((etf_w_series > 1e-8).sum())
    pct_near_cap_of_active = near_cap_days / total_days_etf_nonzero if total_days_etf_nonzero else 0.0
    pct_near_cap_of_all = near_cap_days / len(trade_dates)

    result = {
        "label": label,
        "trade_dates_n": len(trade_dates),
        "sleeve_w": sleeve_w,
        "sleeve_daily_contrib": sleeve_daily_contrib,
        "sleeve_cum": sleeve_cum,
        "total_compound": total_compound,
        "utilization": utilization,
        "mae_vs_curve": mae,
        "max_abs_err": max_abs_err,
        "max_abs_err_date": max_abs_err_date,
        "equity_from_curve_total_return": equity_from_curve_total_return,
        "total_return_from_contrib": total_return_from_contrib,
        "low_vol_standalone_total_return": low_vol_standalone_total_return,
        "low_vol_standalone_vol_annualized": low_vol_standalone_vol_annualized,
        "etf_detail_df": etf_detail_df,
        "complement_days": complement_days,
        "same_direction_days": same_direction_days,
        "complement_scale": complement_scale,
        "same_direction_scale": same_direction_scale,
        "all_positive_days": int(all_positive_mask.sum()),
        "all_negative_days": int(all_negative_mask.sum()),
        "cf_total_return": cf_total_return,
        "actual_total_return_from_contrib": actual_total_return_from_contrib,
        "near_cap_days": near_cap_days,
        "total_days_etf_nonzero": total_days_etf_nonzero,
        "pct_near_cap_of_active": pct_near_cap_of_active,
        "pct_near_cap_of_all": pct_near_cap_of_all,
        "etf_w_series": etf_w_series,
    }

    # save intermediate CSVs for manual inspection (scratch dir only)
    sleeve_w.to_csv(OUT_DIR / f"{label}_sleeve_weights.csv", encoding="utf-8-sig")
    sleeve_daily_contrib.to_csv(OUT_DIR / f"{label}_sleeve_daily_contrib.csv", encoding="utf-8-sig")
    etf_detail_df.to_csv(OUT_DIR / f"{label}_etf_detail.csv", index=False, encoding="utf-8-sig")

    return result


def print_summary(res: Dict) -> None:
    label = res["label"]
    print(f"\n################ SUMMARY: {label} ################")
    print(f"交易日数: {res['trade_dates_n']}")
    print(f"账户总收益(curve equity首尾比): {res['equity_from_curve_total_return']:.4%}")
    print(f"账户总收益(三仓贡献复利重建): {res['total_return_from_contrib']:.4%}")
    print(f"误差(复利重建 - curve): {(res['total_return_from_contrib'] - res['equity_from_curve_total_return']) * 100:.3f} 个百分点")
    print(f"daily_return 校验 MAE: {res['mae_vs_curve']:.6f}  最大单日误差: {res['max_abs_err']:.6f} (日期 {res['max_abs_err_date']})")
    print("\n--- 三仓贡献(复利法 compound / 简单加总 simple) ---")
    total_simple_abs_sum = sum(abs(d["simple_sum_return"]) for d in res["sleeve_cum"].values())
    for sleeve, d in res["sleeve_cum"].items():
        # 用三仓 |贡献| 之和做分母（而非账户净贡献，净贡献接近0时占比会失真到几千%）
        pct_of_abs_total = d["simple_sum_return"] / total_simple_abs_sum if total_simple_abs_sum > 1e-9 else float("nan")
        print(f"  {sleeve:14s}: compound={d['compound_return']:.4%}  simple_sum={d['simple_sum_return']:.4%}  占三仓|贡献|合计比例={pct_of_abs_total:.1%}")
    print(f"  (注: 账户总simple净贡献={res['sleeve_daily_contrib']['total_contrib'].sum():.4%}；若此值接近0，用上面|贡献|比例看相对规模更有意义，不要用净贡献做分母)")
    print("\n--- 仓位利用率(全年平均权重) ---")
    for k, v in res["utilization"].items():
        print(f"  {k:14s}: {v:.4%}")
    print("\n--- 低波仓独立表现(假设100%配置, 内部35/35/30) ---")
    print(f"  全年收益: {res['low_vol_standalone_total_return']:.4%}  年化波动率: {res['low_vol_standalone_vol_annualized']:.4%}")
    print("\n--- 行业ETF轮动入选明细(按持有天数降序) ---")
    print(res["etf_detail_df"].to_string(index=False))
    print("\n--- 互补性 ---")
    print(f"  互补生效天数(股票亏, ETF或低波赚): {res['complement_days']}  当日账户净贡献合计: {res['complement_scale']:.4%}")
    print(f"  三仓同向天数(全正+全负): {res['same_direction_days']} (全正 {res['all_positive_days']} / 全负 {res['all_negative_days']})  当日账户净贡献合计: {res['same_direction_scale']:.4%}")
    print("\n--- 反事实: 去掉股票仓，ETF+低波按比例放大填满 ---")
    print(f"  实际账户总收益(贡献重建): {res['actual_total_return_from_contrib']:.4%}")
    print(f"  反事实总收益: {res['cf_total_return']:.4%}")
    print(f"  差值(反事实 - 实际): {(res['cf_total_return'] - res['actual_total_return_from_contrib']) * 100:.3f} 个百分点")
    print("\n--- industry_budget=0.2 硬顶贴顶检查 ---")
    print(f"  ETF仓weight>=0.2(贴顶)的交易日数: {res['near_cap_days']} / 全部交易日 {res['trade_dates_n']} ({res['pct_near_cap_of_all']:.1%})")
    print(f"  ETF仓有持仓(非0)的交易日数: {res['total_days_etf_nonzero']}；贴顶天数占'有ETF持仓'天数比例: {res['pct_near_cap_of_active']:.1%}")


async def main():
    results = {}
    for label, paths in DATASETS.items():
        res = await analyze_one(label, paths)
        results[label] = res
        print_summary(res)

    print("\n\n################ 两年对比汇总 ################")
    for label, res in results.items():
        print(f"\n{label}: 账户总收益={res['equity_from_curve_total_return']:.2%}  "
              f"股票贡献simple={res['sleeve_cum']['stock']['simple_sum_return']:.2%}  "
              f"ETF贡献simple={res['sleeve_cum']['industry_etf']['simple_sum_return']:.2%}  "
              f"低波贡献simple={res['sleeve_cum']['low_vol']['simple_sum_return']:.2%}")


if __name__ == "__main__":
    asyncio.run(main())
