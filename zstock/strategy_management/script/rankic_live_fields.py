"""现用因子在主线板块里的 RankIC。只出诊断，不改参数。

主线 = 当天板块分前 4 名。板块分是 f21、f28、f30 的截面秩加权。
个股字段在这些板块的成分里，对未来 5 日、20 日收益做 Spearman。
"""

from __future__ import annotations

import asyncio

import numpy as np
import pandas as pd
from scipy import stats

from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
from zstock.data_management.query_service import get_data_query_service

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
)
HORIZONS = (5, 20)


def _rank_score(frame: pd.DataFrame) -> pd.Series:
    score = pd.Series(0.0, index=frame.index)
    for field, weight in SECTOR_W.items():
        values = pd.to_numeric(frame[field], errors="coerce")
        score = score + weight * values.rank(pct=True)
    return score


async def main() -> None:
    await init_zstock_database()
    db = get_data_query_service().db
    dates = await db["zstock_factor_sector"].distinct(
        "trade_date", {"trade_date": {"$gte": "2024-01-02", "$lte": "2024-12-31"}}
    )
    dates = sorted(str(d)[:10] for d in dates)
    print("dates", len(dates), dates[0], dates[-1], flush=True)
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
            {"_id": 0, "code": 1, "f31b_rps_percentile": 1, "f35_bollinger_trend": 1},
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
        if i % 40 == 0:
            print("day", day, "names", len(merged), flush=True)
    panel = pd.concat(rows, ignore_index=True)
    codes = sorted(set(panel["code"].astype(str)))
    print("panel", len(panel), "codes", len(codes), flush=True)
    px = await get_data_query_service().get_ohlcv_batch(
        codes, "2024-01-02", "2025-02-15", batch_size=80, query_concurrency=4
    )
    closes = {}
    for code, frame in (px or {}).items():
        if frame is None or frame.empty or "close" not in frame.columns:
            continue
        view = frame.copy()
        view["trade_date"] = view["trade_date"].astype(str).str[:10]
        view["close"] = pd.to_numeric(view["close"], errors="coerce")
        series = view.dropna(subset=["close"]).drop_duplicates("trade_date")
        closes[str(code)] = series.set_index("trade_date")["close"].sort_index()
    calendar = sorted(set().union(*[set(s.index) for s in closes.values()]))
    loc = {day: i for i, day in enumerate(calendar)}

    def forward(code: str, day: str, horizon: int) -> float:
        series = closes.get(code)
        i = loc.get(day)
        if series is None or i is None or i + horizon >= len(calendar):
            return float("nan")
        a = series.get(calendar[i], np.nan)
        b = series.get(calendar[i + horizon], np.nan)
        try:
            a = float(a)
            b = float(b)
        except (TypeError, ValueError):
            return float("nan")
        if not (a > 0 and b > 0):
            return float("nan")
        return b / a - 1.0

    print(f"{'field':32} {'h':>3} {'days':>5} {'RankIC':>8} {'IR':>7} {'pos':>6}")
    for horizon in HORIZONS:
        ics = {field: [] for field in (*SECTOR_W, *STOCK_FIELDS)}
        for day, part in panel.groupby("trade_date"):
            rets = part["code"].map(lambda code: forward(str(code), str(day), horizon))
            for field in STOCK_FIELDS:
                if field not in part.columns:
                    continue
                factor = pd.to_numeric(part[field], errors="coerce")
                mask = factor.notna() & rets.notna()
                if int(mask.sum()) < 8:
                    continue
                ric, _ = stats.spearmanr(factor[mask], rets[mask])
                if ric == ric:
                    ics[field].append(float(ric))
        sector_docs = None
        for field, samples in ics.items():
            if field in SECTOR_W or not samples:
                continue
            arr = np.array(samples)
            ir = float(arr.mean() / arr.std(ddof=1)) if len(arr) > 2 and arr.std(ddof=1) > 0 else float("nan")
            print(
                f"{field:32} {horizon:3} {len(arr):5} {arr.mean():+8.3f} {ir:7.2f} {(arr > 0).mean():6.0%}"
            )
        del sector_docs
    await close_zstock_database()


if __name__ == "__main__":
    asyncio.run(main())
