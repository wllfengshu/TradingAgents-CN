"""股票截面研究回测。规则见 PLAN.md。不改生产配置。"""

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


def _frame(sql: str, params: tuple) -> pd.DataFrame:
    rows = fetch_all(sql, params)
    df = pd.DataFrame(rows)
    return df


def load_prices(load_start: str, end: str, drop_st: bool = True) -> pd.DataFrame:
    parts = []
    y0 = int(load_start[:4])
    y1 = int(end[:4])
    st_sql = "and coalesce(s.is_st, false) = false" if drop_st else ""
    for year in range(y0, y1 + 1):
        start = load_start if year == y0 else f"{year}-01-01"
        stop = end if year == y1 else f"{year}-12-31"
        df = _frame(
            f"""
            select o.code, o.trade_date::date as trade_date,
                   o.open, o.close, o.pre_close, o.amount, o.adj_factor, o.turnover_rate
            from ohlcv o
            join stock_info s on s.code = o.code
            where o.period = 'D'
              and o.trade_date >= %s and o.trade_date <= %s
              and s.is_mainboard = true
              {st_sql}
            """,
            (start, stop),
        )
        parts.append(df)
        print(f"prices {year} {len(df)}", flush=True)
    px = pd.concat(parts, ignore_index=True)
    px["code"] = px["code"].astype(str)
    px["trade_date"] = pd.to_datetime(px["trade_date"])
    for col in ("open", "close", "pre_close", "amount", "adj_factor", "turnover_rate"):
        px[col] = pd.to_numeric(px[col], errors="coerce")
    px = px.sort_values(["code", "trade_date"]).drop_duplicates(["code", "trade_date"])
    return px


def load_fundamentals(end: str) -> pd.DataFrame:
    df = _frame(
        """
        select code, ann_date, bps, profit_growth, rev_growth, debt_ratio, gross_margin
        from fundamental_pershare
        where ann_date >= %s and ann_date <= %s
        """,
        ("2018-01-01", end),
    )
    df["code"] = df["code"].astype(str)
    df["ann_date"] = pd.to_datetime(df["ann_date"])
    for col in ("bps", "profit_growth", "rev_growth", "debt_ratio", "gross_margin"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df.sort_values(["code", "ann_date"])


def load_holders() -> pd.DataFrame:
    df = _frame(
        """
        select code, ann_date, shareholder
        from fundamental_holder
        where ann_date is not null and shareholder is not null
        """,
        (),
    )
    df["code"] = df["code"].astype(str)
    df["ann_date"] = pd.to_datetime(df["ann_date"])
    df["shareholder"] = pd.to_numeric(df["shareholder"], errors="coerce")
    df = df.dropna(subset=["shareholder"]).sort_values(["code", "ann_date"])
    df["prev_holder"] = df.groupby("code", sort=False)["shareholder"].shift(1)
    df["holder_chg"] = df["shareholder"] / df["prev_holder"] - 1.0
    return df


def asof_holders(holders: pd.DataFrame, codes: pd.Index, asof: pd.Timestamp) -> pd.DataFrame:
    sub = holders[holders.ann_date < asof]
    if sub.empty:
        return pd.DataFrame(columns=["code", "holder_chg"])
    latest = sub.groupby("code", sort=False).tail(1)
    return latest.loc[latest.code.isin(codes), ["code", "holder_chg"]]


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


def add_features(px: pd.DataFrame) -> pd.DataFrame:
    g = px.groupby("code", sort=False)
    px["raw_close"] = px["close"] / px["adj_factor"]
    px["amt20"] = g["amount"].transform(lambda s: s.rolling(20, min_periods=20).mean())
    px["n_hist"] = g.cumcount() + 1
    px["ret1"] = g["close"].pct_change()
    px["vol60"] = g["ret1"].transform(lambda s: s.rolling(60, min_periods=60).std())
    px["ret20"] = g["close"].transform(lambda s: s / s.shift(20) - 1.0)
    px["ret60"] = g["close"].transform(lambda s: s / s.shift(60) - 1.0)
    px["ret120"] = g["close"].transform(lambda s: s / s.shift(120) - 1.0)
    px["ma120"] = g["close"].transform(lambda s: s.rolling(120, min_periods=120).mean())
    px["ma120_lag20"] = g["ma120"].shift(20)
    px["turn20"] = g["turnover_rate"].transform(lambda s: s.rolling(20, min_periods=20).mean())
    return px


def asof_fundamentals(fund: pd.DataFrame, codes: pd.Index, asof: pd.Timestamp) -> pd.DataFrame:
    """公告日早于 asof 的最新一条。asof 是成交日。"""
    sub = fund[fund.ann_date < asof]
    if sub.empty:
        return pd.DataFrame(
            columns=["code", "bps", "profit_growth", "rev_growth", "debt_ratio", "gross_margin"]
        )
    latest = sub.groupby("code", sort=False).tail(1)
    cols = ["code", "bps", "profit_growth", "rev_growth", "debt_ratio", "gross_margin"]
    return latest.loc[latest.code.isin(codes), cols]


def eligible(day: pd.DataFrame) -> pd.DataFrame:
    return day[
        (day.n_hist >= 60)
        & (day.raw_close >= 5)
        & (day.amt20 >= 20_000_000)
        & day.close.notna()
        & (day.close > 0)
        & day.adj_factor.notna()
        & (day.adj_factor > 0)
    ].copy()


def pick(scheme: str, day: pd.DataFrame) -> list[str]:
    pool = eligible(day)
    if pool.empty:
        return []
    if scheme == "EW":
        return pool.code.tolist()
    if scheme == "V1":
        pool = pool[pool.bps.notna() & (pool.bps > 0)]
        pool = pool.assign(pb=pool.raw_close / pool.bps)
        pool = pool[pool.pb > 0]
        return pool.nsmallest(HOLD_N, "pb").code.tolist()
    if scheme == "V2":
        pool = pool[
            pool.profit_growth.notna()
            & (pool.profit_growth > 0)
            & pool.debt_ratio.notna()
            & (pool.debt_ratio < 60)
        ]
        return pool.nlargest(HOLD_N, "profit_growth").code.tolist()
    if scheme == "V3":
        pool = pool[pool.vol60.notna() & (pool.vol60 > 0)]
        return pool.nsmallest(HOLD_N, "vol60").code.tolist()
    if scheme == "V4":
        pool = pool[pool.ret60.notna() & pool.ret20.notna() & (pool.ret60 > 0)]
        if pool.empty:
            return []
        cut = pool.ret20.quantile(0.90)
        pool = pool[pool.ret20 < cut]
        return pool.nlargest(HOLD_N, "ret60").code.tolist()
    if scheme == "V5":
        pool = pool[
            pool.bps.notna()
            & (pool.bps > 0)
            & pool.profit_growth.notna()
            & (pool.profit_growth > 0)
        ]
        pool = pool.assign(pb=pool.raw_close / pool.bps)
        pool = pool[pool.pb > 0]
        if pool.empty:
            return []
        score = (1.0 - pool.pb.rank(pct=True)) + pool.profit_growth.rank(pct=True)
        pool = pool.assign(score=score)
        return pool.nlargest(HOLD_N, "score").code.tolist()
    if scheme == "Q1":
        pool = pool[
            pool.gross_margin.notna()
            & pool.debt_ratio.notna()
            & (pool.debt_ratio < 60)
        ]
        return pool.nlargest(HOLD_N, "gross_margin").code.tolist()
    if scheme == "Q2":
        pool = pool[
            pool.rev_growth.notna()
            & (pool.rev_growth > 0)
            & pool.profit_growth.notna()
            & (pool.profit_growth > 0)
            & pool.debt_ratio.notna()
            & (pool.debt_ratio < 60)
        ]
        return pool.nlargest(HOLD_N, "rev_growth").code.tolist()
    if scheme == "Q3":
        pool = pool[
            pool.ma120.notna()
            & pool.ma120_lag20.notna()
            & pool.ret120.notna()
            & (pool.close > pool.ma120)
            & (pool.ma120 > pool.ma120_lag20)
        ]
        return pool.nlargest(HOLD_N, "ret120").code.tolist()
    if scheme == "Q4":
        pool = pool[
            pool.flow20.notna()
            & (pool.flow20 > 0)
            & pool.vol60.notna()
            & (pool.vol60 > 0)
        ]
        return pool.nsmallest(HOLD_N, "vol60").code.tolist()
    if scheme == "H1":
        pool = pool[pool.holder_chg.notna() & (pool.holder_chg < 0)]
        return pool.nsmallest(HOLD_N, "holder_chg").code.tolist()
    if scheme == "H2":
        pool = pool[pool.turn20.notna() & (pool.turn20 > 0)]
        return pool.nsmallest(HOLD_N, "turn20").code.tolist()
    raise ValueError(scheme)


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
    holders: pd.DataFrame | None = None,
) -> pd.DataFrame:
    by_date = {d: f for d, f in panel.groupby("trade_date", sort=False)}
    opens = panel.pivot_table(index="trade_date", columns="code", values="open", aggfunc="last")
    closes = panel.pivot_table(index="trade_date", columns="code", values="close", aggfunc="last")
    pres = panel.pivot_table(index="trade_date", columns="code", values="pre_close", aggfunc="last")

    weights: dict[str, float] = {}
    cash = 1.0
    equity = 1.0
    rows = []
    prev_month = None

    for i, day in enumerate(dates):
        month = (day.year, day.month)
        rebalance = prev_month != month
        prev_month = month
        turnover_buy = 0.0
        turnover_sell = 0.0

        if i == 0:
            # 第一天开盘前没有持仓。收盘后的信号留到下一天。
            signal_day = None
        else:
            signal_day = dates[i - 1]

        # 隔夜：昨收到今开
        if weights and i > 0:
            prev = dates[i - 1]
            grown = {}
            port = cash
            for code, w in weights.items():
                c0 = closes.at[prev, code] if code in closes.columns else np.nan
                o1 = opens.at[day, code] if code in opens.columns else np.nan
                if pd.notna(c0) and pd.notna(o1) and c0 > 0 and o1 > 0:
                    grown[code] = w * float(o1) / float(c0)
                else:
                    grown[code] = w
                port += grown[code]
            if port > 0:
                weights = {c: v / port for c, v in grown.items()}
                cash = cash / port
                equity *= port

        if rebalance and signal_day is not None:
            snap = by_date.get(signal_day, pd.DataFrame()).copy()
            if not snap.empty:
                fund_asof = asof_fundamentals(fund, snap.code, day)
                snap = snap.merge(fund_asof, on="code", how="left")
                if holders is not None:
                    snap = snap.merge(asof_holders(holders, snap.code, day), on="code", how="left")
            target = pick(scheme, snap) if not snap.empty else []
            target_set = set(target)

            # 先卖：不在目标里、且今天能卖的
            kept = {}
            for code, w in weights.items():
                o1 = opens.at[day, code] if code in opens.columns else np.nan
                pre = pres.at[day, code] if code in pres.columns else np.nan
                can_sell = pd.notna(o1) and o1 > 0 and not _limit_down(o1, pre)
                if code in target_set or not can_sell:
                    kept[code] = w
                else:
                    cash += w
                    turnover_sell += w
            weights = kept

            # 再买：目标里还没有、今天能买的
            buyable = []
            for code in target:
                if code in weights:
                    continue
                o1 = opens.at[day, code] if code in opens.columns else np.nan
                pre = pres.at[day, code] if code in pres.columns else np.nan
                if pd.notna(o1) and o1 > 0 and not _limit_up(o1, pre):
                    buyable.append(code)

            # 卖不掉的非目标仓位保留。目标里买不到的名额留现金，不把仓位挤到别的股票上。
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

        # 日内：今开到今收
        if weights:
            grown = {}
            port = cash
            for code, w in weights.items():
                o1 = opens.at[day, code] if code in opens.columns else np.nan
                c1 = closes.at[day, code] if code in closes.columns else np.nan
                if pd.notna(o1) and pd.notna(c1) and o1 > 0 and c1 > 0:
                    grown[code] = w * float(c1) / float(o1)
                else:
                    grown[code] = w
                port += grown[code]
            day_ret_base = equity
            if port > 0:
                weights = {c: v / port for c, v in grown.items()}
                cash = cash / port
                equity *= port
            daily = equity / day_ret_base - 1.0 if day_ret_base else 0.0
        else:
            daily = 0.0

        # 成本已在开盘时扣过，日收益用收盘净值相对昨收。下面用净值序列重算。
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
    return curve


def summarize(name: str, curve: pd.DataFrame) -> dict:
    r = curve["daily_return"].astype(float)
    nav = curve["equity"].astype(float)
    ann = float(nav.iloc[-1] ** (252 / max(len(r), 1)) - 1.0)
    mdd = float((nav / nav.cummax() - 1.0).min())
    tmp = curve.copy()
    tmp["year"] = tmp["date"].str[:4]
    years = {}
    for year, sub in tmp.groupby("year"):
        years[str(year)] = float(sub.equity.iloc[-1] / sub.equity.iloc[0] / (1.0 + sub.daily_return.iloc[0]) - 1.0)
        # 年收益用年初前一日净值。第一年从 1 起。
    # 重算年收益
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
    parser.add_argument("--schemes", default="EW,V1,V2,V3,V4,V5")
    parser.add_argument("--with-flow", action="store_true")
    parser.add_argument("--with-holders", action="store_true")
    parser.add_argument("--keep-st", action="store_true")
    args = parser.parse_args()
    start, end = args.start, args.end
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    print("loading", flush=True)
    px = add_features(load_prices(args.load_start, end, drop_st=not args.keep_st))
    if args.with_flow:
        flow = load_flow(args.load_start, end)
        px = px.merge(flow, on=["code", "trade_date"], how="left")
        print(f"flow rows {len(flow)}", flush=True)
    else:
        px["flow20"] = np.nan
    fund = load_fundamentals(end)
    holders = load_holders() if args.with_holders else None
    if holders is not None:
        print(f"holder rows {len(holders)}", flush=True)
    hs = load_hs300(args.load_start, end)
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
        curve = backtest(scheme, px, fund, run_dates, holders=holders)
        lead_equity = float(curve.loc[curve.date < start, "equity"].iloc[-1]) if (curve.date < start).any() else 1.0
        curve = curve[curve.date >= start].reset_index(drop=True)
        curve["daily_return"] = curve["equity"].pct_change()
        curve.loc[0, "daily_return"] = float(curve.loc[0, "equity"]) / lead_equity - 1.0
        curve.to_csv(out / f"curve_{scheme}.csv", index=False)
        row = summarize(scheme, curve)
        summaries.append(row)
        print(row, flush=True)

    pd.DataFrame(summaries).to_csv(out / "summary.csv", index=False)
    print("done", flush=True)
    close_storage()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
