"""当前漏斗买入信号的稀疏门槛实验。规则见 PLAN.md。不改生产配置。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
from zstock.data_management.db.connection import fetch_all
from zstock.strategy_management.pipeline import StrategyPipeline

OUT = Path(__file__).resolve().parent / "out_2024_2026"
START = "2024-01-02"
END = "2026-12-31"
BUY_COST = 0.0010 + 0.000085
SELL_COST = 0.000085 + 0.0005
HOLD = 20
LIMIT = 0.095


def load_prices() -> pd.DataFrame:
    rows = fetch_all(
        """
        select code, trade_date::date as trade_date, open, close, pre_close
        from ohlcv
        where period = 'D'
          and trade_date >= %s and trade_date <= %s
        """,
        (START, "2027-02-15"),
    )
    px = pd.DataFrame(rows)
    px["code"] = px["code"].astype(str)
    px["trade_date"] = pd.to_datetime(px["trade_date"])
    for col in ("open", "close", "pre_close"):
        px[col] = pd.to_numeric(px[col], errors="coerce")
    return px


def trade_days(px: pd.DataFrame) -> list[pd.Timestamp]:
    days = sorted(px.loc[px.code == "399300", "trade_date"].unique())
    return [pd.Timestamp(d) for d in days if START <= pd.Timestamp(d).strftime("%Y-%m-%d") <= END]


async def collect_signals(days: list[pd.Timestamp]) -> pd.DataFrame:
    pipe = StrategyPipeline()
    rows = []
    for i, day in enumerate(days, start=1):
        td = day.strftime("%Y-%m-%d")
        try:
            df = await pipe.score_signals(td)
        except Exception as exc:
            print(f"skip {td} {exc}", flush=True)
            continue
        if df is None or df.empty:
            continue
        buys = df[df.signal_type == "buy"]
        for rec in buys.itertuples(index=False):
            rows.append(
                {
                    "signal_date": td,
                    "code": str(rec.code).zfill(6),
                    "final_score": float(rec.final_score),
                    "rank": int(rec.rank),
                    "grade": str(getattr(rec, "market_grade", "")),
                }
            )
        if i % 40 == 0 or i == len(days):
            print(f"signals {i}/{len(days)} buys {len(rows)}", flush=True)
    return pd.DataFrame(rows)


def attach_returns(signals: pd.DataFrame, px: pd.DataFrame) -> pd.DataFrame:
    days = sorted(px.loc[px.code == "399300", "trade_date"].unique())
    index = {pd.Timestamp(d): i for i, d in enumerate(days)}
    opens = px.pivot_table(index="trade_date", columns="code", values="open", aggfunc="last")
    closes = px.pivot_table(index="trade_date", columns="code", values="close", aggfunc="last")
    pres = px.pivot_table(index="trade_date", columns="code", values="pre_close", aggfunc="last")
    out = []
    for rec in signals.itertuples(index=False):
        signal_day = pd.Timestamp(rec.signal_date)
        i = index.get(signal_day)
        row = rec._asdict()
        row.update({"status": "ok", "net": None, "excess": None, "success": None})
        if i is None or i + HOLD >= len(days):
            row["status"] = "short_window"
            out.append(row)
            continue
        entry_day = pd.Timestamp(days[i + 1])
        exit_day = pd.Timestamp(days[i + HOLD])
        code = rec.code
        if code not in opens.columns:
            row["status"] = "no_price"
            out.append(row)
            continue
        o1 = opens.at[entry_day, code] if entry_day in opens.index else None
        pre = pres.at[entry_day, code] if entry_day in pres.index else None
        c2 = closes.at[exit_day, code] if exit_day in closes.index else None
        if pd.isna(o1) or pd.isna(pre) or pd.isna(c2) or o1 <= 0 or pre <= 0 or c2 <= 0:
            row["status"] = "no_price"
            out.append(row)
            continue
        if float(o1) / float(pre) - 1.0 >= LIMIT:
            row["status"] = "limit_up"
            out.append(row)
            continue
        gross = float(c2) / float(o1) - 1.0
        net = (1.0 + gross) * (1.0 - SELL_COST) / (1.0 + BUY_COST) - 1.0
        hs_o = opens.at[entry_day, "399300"]
        hs_c = closes.at[exit_day, "399300"]
        hs = float(hs_c) / float(hs_o) - 1.0
        row["net"] = net
        row["excess"] = net - hs
        row["success"] = bool(net > 0)
        row["entry_date"] = entry_day.strftime("%Y-%m-%d")
        row["exit_date"] = exit_day.strftime("%Y-%m-%d")
        out.append(row)
    return pd.DataFrame(out)


def summarize(events: pd.DataFrame, label: str) -> dict:
    if events is None or events.empty or "status" not in events.columns:
        return {
            "label": label,
            "signal_days": 0,
            "signals": 0,
            "evaluated": 0,
            "limit_up": 0,
            "hit_rate": None,
            "mean_net": None,
            "median_net": None,
            "mean_excess": None,
            "days_2024": 0,
            "signals_2024": 0,
            "days_2025": 0,
            "signals_2025": 0,
            "days_2026": 0,
            "signals_2026": 0,
        }
    done = events[events.status == "ok"]
    row = {
        "label": label,
        "signal_days": int(events.signal_date.nunique()) if len(events) else 0,
        "signals": int(len(events)),
        "evaluated": int(len(done)),
        "limit_up": int((events.status == "limit_up").sum()) if len(events) else 0,
        "hit_rate": float(done.success.mean()) if len(done) else None,
        "mean_net": float(done.net.mean()) if len(done) else None,
        "median_net": float(done.net.median()) if len(done) else None,
        "mean_excess": float(done.excess.mean()) if len(done) else None,
    }
    if len(events):
        years = pd.to_datetime(events.signal_date).dt.year
        for year in (2024, 2025, 2026):
            row[f"days_{year}"] = int(events.loc[years == year, "signal_date"].nunique())
            row[f"signals_{year}"] = int((years == year).sum())
    return row


def choose_threshold(buys: pd.DataFrame) -> float | None:
    scores = sorted({float(x) for x in buys.final_score.tolist()}, reverse=True)
    best = None
    best_days = None
    for score in scores:
        kept = buys[buys.final_score >= score]
        years = pd.to_datetime(kept.signal_date).dt.year
        day_counts = []
        ok = True
        for year in (2024, 2025, 2026):
            n = int(kept.loc[years == year, "signal_date"].nunique())
            day_counts.append(n)
            if n < 2 or n > 4:
                ok = False
        if not ok:
            continue
        total = sum(day_counts)
        if best is None or total < best_days or (total == best_days and score > best):
            best = score
            best_days = total
    return best


def score_buckets(events: pd.DataFrame) -> pd.DataFrame:
    done = events[events.status == "ok"].copy()
    if done.empty:
        return done
    done["bucket"] = pd.qcut(done.final_score, 4, duplicates="drop")
    rows = []
    for bucket, sub in done.groupby("bucket", observed=True):
        rows.append(
            {
                "bucket": str(bucket),
                "n": int(len(sub)),
                "hit_rate": float(sub.success.mean()),
                "mean_net": float(sub.net.mean()),
                "median_net": float(sub.net.median()),
                "mean_excess": float(sub.excess.mean()),
            }
        )
    return pd.DataFrame(rows)


async def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    await init_zstock_database()
    try:
        px = load_prices()
        days = trade_days(px)
        print(f"days {len(days)}", flush=True)
        buys = await collect_signals(days)
    finally:
        await close_zstock_database()
    buys.to_csv(OUT / "buy_signals.csv", index=False)
    events = attach_returns(buys, px)
    events.to_csv(OUT / "events.csv", index=False)
    base = summarize(events, "current")
    threshold = choose_threshold(buys)
    rows = [base]
    if threshold is None:
        print("no threshold meets 2-4 signal days in every year", flush=True)
    else:
        sparse = events[events.final_score >= threshold]
        sparse_sum = summarize(sparse, f"score>={threshold:.4f}")
        sparse_sum["threshold"] = threshold
        rows.append(sparse_sum)
        sparse.to_csv(OUT / "sparse_events.csv", index=False)
    summary = pd.DataFrame(rows)
    summary.to_csv(OUT / "summary.csv", index=False)
    buckets = score_buckets(events)
    buckets.to_csv(OUT / "score_buckets.csv", index=False)
    print(summary.to_string(index=False), flush=True)
    print(buckets.to_string(index=False), flush=True)
    print("done", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
