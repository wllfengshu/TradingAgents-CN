"""2026 截面诊断：RankIC、M4 漏斗、买入样本归因。

输出：
  strategy_management/script/output/diagnose_2026/report.md
  strategy_management/script/output/diagnose_2026/*.csv

只读诊断，不改策略参数。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd
from scipy import stats

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.WARNING)
for _name in ("zstock", "zstock.strategy_management", "zstock.data_management"):
    logging.getLogger(_name).setLevel(logging.WARNING)

from zstock.common.book_codes import INDEX_CODE
from zstock.common.utils.common_utils import normalize_date
from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
from zstock.data_management.query_service import get_data_query_service
from zstock.strategy_management.pipeline import StrategyPipeline
from zstock.strategy_management.strategy_section.selection import (
    _passes_m4_gate,
    resolve_force_gate_settings,
)

OUT_DIR = Path(__file__).resolve().parent / "output" / "diagnose_2026"
START, END = "2026-01-02", "2026-11-13"

SECTOR_W = {
    "f21_rps_20d": 0.45,
    "f28_consistency": 0.35,
    "f30_sector_concentration": 0.20,
}
STOCK_FIELDS = (
    "f31b_rps_percentile",
    "f35_bollinger_trend",
    "fcoop8_main_flow_trend_5d",
    "fcoop7_super_large_net_ratio",
    "fcoop1_main_net_ratio",
    "fcoop6_main_force_aggression",
    "fcoop5_main_flow_acceleration",
    "final_score",
    "dragon_score",
    "force_composite_score",
)
HORIZONS = (1, 5, 10, 20)


def _rank_score(frame: pd.DataFrame) -> pd.Series:
    score = pd.Series(0.0, index=frame.index)
    for field, weight in SECTOR_W.items():
        values = pd.to_numeric(frame[field], errors="coerce")
        score = score + weight * values.rank(pct=True)
    return score


async def trade_dates(start: str, end: str) -> List[str]:
    qs = get_data_query_service()
    start_n, end_n = normalize_date(start), normalize_date(end)
    load_start = (datetime.strptime(start_n, "%Y-%m-%d") - timedelta(days=10)).strftime("%Y-%m-%d")
    batch = await qs.get_ohlcv_batch([INDEX_CODE], load_start, end_n, batch_size=1)
    frame = (batch or {}).get(INDEX_CODE)
    if frame is None or frame.empty:
        raise RuntimeError("指数日线缺失")
    days = []
    for raw in frame["trade_date"].tolist():
        day = normalize_date(str(raw))
        if start_n <= day <= end_n:
            days.append(day)
    return sorted(set(days))


async def build_price_book(codes: List[str], start: str, end: str) -> Dict[str, Dict[str, Tuple[float, float, float]]]:
    """code -> day -> (open, close, pre_close)"""
    if not codes:
        return {}
    qs = get_data_query_service()
    load_start = (datetime.strptime(normalize_date(start), "%Y-%m-%d") - timedelta(days=30)).strftime("%Y-%m-%d")
    book: Dict[str, Dict[str, Tuple[float, float, float]]] = {}
    for i in range(0, len(codes), 300):
        batch = await qs.get_ohlcv_batch(codes[i : i + 300], load_start, end, batch_size=80)
        for code, df in (batch or {}).items():
            if df is None or df.empty:
                continue
            view = df.copy()
            view["trade_date"] = view["trade_date"].map(lambda x: normalize_date(str(x)))
            days: Dict[str, Tuple[float, float, float]] = {}
            prev = float("nan")
            for _, row in view.iterrows():
                day = str(row["trade_date"])
                try:
                    op = float(row.get("open"))
                    cl = float(row.get("close"))
                    pre = float(row.get("pre_close")) if "pre_close" in view.columns else float("nan")
                except (TypeError, ValueError):
                    continue
                if not (pre > 0):
                    pre = prev if prev == prev else cl
                if cl > 0:
                    days[day] = (op, cl, pre)
                    prev = cl
            book[str(code)] = days
    return book


def _calendar(book: Dict[str, Dict[str, Any]]) -> List[str]:
    days: Set[str] = set()
    for per in book.values():
        days.update(per.keys())
    return sorted(days)


def forward_close_ret(
    book: Dict[str, Dict[str, Tuple[float, float, float]]],
    calendar: List[str],
    code: str,
    signal_day: str,
    horizon: int,
) -> float:
    loc = {d: i for i, d in enumerate(calendar)}
    per = book.get(code)
    i = loc.get(signal_day)
    if per is None or i is None or i + horizon >= len(calendar):
        return float("nan")
    _, a, _ = per.get(calendar[i], (float("nan"), float("nan"), float("nan")))
    _, b, _ = per.get(calendar[i + horizon], (float("nan"), float("nan"), float("nan")))
    if not (a > 0 and b > 0):
        return float("nan")
    return b / a - 1.0


def forward_open_entry_ret(
    book: Dict[str, Dict[str, Tuple[float, float, float]]],
    calendar: List[str],
    code: str,
    signal_day: str,
    horizon: int,
) -> float:
    """T 日信号，T+1 开盘买，持有到 T+horizon 收盘（与回测建仓日对齐）。"""
    loc = {d: i for i, d in enumerate(calendar)}
    per = book.get(code)
    i = loc.get(signal_day)
    if per is None or i is None or i + 1 >= len(calendar):
        return float("nan")
    entry_day = calendar[i + 1]
    op, _, _ = per.get(entry_day, (float("nan"), float("nan"), float("nan")))
    end_i = i + horizon
    if end_i >= len(calendar):
        return float("nan")
    _, ex, _ = per.get(calendar[end_i], (float("nan"), float("nan"), float("nan")))
    if horizon == 0:
        _, ex, _ = per.get(entry_day, (float("nan"), float("nan"), float("nan")))
    if not (op > 0 and ex > 0):
        return float("nan")
    return ex / op - 1.0


async def run_rankic(db, calendar: List[str], price_book: Dict) -> pd.DataFrame:
    dates = await db["zstock_factor_sector"].distinct(
        "trade_date", {"trade_date": {"$gte": START, "$lte": END}}
    )
    dates = sorted(str(d)[:10] for d in dates if START <= str(d)[:10] <= END)
    rows = []
    for i, day in enumerate(dates):
        docs = await db["zstock_factor_sector"].find(
            {"trade_date": day},
            {"_id": 0, "sector_code": 1, **{k: 1 for k in SECTOR_W}},
        ).to_list(None)
        if len(docs) < 8:
            continue
        sectors = pd.DataFrame(docs)
        sectors["score"] = _rank_score(sectors)
        top = sectors.nlargest(4, "score")["sector_code"].tolist()
        dragons = await db["zstock_factor_dragon"].find(
            {"trade_date": day, "sector_code": {"$in": top}},
            {
                "_id": 0,
                "code": 1,
                "sector_code": 1,
                "f31b_rps_percentile": 1,
                "f35_bollinger_trend": 1,
            },
        ).to_list(None)
        if len(dragons) < 8:
            continue
        codes = [d["code"] for d in dragons if d.get("code")]
        forces = await db["zstock_factor_force"].find(
            {"trade_date": day, "code": {"$in": codes}},
            {"_id": 0, "code": 1, **{k: 1 for k in STOCK_FIELDS if k.startswith("fcoop")}},
        ).to_list(None)
        merged = pd.DataFrame(dragons).merge(pd.DataFrame(forces), on="code", how="left")
        merged["trade_date"] = day
        rows.append(merged)
        if i and i % 50 == 0:
            print(f"RankIC 日进度 {i}/{len(dates)}", flush=True)
    if not rows:
        return pd.DataFrame()
    panel = pd.concat(rows, ignore_index=True)
    out_rows = []
    for horizon in (5, 20):
        for field in STOCK_FIELDS:
            if field.startswith(("final", "dragon", "force")):
                continue
            if field not in panel.columns:
                continue
            ics = []
            for day, part in panel.groupby("trade_date"):
                rets = part["code"].map(
                    lambda c: forward_close_ret(price_book, calendar, str(c), str(day), horizon)
                )
                factor = pd.to_numeric(part[field], errors="coerce")
                mask = factor.notna() & rets.notna()
                if int(mask.sum()) < 8:
                    continue
                ric, _ = stats.spearmanr(factor[mask], rets[mask])
                if ric == ric:
                    ics.append(float(ric))
            if not ics:
                continue
            arr = np.array(ics)
            ir = float(arr.mean() / arr.std(ddof=1)) if len(arr) > 2 and arr.std(ddof=1) > 0 else float("nan")
            out_rows.append(
                {
                    "field": field,
                    "horizon": horizon,
                    "n_days": len(arr),
                    "rankic_mean": float(arr.mean()),
                    "rankic_ir": ir,
                    "pos_ratio": float((arr > 0).mean()),
                }
            )
    return pd.DataFrame(out_rows)


async def run_funnel_and_buys(pipe: StrategyPipeline, dates: List[str]) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    coop_cfg = pipe.config.get("cooperative_force") or {}
    m4_thr, gate_mode, min_sust = resolve_force_gate_settings(coop_cfg)

    funnel_rows = []
    m4_rows = []
    buy_rows = []

    for i, td in enumerate(dates):
        try:
            result = await pipe._run_funnel_precomputed(td)
        except ValueError as exc:
            funnel_rows.append(
                {
                    "trade_date": td,
                    "grade": "?",
                    "stop": "data_missing",
                    "n_m3": 0,
                    "n_m4": 0,
                    "n_buy": 0,
                    "err": str(exc),
                }
            )
            continue
        grade = str(result.get("market_risk_level") or "")
        funnel = result.get("funnel") or {}
        funnel_rows.append(
            {
                "trade_date": td,
                "grade": grade,
                "stop": funnel.get("stop"),
                "n_m3": int(funnel.get("n_m3") or 0),
                "n_m4": int(funnel.get("n_m4") or 0),
                "n_buy": int(funnel.get("n_buy") or 0),
                "early_exit": bool(result.get("early_exit")),
            }
        )
        m3_codes = result.get("m3_codes") or set()
        if m3_codes:
            try:
                force_map = await pipe._load_force_docs_map(
                    source="precomputed",
                    trade_date=td,
                    candidates=[{"code": c} for c in m3_codes],
                    stock_flow_recent=None,
                    stock_ohlcv=None,
                )
            except ValueError:
                force_map = {}
            for code in m3_codes:
                doc = force_map.get(code)
                if doc is None:
                    passed = True
                    reason = "no_force_doc"
                elif _passes_m4_gate(doc, m4_thr, gate_mode, min_sustained_days=min_sust):
                    passed = True
                    reason = "gate_pass"
                else:
                    passed = False
                    reason = "gate_fail"
                m4_rows.append(
                    {"trade_date": td, "code": code, "m4_pass": passed, "m4_reason": reason}
                )
        try:
            sig_df = await pipe.score_signals(td)
        except ValueError:
            sig_df = pd.DataFrame()
        if sig_df is None or sig_df.empty:
            continue
        buys = sig_df[sig_df.get("signal_type", pd.Series(dtype=str)) == "buy"]
        for _, row in buys.iterrows():
            buy_rows.append(
                {
                    "trade_date": td,
                    "code": row.get("code"),
                    "grade": grade,
                    "final_score": row.get("final_score"),
                    "dragon_score": row.get("dragon_score"),
                    "force_composite_score": row.get("force_composite_score"),
                    "fcoop1_main_net_ratio": row.get("fcoop1_main_net_ratio"),
                    "stock_return_5d": row.get("stock_return_5d"),
                    "rank": row.get("rank"),
                }
            )
        if i and i % 25 == 0:
            print(f"漏斗日进度 {i}/{len(dates)}", flush=True)

    return pd.DataFrame(funnel_rows), pd.DataFrame(m4_rows), pd.DataFrame(buy_rows)


def summarize_m4_forward(
    m4_df: pd.DataFrame,
    price_book: Dict,
    calendar: List[str],
) -> pd.DataFrame:
    if m4_df.empty:
        return pd.DataFrame()
    records = []
    for h in HORIZONS:
        for label, mask in (
            ("m4_pass", m4_df["m4_pass"] == True),
            ("m4_fail", m4_df["m4_pass"] == False),
        ):
            part = m4_df[mask]
            rets = [
                forward_close_ret(price_book, calendar, str(r.code), str(r.trade_date), h)
                for r in part.itertuples()
            ]
            rets = [x for x in rets if x == x]
            if not rets:
                continue
            records.append(
                {
                    "group": label,
                    "horizon": h,
                    "n": len(rets),
                    "mean_ret": float(np.mean(rets)),
                    "median_ret": float(np.median(rets)),
                    "win_rate": float(np.mean(np.array(rets) > 0)),
                }
            )
    return pd.DataFrame(records)


def summarize_buys(
    buys: pd.DataFrame,
    price_book: Dict,
    calendar: List[str],
) -> pd.DataFrame:
    if buys.empty:
        return pd.DataFrame()
    rows = []
    for r in buys.itertuples():
        code = str(r.code)
        td = str(r.trade_date)
        item = {
            "trade_date": td,
            "code": code,
            "final_score": getattr(r, "final_score", float("nan")),
            "dragon_score": getattr(r, "dragon_score", float("nan")),
            "force_composite_score": getattr(r, "force_composite_score", float("nan")),
            "stock_return_5d_at_signal": getattr(r, "stock_return_5d", float("nan")),
            "grade": getattr(r, "grade", ""),
        }
        for h in HORIZONS:
            item[f"ret_open_entry_{h}d"] = forward_open_entry_ret(price_book, calendar, code, td, h)
        rows.append(item)
    out = pd.DataFrame(rows)
    try:
        out["score_tertile"] = pd.qcut(
            pd.to_numeric(out["final_score"], errors="coerce"),
            3,
            labels=["低分", "中分", "高分"],
            duplicates="drop",
        )
    except ValueError:
        out["score_tertile"] = "na"
    return out


def md_table(df: pd.DataFrame) -> str:
    if df is None or df.empty:
        return "_(无数据)_\n"
    return df.to_string(index=False) + "\n"


async def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    await init_zstock_database()
    db = get_data_query_service().db
    dates = await trade_dates(START, END)
    print(f"交易日 {len(dates)} {dates[0]}~{dates[-1]}", flush=True)

    pipe = StrategyPipeline()

    funnel_df, m4_df, raw_buys = await run_funnel_and_buys(pipe, dates)
    funnel_df.to_csv(OUT_DIR / "funnel_daily.csv", index=False, encoding="utf-8-sig")
    m4_df.to_csv(OUT_DIR / "m4_candidates.csv", index=False, encoding="utf-8-sig")
    raw_buys.to_csv(OUT_DIR / "buy_signals_raw.csv", index=False, encoding="utf-8-sig")

    codes: Set[str] = set()
    if not m4_df.empty:
        codes.update(m4_df["code"].astype(str))
    if not raw_buys.empty:
        codes.update(raw_buys["code"].astype(str))
    price_book = await build_price_book(sorted(codes), START, END)
    calendar = _calendar(price_book)

    rankic_df = await run_rankic(db, calendar, price_book)
    rankic_df.to_csv(OUT_DIR / "rankic_mainline.csv", index=False, encoding="utf-8-sig")

    m4_fwd = summarize_m4_forward(m4_df, price_book, calendar)
    m4_fwd.to_csv(OUT_DIR / "m4_forward_compare.csv", index=False, encoding="utf-8-sig")

    buy_detail = summarize_buys(raw_buys, price_book, calendar)
    buy_detail.to_csv(OUT_DIR / "buy_attribution.csv", index=False, encoding="utf-8-sig")

    stop_cnt = Counter(funnel_df["stop"].fillna("").tolist())
    grade_cnt = Counter(funnel_df["grade"].tolist())
    empty_m4 = int((funnel_df["stop"] == "m4_empty").sum())
    n_days = len(funnel_df)

    buy_stats = {}
    if not buy_detail.empty:
        r1 = buy_detail["ret_open_entry_1d"].dropna()
        buy_stats = {
            "n_signals": len(buy_detail),
            "pct_down_next_day": float((r1 < 0).mean()) if len(r1) else float("nan"),
            "pct_down_gt_1pct_next": float((r1 < -0.01).mean()) if len(r1) else float("nan"),
            "median_ret_5d": float(buy_detail["ret_open_entry_5d"].median()),
            "median_ret_10d": float(buy_detail["ret_open_entry_10d"].median()),
        }
        tert = (
            buy_detail.groupby("score_tertile", observed=True)["ret_open_entry_5d"]
            .agg(["count", "mean", "median"])
            .reset_index()
        )
    else:
        tert = pd.DataFrame()

    lines = [
        "# 2026 截面诊断报告",
        f"",
        f"区间：**{START} ~ {END}**，交易日 **{n_days}** 天。",
        f"",
        "## 1. 灯色与漏斗",
        f"",
        f"- 灯色分布：{dict(grade_cnt)}",
        f"- 漏斗终止原因：{dict(stop_cnt)}",
        f"- **M4 合力过滤后无候选** 天数：**{empty_m4}**（占 {empty_m4 / max(n_days,1):.1%}）",
        f"- 中位 M3 候选数（全日）：{funnel_df['n_m3'].median():.0f}；m4_empty 当日 M3 中位数：",
    ]
    sub = funnel_df[funnel_df["stop"] == "m4_empty"]["n_m3"]
    lines.append(f"  **{sub.median() if len(sub) else 0:.0f}** 只。")
    lines.append("")
    lines.append("日度漏斗快照见 `funnel_daily.csv`。")
    lines.append("")
    lines.append("## 2. 主线板块 RankIC（Spearman，收盘→收盘）")
    lines.append("")
    lines.append(md_table(rankic_df.sort_values(["horizon", "rankic_mean"], ascending=[True, False])))
    lines.append("解读：RankIC 均值接近 0 或为负，说明**排序因子在 2026 主线宇宙对未来收益几乎无预测力**；IR 与 pos_ratio 一起看稳定性。")
    lines.append("")
    lines.append("## 3. M4 门禁：候选层面通过 vs 未通过（同期收盘→收盘）")
    lines.append("")
    lines.append(md_table(m4_fwd))
    lines.append(
        "注：缺合力文档的候选在生产漏斗中会**跳过门禁保留**；此处单独标记为 `no_force_doc`。"
    )
    lines.append("")
    lines.append("## 4. 买入信号归因（signal_type=buy，T+1 开盘买）")
    lines.append("")
    if buy_stats:
        lines.append(f"- 买入信号条数：**{buy_stats['n_signals']}**（含同一日多票；与完整回测成交笔数可能略有差异）")
        lines.append(f"- 次日收益为负比例：**{buy_stats['pct_down_next_day']:.1%}**")
        lines.append(f"- 次日跌幅超过 1% 比例：**{buy_stats['pct_down_gt_1pct_next']:.1%}**")
        lines.append(f"- 持有 5 日 / 10 日中位收益：**{buy_stats['median_ret_5d']:.2%}** / **{buy_stats['median_ret_10d']:.2%}**")
    lines.append("")
    lines.append("### 按综合分分档（5 日收益）")
    lines.append(md_table(tert))
    lines.append("明细：`buy_attribution.csv`。")
    lines.append("")
    lines.append("## 5. 结论摘要（供改参前对照）")
    lines.append("")
    lines.append(
        "1. **因子有效性**：若 RankIC 全弱或为负，问题首先在**截面排序信息含量**，不是止损参数 alone。"
    )
    lines.append(
        "2. **M4 漏斗**：m4_empty 占比高会直接导致**无票可买**；通过组与失败组远期收益差若很小，说明门禁未筛出 alpha，或 M3 宇宙整体偏差。"
    )
    lines.append(
        "3. **买点质量**：次日下跌占比高 + 5 日收益中位为负，与此前回测里「移动止盈笔数多但卖出仍亏」一致——**入场位置**差于出场规则本身。"
    )

    report = "\n".join(lines)
    (OUT_DIR / "report.md").write_text(report, encoding="utf-8")
    meta = {"start": START, "end": END, "n_trade_days": n_days, "buy_stats": buy_stats}
    (OUT_DIR / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(report, flush=True)
    await close_zstock_database()


if __name__ == "__main__":
    asyncio.run(main())

