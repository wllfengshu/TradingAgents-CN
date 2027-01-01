"""Cross-sectional stock selection research. Does not change production config."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))

from zstock.data_management.db.connection import close_storage, fetch_all

OUT = Path(__file__).resolve().parent / "out_cs_2024_2026"
START = "2024-01-02"
END = "2026-12-30"
LOAD_START = "2023-11-01"
BUY_COST = 0.0010
SELL_COST = 0.0015


def _frame(sql: str, params: tuple) -> pd.DataFrame:
    df = pd.DataFrame(fetch_all(sql, params))
    if df.empty:
        return df
    if "trade_date" in df.columns:
        df["trade_date"] = pd.to_datetime(df["trade_date"])
    if "code" in df.columns:
        df["code"] = df["code"].astype(str).str.zfill(6)
    return df


def load() -> pd.DataFrame:
    px = _frame(
        """
        select o.code, o.trade_date, o.close, o.amount, o.pct_chg
        from ohlcv o
        join stock_info s on s.code = o.code
        where o.period = 'D'
          and o.trade_date >= %s and o.trade_date <= %s
          and s.is_mainboard = true
          and coalesce(s.is_st, false) = false
        """,
        (LOAD_START, END),
    )
    for col in ("close", "amount", "pct_chg"):
        px[col] = pd.to_numeric(px[col], errors="coerce")
    px = px.sort_values(["code", "trade_date"])
    px["amt20"] = px.groupby("code", sort=False)["amount"].transform(
        lambda s: s.rolling(20, min_periods=20).mean()
    )
    dragon = _frame(
        """
        select trade_date, code, sector_code,
               f31b_rps_percentile, f35_bollinger_trend, f35_bollinger_pass,
               f37_relative_strength, f42_drawdown_resilience, f33_consecutive_boards
        from factor_dragon
        where trade_date >= %s and trade_date <= %s
        """,
        (START, END),
    )
    sector = _frame(
        """
        select trade_date, sector_code, f21_rps_20d, f28_consistency,
               f29_sector_breadth, f41_sector_turnover_crowding,
               f30_sector_concentration, f23_limit_up_density, f24_max_consecutive
        from factor_sector
        where trade_date >= %s and trade_date <= %s
        """,
        (START, END),
    )
    force = _frame(
        """
        select trade_date, code, fcoop1_main_net_ratio
        from factor_force
        where trade_date >= %s and trade_date <= %s
        """,
        (START, END),
    )
    df = dragon.merge(px, on=["trade_date", "code"], how="inner")
    df = df.merge(sector, on=["trade_date", "sector_code"], how="left")
    df = df.merge(force, on=["trade_date", "code"], how="left")
    return df


def _rank(series: pd.Series) -> pd.Series:
    return series.rank(pct=True, method="average")


def prepare_day(day: pd.DataFrame) -> pd.DataFrame:
    out = day.copy()
    out = out[
        (out.close >= 5)
        & (out.amt20 >= 20_000_000)
        & out.f31b_rps_percentile.notna()
        & out.f35_bollinger_trend.notna()
    ]
    if out.empty:
        return out
    out["r_rps"] = _rank(out.f31b_rps_percentile)
    out["r_boll"] = _rank(out.f35_bollinger_trend)
    out["r_rs"] = _rank(out.f37_relative_strength)
    out["r_dd"] = _rank(out.f42_drawdown_resilience)
    out["r_f21"] = _rank(out.f21_rps_20d)
    out["r_f28"] = _rank(out.f28_consistency)
    out["r_f29"] = _rank(out.f29_sector_breadth)
    out["sector_score"] = out[["r_f21", "r_f28", "r_f29"]].mean(axis=1)
    out["stock_score"] = out[["r_rps", "r_boll", "r_rs", "r_dd"]].mean(axis=1)
    out["score_c2"] = 0.5 * out.r_rps + 0.5 * out.r_boll
    out["score_c3"] = 0.4 * out.sector_score + 0.6 * out.stock_score
    # Current sector score, polarity unchanged.
    out["r_f30"] = _rank(out.f30_sector_concentration)
    out["r_f23"] = _rank(out.f23_limit_up_density)
    out["r_f24"] = _rank(out.f24_max_consecutive)
    out["score_old_sector"] = (
        0.30 * out.r_f21
        + 0.20 * out.r_f28
        + 0.15 * (1.0 - out.r_f30)
        + 0.20 * (1.0 - out.r_f23)
        + 0.15 * (1.0 - out.r_f24)
    )
    out["score_old_dragon"] = 0.5556 * out.r_rps + 0.4444 * out.r_boll
    return out


def _take(frame: pd.DataFrame, score: str, n: int, held: list[str], buffer: int | None, sector_cap: int | None) -> list[str]:
    if frame.empty:
        return []
    ranked = frame.sort_values(score, ascending=False)
    rank_of = {code: i + 1 for i, code in enumerate(ranked.code.tolist())}
    sector_of = dict(zip(ranked.code, ranked.sector_code))
    chosen: list[str] = []

    def sector_ok(code: str) -> bool:
        if sector_cap is None:
            return True
        sec = sector_of.get(code)
        return sum(1 for c in chosen if sector_of.get(c) == sec) < sector_cap

    if buffer is not None:
        for code in held:
            if code in rank_of and rank_of[code] <= buffer and sector_ok(code):
                chosen.append(code)
    for code in ranked.code.tolist():
        if len(chosen) >= n:
            break
        if code in chosen:
            continue
        if sector_ok(code):
            chosen.append(code)
    return chosen


def pick(scheme: str, day: pd.DataFrame, held: list[str], rebalance: bool) -> list[str]:
    if day.empty:
        return []
    if scheme == "C0":
        pool = day[day.f41_sector_turnover_crowding.fillna(1) < 0.8]
        if pool.empty:
            return []
        sector_rank = (
            pool.groupby("sector_code", as_index=False)["score_old_sector"].mean()
            .sort_values("score_old_sector", ascending=False)
        )
        top_sectors = set(sector_rank.sector_code.head(4))
        pool = pool[pool.sector_code.isin(top_sectors)]
        pool = pool[pool.fcoop1_main_net_ratio.fillna(-1) >= 0.01]
        if pool.empty:
            return []
        lo = pool.score_old_dragon.quantile(0.20)
        hi = pool.score_old_dragon.quantile(0.90)
        pool = pool[(pool.score_old_dragon >= lo) & (pool.score_old_dragon <= hi)]
        picked = []
        for _, sec in pool.groupby("sector_code"):
            picked.extend(sec.nlargest(2, "score_old_dragon").code.tolist())
        sub = pool[pool.code.isin(picked)].sort_values("score_old_dragon", ascending=False)
        return sub.code.head(8).tolist()
    if scheme == "C1":
        return _take(day, "r_rps", 20, held, None, None)
    if scheme == "C2":
        return _take(day, "score_c2", 20, held, None, None)
    if scheme == "C3":
        pool = day[day.f41_sector_turnover_crowding.fillna(1) < 0.8]
        return _take(pool, "score_c3", 20, held, None, None)
    if scheme in {"C4", "C5", "C6", "C8", "C9"}:
        pool = day[day.f41_sector_turnover_crowding.fillna(1) < 0.8]
        if scheme == "C6":
            pool = pool[pool.fcoop1_main_net_ratio.fillna(-1) >= 0]
        if scheme == "C9":
            pool = pool[
                (pool.f33_consecutive_boards.fillna(0) < 1)
                & (pool.pct_chg.fillna(0) < 9.5)
            ]
        if scheme == "C5" and not rebalance:
            ranked = pool.sort_values("score_c3", ascending=False)
            rank_of = {code: i + 1 for i, code in enumerate(ranked.code.tolist())}
            return [code for code in held if rank_of.get(code, 10**9) <= 40]
        cap = 3 if scheme == "C8" else None
        return _take(pool, "score_c3", 20, held, 40, cap)
    if scheme == "C7":
        pool = day[day.f41_sector_turnover_crowding.fillna(1) < 0.8]
        return _take(pool, "score_c3", 30, held, 60, None)
    raise ValueError(scheme)


def backtest(scheme: str, panel: pd.DataFrame, close: pd.DataFrame, dates: list[pd.Timestamp]) -> pd.DataFrame:
    by_date = {d: prepare_day(frame) for d, frame in panel.groupby("trade_date", sort=False)}
    held: list[str] = []
    prev_w: dict[str, float] = {}
    rows = []
    equity = 1.0
    prev_week = None
    for i, day in enumerate(dates):
        week = (day.isocalendar().year, day.isocalendar().week)
        rebalance = prev_week != week
        prev_week = week
        target = pick(scheme, by_date.get(day, pd.DataFrame()), held, rebalance)
        weight = (1.0 / len(target)) if target else 0.0
        new_w = {code: weight for code in target}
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
        names = set(new_w) | set(prev_w)
        buy = sum(max(0.0, new_w.get(c, 0.0) - prev_w.get(c, 0.0)) for c in names)
        sell = sum(max(0.0, prev_w.get(c, 0.0) - new_w.get(c, 0.0)) for c in names)
        net = day_ret - buy * BUY_COST - sell * SELL_COST
        equity *= 1.0 + net
        rows.append(
            {
                "date": nxt.strftime("%Y-%m-%d"),
                "equity": equity,
                "daily_return": net,
                "n_hold": len(target),
                "turnover": buy + sell,
            }
        )
        held = target
        prev_w = new_w
    return pd.DataFrame(rows)


def summarize(name: str, curve: pd.DataFrame) -> dict:
    r = curve["daily_return"].astype(float)
    nav = (1.0 + r).cumprod()
    ann = float(nav.iloc[-1] ** (252 / len(r)) - 1.0)
    mdd = float((nav / nav.cummax() - 1.0).min())
    sharpe = float(r.mean() / r.std() * np.sqrt(252)) if float(r.std()) > 0 else float("nan")
    years = {}
    tmp = curve.copy()
    tmp["year"] = tmp["date"].str[:4]
    for year, sub in tmp.groupby("year"):
        years[str(year)] = float((1.0 + sub.daily_return).prod() - 1.0)
    return {
        "scheme": name,
        "days": int(len(curve)),
        "cum": float(nav.iloc[-1] - 1.0),
        "ann": ann,
        "mdd": mdd,
        "sharpe": sharpe,
        "avg_hold": float(curve.n_hold.mean()),
        "avg_turnover": float(curve.turnover.mean()),
        "y2024": years.get("2024"),
        "y2025": years.get("2025"),
        "y2026": years.get("2026"),
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading", flush=True)
    panel = load()
    print(f"rows {len(panel)} days {panel.trade_date.nunique()}", flush=True)
    close = panel.pivot_table(index="trade_date", columns="code", values="close", aggfunc="last").sort_index()
    dates = [d for d in close.index if START <= d.strftime("%Y-%m-%d") <= END]
    summaries = []
    for scheme in [f"C{i}" for i in range(0, 10)]:
        print(f"run {scheme}", flush=True)
        curve = backtest(scheme, panel, close, dates)
        curve.to_csv(OUT / f"curve_{scheme}.csv", index=False)
        row = summarize(scheme, curve)
        summaries.append(row)
        print(row, flush=True)
    pd.DataFrame(summaries).to_csv(OUT / "summary.csv", index=False)
    print("done", flush=True)
    close_storage()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
