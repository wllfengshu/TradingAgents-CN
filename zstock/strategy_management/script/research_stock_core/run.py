"""Stock-core research backtests. Does not read or write production config."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))

from zstock.data_management.db.connection import close_storage, fetch_all

OUT = Path(__file__).resolve().parent / "out_2024_2026"
START = "2024-01-02"
END = "2026-12-30"
LOAD_START = "2023-01-01"
BUY_COST = 0.0010
SELL_COST = 0.0015


def load_panel() -> tuple[pd.DataFrame, pd.DataFrame]:
    rows = fetch_all(
        """
        select o.code, o.trade_date, o.open, o.close, o.amount
        from ohlcv o
        join stock_info s on s.code = o.code
        where o.period = 'D'
          and o.trade_date >= %s and o.trade_date <= %s
          and s.is_mainboard = true
          and coalesce(s.is_st, false) = false
        """,
        (LOAD_START, END),
    )
    stocks = pd.DataFrame(rows)
    stocks["trade_date"] = pd.to_datetime(stocks["trade_date"])
    stocks["code"] = stocks["code"].astype(str).str.zfill(6)
    for col in ("open", "close", "amount"):
        stocks[col] = pd.to_numeric(stocks[col], errors="coerce")
    idx = pd.DataFrame(
        fetch_all(
            """
            select trade_date, close
            from ohlcv
            where code = '399300' and period = 'D'
              and trade_date >= %s and trade_date <= %s
            order by trade_date
            """,
            (LOAD_START, END),
        )
    )
    idx["trade_date"] = pd.to_datetime(idx["trade_date"])
    idx["close"] = pd.to_numeric(idx["close"], errors="coerce")
    return stocks, idx


def add_features(stocks: pd.DataFrame, idx: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    stocks = stocks.sort_values(["code", "trade_date"]).copy()
    g = stocks.groupby("code", sort=False)
    stocks["ret20"] = g["close"].pct_change(20)
    stocks["ret60"] = g["close"].pct_change(60)
    stocks["ret120"] = g["close"].pct_change(120)
    stocks["ma20"] = g["close"].transform(lambda s: s.rolling(20, min_periods=20).mean())
    stocks["ma60"] = g["close"].transform(lambda s: s.rolling(60, min_periods=60).mean())
    stocks["ma120"] = g["close"].transform(lambda s: s.rolling(120, min_periods=120).mean())
    stocks["ma20_prev"] = g["ma20"].shift(5)
    stocks["ma60_prev"] = g["ma60"].shift(5)
    stocks["high60"] = g["close"].transform(lambda s: s.rolling(60, min_periods=60).max())
    stocks["amt20"] = g["amount"].transform(lambda s: s.rolling(20, min_periods=20).mean())
    stocks["liquid"] = (
        (stocks["close"] >= 5)
        & (stocks["amt20"] >= 20_000_000)
        & stocks["ma20"].notna()
    )
    idx = idx.sort_values("trade_date").copy()
    idx["ma120"] = idx["close"].rolling(120, min_periods=120).mean()
    idx["ret20"] = idx["close"].pct_change(20)
    idx["ret60"] = idx["close"].pct_change(60)
    idx["vol20"] = idx["close"].pct_change().rolling(20, min_periods=20).std() * np.sqrt(252)
    return stocks, idx


def _top(frame: pd.DataFrame, score: str, n: int) -> list[str]:
    if frame.empty:
        return []
    picked = frame.nlargest(n, score)
    return picked["code"].tolist()


def pick(scheme: str, day: pd.DataFrame, index_row: pd.Series, held: list[str], month_start: bool) -> list[str]:
    liquid = day[day["liquid"]].copy()
    if scheme == "S01":
        ok = liquid[(liquid.close > liquid.ma20) & (liquid.ma20 > liquid.ma20_prev)]
        return _top(ok, "ret20", 8)
    if scheme == "S02":
        ok = liquid[(liquid.close > liquid.ma20) & (liquid.ma20 > liquid.ma20_prev)]
        return _top(ok, "ret20", 15)
    if scheme == "S03":
        idx20 = float(index_row.ret20) if pd.notna(index_row.ret20) else np.nan
        ok = liquid[(liquid.ret60 > 0) & (liquid.ret20 > idx20) & (liquid.close > liquid.ma20)]
        chosen = _top(ok, "ret60", 10)
        if month_start:
            return chosen
        alive = set(ok.code)
        return [code for code in held if code in alive]
    if scheme == "S04":
        ok = liquid[(liquid.close >= liquid.high60) & (liquid.close > liquid.ma20)]
        chosen = _top(ok, "ret20", 8)
        alive = set(liquid.loc[liquid.close > liquid.ma20, "code"])
        kept = [code for code in held if code in alive]
        for code in chosen:
            if code not in kept and len(kept) < 8:
                kept.append(code)
        return kept
    if scheme == "S05":
        near = (liquid.close >= liquid.ma20 * 0.98) & (liquid.close <= liquid.ma20 * 1.02)
        ok = liquid[near & (liquid.ma60 > liquid.ma60_prev) & (liquid.ret20 > 0) & (liquid.close > liquid.ma60)]
        chosen = _top(ok, "ret60", 8)
        alive = set(liquid.loc[liquid.close > liquid.ma60, "code"])
        kept = [code for code in held if code in alive]
        for code in chosen:
            if code not in kept and len(kept) < 8:
                kept.append(code)
        return kept
    if scheme == "S06":
        ok = liquid[(liquid.close > liquid.ma20) & (liquid.ma20 > liquid.ma20_prev)]
        if month_start:
            return _top(ok, "ret20", 8)
        alive = set(ok.code)
        return [code for code in held if code in alive]
    if scheme == "S07":
        idx20 = float(index_row.ret20) if pd.notna(index_row.ret20) else np.nan
        idx60 = float(index_row.ret60) if pd.notna(index_row.ret60) else np.nan
        ok = liquid[
            (liquid.ret20 > idx20)
            & (liquid.ret60 > idx60)
            & (liquid.close > liquid.ma20)
        ]
        return _top(ok, "ret20", 8)
    if scheme == "S08":
        if not (pd.notna(index_row.ma120) and index_row.close > index_row.ma120):
            return []
        return pick("S01", day, index_row, held, month_start)
    if scheme == "S09":
        return pick("S01", day, index_row, held, month_start)
    if scheme == "S10":
        ok = liquid[(liquid.ret120 > 0) & (liquid.close > liquid.ma120)]
        return _top(ok, "ret120", 10)
    if scheme == "S11":
        breadth = float((liquid.close > liquid.ma20).mean()) if len(liquid) else 0.0
        if breadth < 0.5:
            return []
        return pick("S01", day, index_row, held, month_start)
    if scheme == "S12":
        ok = liquid[(liquid.close > liquid.ma60) & (liquid.ma60 > liquid.ma60_prev)]
        return _top(ok, "ret60", 8)
    raise ValueError(scheme)


def exposure(scheme: str, index_row: pd.Series) -> float:
    if scheme != "S09":
        return 1.0
    vol = float(index_row.vol20) if pd.notna(index_row.vol20) else np.nan
    if not np.isfinite(vol) or vol <= 0:
        return 0.0
    return float(min(1.0, 0.15 / vol))


def backtest(scheme: str, stocks: pd.DataFrame, idx: pd.DataFrame) -> pd.DataFrame:
    dates = [d for d in idx.trade_date.tolist() if START <= d.strftime("%Y-%m-%d") <= END]
    by_date = {d: frame for d, frame in stocks.groupby("trade_date", sort=False)}
    idx_by = idx.set_index("trade_date")
    close = stocks.pivot(index="trade_date", columns="code", values="close").sort_index()
    held: list[str] = []
    prev_w: dict[str, float] = {}
    rows = []
    equity = 1.0
    prev_month = None
    for i, day in enumerate(dates):
        month = (day.year, day.month)
        month_start = prev_month != month
        prev_month = month
        frame = by_date.get(day)
        index_row = idx_by.loc[day]
        if frame is None or frame.empty:
            target = []
        else:
            target = pick(scheme, frame, index_row, held, month_start)
        scale = exposure(scheme, index_row)
        weight = (scale / len(target)) if target else 0.0
        new_w = {code: weight for code in target}
        # Signal is known at this close. Return starts on the next session.
        if i + 1 >= len(dates):
            break
        nxt = dates[i + 1]
        day_ret = 0.0
        if new_w and day in close.index and nxt in close.index:
            now = close.loc[day]
            later = close.loc[nxt]
            for code, w in new_w.items():
                p0 = now.get(code)
                p1 = later.get(code)
                if pd.notna(p0) and pd.notna(p1) and p0 > 0:
                    day_ret += w * (float(p1) / float(p0) - 1.0)
        buy = sum(max(0.0, new_w.get(c, 0.0) - prev_w.get(c, 0.0)) for c in set(new_w) | set(prev_w))
        sell = sum(max(0.0, prev_w.get(c, 0.0) - new_w.get(c, 0.0)) for c in set(new_w) | set(prev_w))
        cost = buy * BUY_COST + sell * SELL_COST
        net = day_ret - cost
        equity *= 1.0 + net
        rows.append(
            {
                "date": nxt.strftime("%Y-%m-%d"),
                "equity": equity,
                "daily_return": net,
                "n_hold": len(target),
                "exposure": scale if target else 0.0,
                "turnover": buy + sell,
            }
        )
        held = target
        prev_w = new_w
    return pd.DataFrame(rows)


def index_curve(idx: pd.DataFrame) -> pd.DataFrame:
    sub = idx[(idx.trade_date >= START) & (idx.trade_date <= END)].copy()
    sub["daily_return"] = sub["close"].pct_change().fillna(0.0)
    sub["equity"] = (1.0 + sub["daily_return"]).cumprod()
    sub["date"] = sub["trade_date"].dt.strftime("%Y-%m-%d")
    sub["n_hold"] = 1
    sub["exposure"] = 1.0
    sub["turnover"] = 0.0
    return sub[["date", "equity", "daily_return", "n_hold", "exposure", "turnover"]]


def summarize(name: str, curve: pd.DataFrame) -> dict:
    r = curve["daily_return"].astype(float)
    nav = (1.0 + r).cumprod()
    ann = float(nav.iloc[-1] ** (252 / len(r)) - 1.0)
    mdd = float((nav / nav.cummax() - 1.0).min())
    sharpe = float(r.mean() / r.std() * np.sqrt(252)) if r.std() > 0 else float("nan")
    years = {}
    tmp = curve.copy()
    tmp["year"] = tmp["date"].str[:4]
    for year, sub in tmp.groupby("year"):
        years[year] = float((1.0 + sub.daily_return).prod() - 1.0)
    return {
        "scheme": name,
        "days": int(len(curve)),
        "cum": float(nav.iloc[-1] - 1.0),
        "ann": ann,
        "mdd": mdd,
        "sharpe": sharpe,
        "avg_hold": float(curve["n_hold"].mean()),
        "avg_exposure": float(curve["exposure"].mean()),
        "y2024": years.get("2024"),
        "y2025": years.get("2025"),
        "y2026": years.get("2026"),
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading", flush=True)
    stocks, idx = load_panel()
    print(f"rows {len(stocks)} codes {stocks.code.nunique()}", flush=True)
    stocks, idx = add_features(stocks, idx)
    print("features ready", flush=True)
    summaries = [summarize("R00", index_curve(idx))]
    index_curve(idx).to_csv(OUT / "curve_R00.csv", index=False)
    for scheme in [f"S{i:02d}" for i in range(1, 13)]:
        print(f"run {scheme}", flush=True)
        curve = backtest(scheme, stocks, idx)
        curve.to_csv(OUT / f"curve_{scheme}.csv", index=False)
        summaries.append(summarize(scheme, curve))
        print(summaries[-1], flush=True)
    pd.DataFrame(summaries).to_csv(OUT / "summary.csv", index=False)
    print("done", flush=True)
    close_storage()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
