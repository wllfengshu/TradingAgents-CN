"""股票截面多因子打分回测。规则见 PLAN.md。不改生产配置。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from zstock.data_management.db.connection import close_storage, fetch_all

OUT = Path(__file__).resolve().parent / "out_2024_2026"
START = "2024-01-02"
END = "2026-12-31"
LOAD_START = "2023-06-01"
BUY_COST = 0.0010 + 0.000085
SELL_COST = 0.000085 + 0.0005
HOLD_N = 30
LIMIT = 0.095
SCORE_COLS = ("s_value", "s_quality", "s_safety", "s_growth", "s_lowvol", "s_flow")


def _frame(sql: str, params: tuple) -> pd.DataFrame:
    return pd.DataFrame(fetch_all(sql, params))


def load_prices(load_start: str, end: str) -> pd.DataFrame:
    parts = []
    y0 = int(load_start[:4])
    y1 = int(end[:4])
    for year in range(y0, y1 + 1):
        start = load_start if year == y0 else f"{year}-01-01"
        stop = end if year == y1 else f"{year}-12-31"
        df = _frame(
            """
            select o.code, o.trade_date::date as trade_date,
                   o.open, o.close, o.pre_close, o.amount, o.adj_factor, o.suspend_flag,
                   s.list_date, s.delist_date
            from ohlcv o
            join stock_info s on s.code = o.code
            where o.period = 'D'
              and o.trade_date >= %s and o.trade_date <= %s
              and s.is_mainboard = true
              and coalesce(s.is_st, false) = false
            """,
            (start, stop),
        )
        parts.append(df)
        print(f"prices {year} {len(df)}", flush=True)
    px = pd.concat(parts, ignore_index=True)
    px["code"] = px["code"].astype(str)
    px["trade_date"] = pd.to_datetime(px["trade_date"])
    px["list_date"] = pd.to_datetime(px["list_date"])
    px["delist_date"] = pd.to_datetime(px["delist_date"])
    for col in ("open", "close", "pre_close", "amount", "adj_factor"):
        px[col] = pd.to_numeric(px[col], errors="coerce")
    px = px.sort_values(["code", "trade_date"]).drop_duplicates(["code", "trade_date"])
    return px


def load_fundamentals(end: str) -> pd.DataFrame:
    df = _frame(
        """
        select code, ann_date, bps, rev_growth, debt_ratio, gross_margin
        from fundamental_pershare
        where ann_date >= %s and ann_date <= %s
        """,
        ("2018-01-01", end),
    )
    df["code"] = df["code"].astype(str)
    df["ann_date"] = pd.to_datetime(df["ann_date"])
    for col in ("bps", "rev_growth", "debt_ratio", "gross_margin"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.sort_values(["code", "ann_date"])


def load_flow(start: str, end: str) -> pd.DataFrame:
    df = _frame(
        """
        select code, trade_date, main_net_ratio
        from capital_flow
        where period = 'L2_daily'
          and trade_date >= %s and trade_date <= %s
        """,
        (start, end),
    )
    if df.empty:
        return pd.DataFrame(columns=["code", "trade_date", "flow20"])
    df["code"] = df["code"].astype(str)
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    df["main_net_ratio"] = pd.to_numeric(df["main_net_ratio"], errors="coerce")
    df = df.sort_values(["code", "trade_date"])
    df["flow20"] = df.groupby("code", sort=False)["main_net_ratio"].transform(
        lambda s: s.rolling(20, min_periods=20).mean()
    )
    return df[["code", "trade_date", "flow20"]]


def load_hs300(start: str, end: str) -> pd.Series:
    df = _frame(
        """
        select trade_date::date as trade_date, close
        from ohlcv
        where period = 'D' and code = '399300'
          and trade_date >= %s and trade_date <= %s
        """,
        (start, end),
    )
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    return df.set_index("trade_date")["close"].sort_index()


def load_delist() -> dict[str, pd.Timestamp]:
    rows = fetch_all(
        """
        select code, delist_date
        from stock_info
        where delist_date is not null and is_mainboard = true
        """
    )
    out = {}
    for row in rows:
        out[str(row["code"])] = pd.Timestamp(row["delist_date"])
    return out


def add_features(px: pd.DataFrame) -> pd.DataFrame:
    g = px.groupby("code", sort=False)
    px["raw_close"] = px["close"] / px["adj_factor"]
    px["amt20"] = g["amount"].transform(lambda s: s.rolling(20, min_periods=20).mean())
    px["n_hist"] = g.cumcount() + 1
    px["ret1"] = g["close"].pct_change()
    px["vol60"] = g["ret1"].transform(lambda s: s.rolling(60, min_periods=60).std())
    return px


def asof_fundamentals(fund: pd.DataFrame, codes: pd.Index, asof: pd.Timestamp) -> pd.DataFrame:
    """公告日早于成交日的最新一条。"""
    sub = fund[fund.ann_date < asof]
    cols = ["code", "bps", "rev_growth", "debt_ratio", "gross_margin"]
    if sub.empty:
        return pd.DataFrame(columns=cols)
    latest = sub.groupby("code", sort=False).tail(1)
    return latest.loc[latest.code.isin(codes), cols]


def eligible(day: pd.DataFrame, signal_day: pd.Timestamp) -> pd.DataFrame:
    listed = day.list_date.isna() | (day.list_date <= signal_day)
    alive = day.delist_date.isna() | (day.delist_date > signal_day)
    return day[
        listed
        & alive
        & (day.n_hist >= 60)
        & (day.raw_close >= 5)
        & (day.amt20 >= 20_000_000)
        & day.close.notna()
        & (day.close > 0)
        & day.adj_factor.notna()
        & (day.adj_factor > 0)
        & (day.suspend_flag.fillna(0) != 1)
    ].copy()


def score_pool(day: pd.DataFrame, signal_day: pd.Timestamp) -> pd.DataFrame:
    pool = eligible(day, signal_day)
    pool = pool[
        pool.bps.notna()
        & (pool.bps > 0)
        & pool.gross_margin.notna()
        & pool.debt_ratio.notna()
        & pool.rev_growth.notna()
        & pool.vol60.notna()
        & (pool.vol60 > 0)
        & pool.flow20.notna()
    ].copy()
    if pool.empty:
        return pool
    pool["pb"] = pool.raw_close / pool.bps
    pool = pool[pool.pb > 0].copy()
    if pool.empty:
        return pool
    pool["s_value"] = 1.0 - pool.pb.rank(pct=True)
    pool["s_quality"] = pool.gross_margin.rank(pct=True)
    pool["s_safety"] = 1.0 - pool.debt_ratio.rank(pct=True)
    pool["s_growth"] = pool.rev_growth.rank(pct=True)
    pool["s_lowvol"] = 1.0 - pool.vol60.rank(pct=True)
    pool["s_flow"] = pool.flow20.rank(pct=True)
    pool["score"] = pool.loc[:, list(SCORE_COLS)].mean(axis=1)
    return pool.sort_values(["score", "code"], ascending=[False, True])


def pick(scheme: str, day: pd.DataFrame, signal_day: pd.Timestamp) -> tuple[list[str], pd.DataFrame]:
    if scheme == "EW":
        pool = eligible(day, signal_day)
        return pool.code.tolist(), pool
    ranked = score_pool(day, signal_day)
    if ranked.empty:
        return [], ranked
    chosen = ranked.head(HOLD_N)
    return chosen.code.tolist(), chosen


def _limit_up(open_px, pre_close) -> bool:
    if pd.isna(open_px) or pd.isna(pre_close) or pre_close <= 0 or open_px <= 0:
        return True
    return float(open_px) / float(pre_close) - 1.0 >= LIMIT


def _limit_down(open_px, pre_close) -> bool:
    if pd.isna(open_px) or pd.isna(pre_close) or pre_close <= 0 or open_px <= 0:
        return True
    return float(open_px) / float(pre_close) - 1.0 <= -LIMIT


def backtest(
    scheme: str,
    panel: pd.DataFrame,
    fund: pd.DataFrame,
    dates: list[pd.Timestamp],
    delist: dict[str, pd.Timestamp],
) -> tuple[pd.DataFrame, pd.DataFrame]:
    by_date = {d: f for d, f in panel.groupby("trade_date", sort=False)}
    opens = panel.pivot_table(index="trade_date", columns="code", values="open", aggfunc="last")
    closes = panel.pivot_table(index="trade_date", columns="code", values="close", aggfunc="last")
    pres = panel.pivot_table(index="trade_date", columns="code", values="pre_close", aggfunc="last")

    weights: dict[str, float] = {}
    last_close: dict[str, float] = {}
    cash = 1.0
    equity = 1.0
    rows = []
    holds = []
    prev_month = None

    for i, day in enumerate(dates):
        month = (day.year, day.month)
        rebalance = prev_month != month
        prev_month = month
        turnover_buy = 0.0
        turnover_sell = 0.0
        signal_day = None if i == 0 else dates[i - 1]

        if weights and i > 0:
            prev = dates[i - 1]
            grown = {}
            port = cash
            for code, w in weights.items():
                c0 = closes.at[prev, code] if code in closes.columns else np.nan
                o1 = opens.at[day, code] if code in opens.columns else np.nan
                if pd.notna(c0) and pd.notna(o1) and c0 > 0 and o1 > 0:
                    grown[code] = w * float(o1) / float(c0)
                    last_close[code] = float(c0)
                else:
                    grown[code] = w
                port += grown[code]
            if port > 0:
                weights = {c: v / port for c, v in grown.items()}
                cash = cash / port
                equity *= port

        # 退市且当天没有行情：按最后收盘价离开，避免仓位被冻住。
        if weights:
            kept = {}
            sold = 0.0
            for code, w in weights.items():
                c1 = closes.at[day, code] if code in closes.columns else np.nan
                gone = delist.get(code)
                if (pd.isna(c1) or c1 <= 0) and gone is not None and gone <= day:
                    cash += w
                    sold += w
                else:
                    kept[code] = w
                    if pd.notna(c1) and c1 > 0:
                        last_close[code] = float(c1)
            if sold > 0:
                equity *= 1.0 - sold * SELL_COST
                weights = kept
                turnover_sell += sold

        if rebalance and signal_day is not None:
            snap = by_date.get(signal_day, pd.DataFrame()).copy()
            chosen = pd.DataFrame()
            if not snap.empty:
                fund_asof = asof_fundamentals(fund, snap.code, day)
                snap = snap.merge(fund_asof, on="code", how="left")
                target, chosen = pick(scheme, snap, signal_day)
            else:
                target = []
            target_set = set(target)

            kept = {}
            for code, w in weights.items():
                o1 = opens.at[day, code] if code in opens.columns else np.nan
                pre = pres.at[day, code] if code in pres.columns else np.nan
                can_sell = pd.notna(o1) and o1 > 0 and not _limit_down(o1, pre)
                if code in target_set or not can_sell:
                    kept[code] = w
                else:
                    cash += w
            weights = kept

            buyable = []
            for code in target:
                if code in weights:
                    continue
                o1 = opens.at[day, code] if code in opens.columns else np.nan
                pre = pres.at[day, code] if code in pres.columns else np.nan
                if pd.notna(o1) and o1 > 0 and not _limit_up(o1, pre):
                    buyable.append(code)

            locked = {c: w for c, w in weights.items() if c not in target_set}
            locked_w = sum(locked.values())
            free = max(0.0, 1.0 - locked_w)
            new_w = dict(locked)
            if target and free > 0:
                slot = free / len(target)
                for code in target:
                    old = weights.get(code, 0.0)
                    o1 = opens.at[day, code] if code in opens.columns else np.nan
                    pre = pres.at[day, code] if code in pres.columns else np.nan
                    if old <= 1e-12:
                        if code in buyable:
                            new_w[code] = slot
                        continue
                    if slot > old + 1e-12:
                        if pd.isna(o1) or o1 <= 0 or _limit_up(o1, pre):
                            new_w[code] = old
                        else:
                            new_w[code] = slot
                    elif slot < old - 1e-12:
                        if pd.isna(o1) or o1 <= 0 or _limit_down(o1, pre):
                            new_w[code] = old
                        else:
                            new_w[code] = slot
                    else:
                        new_w[code] = old
            total = sum(new_w.values())
            if total > 1.0 + 1e-8:
                scale = 1.0 / total
                new_w = {c: w * scale for c, w in new_w.items()}
            turnover_buy = 0.0
            turnover_sell = 0.0
            for code in set(weights) | set(new_w):
                delta = new_w.get(code, 0.0) - weights.get(code, 0.0)
                if delta > 0:
                    turnover_buy += delta
                elif delta < 0:
                    turnover_sell += -delta
            weights = {c: w for c, w in new_w.items() if w > 1e-12}
            cash = max(0.0, 1.0 - sum(weights.values()))
            cost = turnover_buy * BUY_COST + turnover_sell * SELL_COST
            equity *= 1.0 - cost

            if scheme == "MF" and not chosen.empty:
                for rec in chosen.itertuples(index=False):
                    holds.append(
                        {
                            "signal_date": signal_day.strftime("%Y-%m-%d"),
                            "trade_date": day.strftime("%Y-%m-%d"),
                            "code": rec.code,
                            "score": float(rec.score),
                            "pb": float(rec.pb),
                            "gross_margin": float(rec.gross_margin),
                            "debt_ratio": float(rec.debt_ratio),
                            "rev_growth": float(rec.rev_growth),
                            "vol60": float(rec.vol60),
                            "flow20": float(rec.flow20),
                        }
                    )

        if weights:
            grown = {}
            port = cash
            for code, w in weights.items():
                o1 = opens.at[day, code] if code in opens.columns else np.nan
                c1 = closes.at[day, code] if code in closes.columns else np.nan
                if pd.notna(o1) and pd.notna(c1) and o1 > 0 and c1 > 0:
                    grown[code] = w * float(c1) / float(o1)
                    last_close[code] = float(c1)
                else:
                    grown[code] = w
                port += grown[code]
            if port > 0:
                weights = {c: v / port for c, v in grown.items()}
                cash = cash / port
                equity *= port

        rows.append(
            {
                "date": day.strftime("%Y-%m-%d"),
                "equity": equity,
                "n_hold": len(weights),
                "cash": cash,
                "turnover": turnover_buy + turnover_sell,
            }
        )

    curve = pd.DataFrame(rows)
    curve["daily_return"] = curve["equity"].pct_change().fillna(curve["equity"] - 1.0)
    return curve, pd.DataFrame(holds)


def summarize(name: str, curve: pd.DataFrame) -> dict:
    r = curve["daily_return"].astype(float)
    nav = curve["equity"].astype(float)
    ann = float(nav.iloc[-1] ** (252 / max(len(r), 1)) - 1.0)
    mdd = float((nav / nav.cummax() - 1.0).min())
    tmp = curve.copy()
    tmp["year"] = tmp["date"].str[:4]
    years = {}
    prev = 1.0
    for year, sub in tmp.groupby("year"):
        years[str(year)] = float(sub.equity.iloc[-1] / prev - 1.0)
        prev = float(sub.equity.iloc[-1])
    pos_years = sum(1 for value in years.values() if value > 0)
    row = {
        "scheme": name,
        "days": int(len(curve)),
        "cum": float(nav.iloc[-1] - 1.0),
        "ann": ann,
        "mdd": mdd,
        "avg_hold": float(curve.n_hold.mean()),
        "avg_turnover": float(curve.turnover.mean()),
        "pass_gate": bool(ann >= 0.10 and mdd >= -0.20 and pos_years >= 2),
    }
    for year, value in years.items():
        row[f"y{year}"] = value
    return row


def hs300_curve(hs: pd.Series, dates: list[pd.Timestamp], base_date: pd.Timestamp | None = None) -> pd.DataFrame:
    px = hs.reindex(dates).ffill()
    base = float(hs.loc[base_date]) if base_date is not None and base_date in hs.index else float(px.iloc[0])
    nav = px / base
    curve = pd.DataFrame(
        {
            "date": [d.strftime("%Y-%m-%d") for d in dates],
            "equity": nav.to_numpy(),
            "n_hold": 1,
            "cash": 0.0,
            "turnover": 0.0,
        }
    )
    curve["daily_return"] = curve["equity"].pct_change().fillna(0.0)
    return curve


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default=START)
    parser.add_argument("--end", default=END)
    parser.add_argument("--load-start", default=LOAD_START)
    parser.add_argument("--out", default=str(OUT))
    parser.add_argument("--schemes", default="EW,MF")
    args = parser.parse_args()
    start, end = args.start, args.end
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    print("loading", flush=True)
    px = add_features(load_prices(args.load_start, end))
    flow = load_flow(args.load_start, end)
    px = px.merge(flow, on=["code", "trade_date"], how="left")
    print(f"flow rows {len(flow)}", flush=True)
    fund = load_fundamentals(end)
    hs = load_hs300(args.load_start, end)
    delist = load_delist()
    all_dates = sorted(pd.Timestamp(d) for d in px.trade_date.unique())
    dates = [d for d in all_dates if start <= d.strftime("%Y-%m-%d") <= end]
    lead = [d for d in all_dates if d < dates[0]]
    run_dates = ([lead[-1]] if lead else []) + dates
    print(f"panel {len(px)} days {len(dates)} fund {len(fund)}", flush=True)

    summaries = []
    hs_curve = hs300_curve(hs, dates, base_date=run_dates[0] if run_dates[0] < dates[0] else None)
    hs_curve.to_csv(out / "curve_HS300.csv", index=False)
    row = summarize("HS300", hs_curve)
    summaries.append(row)
    print(row, flush=True)

    for scheme in [s.strip() for s in args.schemes.split(",") if s.strip()]:
        print(f"run {scheme}", flush=True)
        curve, holds = backtest(scheme, px, fund, run_dates, delist)
        lead_equity = float(curve.loc[curve.date < start, "equity"].iloc[-1]) if (curve.date < start).any() else 1.0
        curve = curve[curve.date >= start].reset_index(drop=True)
        curve["daily_return"] = curve["equity"].pct_change()
        curve.loc[0, "daily_return"] = float(curve.loc[0, "equity"]) / lead_equity - 1.0
        curve.to_csv(out / f"curve_{scheme}.csv", index=False)
        if not holds.empty:
            holds.to_csv(out / f"holdings_{scheme}.csv", index=False)
        row = summarize(scheme, curve)
        summaries.append(row)
        print(row, flush=True)

    pd.DataFrame(summaries).to_csv(out / "summary.csv", index=False)
    print("done", flush=True)
    close_storage()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
