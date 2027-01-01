"""Overnight cross-section checks. Production config is not modified.

Order:
1. Diagnose whether C6 buys names that were already limit-up.
2. Re-test C6 with a no-chase filter, next-open execution, lower turnover,
   a flow threshold of 1%, and a fair weekly rebalance.
3. Only schemes that clear the pre-set 2024-2026 gate are run once on 2020-2023.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))

from zstock.data_management.db.connection import close_storage, fetch_all
from zstock.strategy_management.script.research_stock_core.run_cross_section import (
    BUY_COST,
    SELL_COST,
    prepare_day,
)

OUT = Path(__file__).resolve().parent / "out_night"


def _frame(sql: str, params: tuple) -> pd.DataFrame:
    df = pd.DataFrame(fetch_all(sql, params))
    if df.empty:
        return df
    if "trade_date" in df.columns:
        df["trade_date"] = pd.to_datetime(df["trade_date"])
    if "code" in df.columns:
        df["code"] = df["code"].astype(str).str.zfill(6)
    return df


def load(start: str, end: str, load_start: str) -> pd.DataFrame:
    px = _frame(
        """
        select o.code, o.trade_date, o.open, o.close, o.pre_close, o.amount, o.pct_chg
        from ohlcv o
        join stock_info s on s.code = o.code
        where o.period = 'D'
          and o.trade_date >= %s and o.trade_date <= %s
          and s.is_mainboard = true
          and coalesce(s.is_st, false) = false
        """,
        (load_start, end),
    )
    for col in ("open", "close", "pre_close", "amount", "pct_chg"):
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
        (start, end),
    )
    sector = _frame(
        """
        select trade_date, sector_code, f21_rps_20d, f28_consistency,
               f29_sector_breadth, f41_sector_turnover_crowding,
               f30_sector_concentration, f23_limit_up_density, f24_max_consecutive
        from factor_sector
        where trade_date >= %s and trade_date <= %s
        """,
        (start, end),
    )
    force = _frame(
        """
        select trade_date, code, fcoop1_main_net_ratio
        from factor_force
        where trade_date >= %s and trade_date <= %s
        """,
        (start, end),
    )
    df = dragon.merge(px, on=["trade_date", "code"], how="inner")
    df = df.merge(sector, on=["trade_date", "sector_code"], how="left")
    df = df.merge(force, on=["trade_date", "code"], how="left")
    return df


def eligible(day: pd.DataFrame, flow_min: float, no_chase: bool) -> pd.DataFrame:
    pool = day[day.f41_sector_turnover_crowding.fillna(1) < 0.8]
    pool = pool[pool.fcoop1_main_net_ratio.fillna(-1) >= flow_min]
    if no_chase:
        pool = pool[pool.pct_chg.fillna(0) < 9.5]
    return pool


def take(pool: pd.DataFrame, score: str, n: int, held: list[str], buffer: int) -> list[str]:
    if pool.empty:
        return []
    ranked = pool.sort_values(score, ascending=False)
    rank_of = {code: i + 1 for i, code in enumerate(ranked.code.tolist())}
    chosen = [code for code in held if rank_of.get(code, 10**9) <= buffer]
    for code in ranked.code.tolist():
        if len(chosen) >= n:
            break
        if code not in chosen:
            chosen.append(code)
    return chosen[:n]


def pick(rule: str, day: pd.DataFrame, held: list[str], rebalance: bool) -> list[str]:
    if day.empty:
        return []
    if rule == "C6":
        pool = eligible(day, 0.0, False)
        return take(pool, "score_c3", 20, held, 40)
    if rule == "C6_nochase":
        pool = eligible(day, 0.0, True)
        return take(pool, "score_c3", 20, held, 40)
    if rule == "C6_flow1":
        pool = eligible(day, 0.01, True)
        return take(pool, "score_c3", 20, held, 40)
    if rule == "C6_rps":
        pool = eligible(day, 0.0, True)
        return take(pool, "r_rps", 20, held, 40)
    if rule == "C6_week":
        pool = eligible(day, 0.0, True)
        if rebalance:
            return take(pool, "score_c3", 20, held, 40)
        alive = set(pool.code)
        return [code for code in held if code in alive]
    raise ValueError(rule)


def _limit_up_open(row_open, row_pre) -> bool:
    if pd.isna(row_open) or pd.isna(row_pre) or row_pre <= 0:
        return True
    return float(row_open) / float(row_pre) - 1.0 >= 0.095


def backtest(rule: str, panel: pd.DataFrame, dates: list[pd.Timestamp], next_open: bool) -> pd.DataFrame:
    by_date = {d: prepare_day(frame) for d, frame in panel.groupby("trade_date", sort=False)}
    close = panel.pivot_table(index="trade_date", columns="code", values="close", aggfunc="last")
    opn = panel.pivot_table(index="trade_date", columns="code", values="open", aggfunc="last")
    pre = panel.pivot_table(index="trade_date", columns="code", values="pre_close", aggfunc="last")
    held: list[str] = []
    prev_w: dict[str, float] = {}
    rows = []
    equity = 1.0
    prev_week = None
    for i, day in enumerate(dates):
        week = (int(day.isocalendar().year), int(day.isocalendar().week))
        rebalance = prev_week != week
        prev_week = week
        target = pick(rule, by_date.get(day, pd.DataFrame()), held, rebalance)
        if i + 1 >= len(dates):
            break
        nxt = dates[i + 1]
        tradable = []
        for code in target:
            if next_open and nxt in opn.index and nxt in pre.index:
                if _limit_up_open(opn.at[nxt, code] if code in opn.columns else np.nan,
                                  pre.at[nxt, code] if code in pre.columns else np.nan):
                    continue
            tradable.append(code)
        weight = (1.0 / len(tradable)) if tradable else 0.0
        # Unfilled slots stay in cash: weight uses filled names only, exposure falls.
        new_w = {code: weight for code in tradable}
        day_ret = 0.0
        if new_w:
            if next_open:
                if nxt in opn.index and i + 2 < len(dates):
                    nxt2 = dates[i + 2]
                    if nxt2 in opn.index:
                        for code, w in new_w.items():
                            p0 = opn.at[nxt, code] if code in opn.columns else np.nan
                            p1 = opn.at[nxt2, code] if code in opn.columns else np.nan
                            if pd.notna(p0) and pd.notna(p1) and p0 > 0:
                                day_ret += w * (float(p1) / float(p0) - 1.0)
                mark = dates[i + 2].strftime("%Y-%m-%d") if i + 2 < len(dates) else nxt.strftime("%Y-%m-%d")
            else:
                if day in close.index and nxt in close.index:
                    for code, w in new_w.items():
                        p0 = close.at[day, code] if code in close.columns else np.nan
                        p1 = close.at[nxt, code] if code in close.columns else np.nan
                        if pd.notna(p0) and pd.notna(p1) and p0 > 0:
                            day_ret += w * (float(p1) / float(p0) - 1.0)
                mark = nxt.strftime("%Y-%m-%d")
        else:
            mark = nxt.strftime("%Y-%m-%d")
        names = set(new_w) | set(prev_w)
        buy = sum(max(0.0, new_w.get(c, 0.0) - prev_w.get(c, 0.0)) for c in names)
        sell = sum(max(0.0, prev_w.get(c, 0.0) - new_w.get(c, 0.0)) for c in names)
        net = day_ret - buy * BUY_COST - sell * SELL_COST
        equity *= 1.0 + net
        rows.append(
            {
                "date": mark,
                "equity": equity,
                "daily_return": net,
                "n_hold": len(tradable),
                "n_signal": len(target),
                "turnover": buy + sell,
            }
        )
        held = target
        prev_w = new_w
        if next_open and i + 2 >= len(dates):
            break
    return pd.DataFrame(rows)


def summarize(name: str, curve: pd.DataFrame) -> dict:
    r = curve["daily_return"].astype(float)
    nav = (1.0 + r).cumprod()
    ann = float(nav.iloc[-1] ** (252 / max(len(r), 1)) - 1.0)
    mdd = float((nav / nav.cummax() - 1.0).min())
    tmp = curve.copy()
    tmp["year"] = tmp["date"].str[:4]
    years = {str(y): float((1.0 + sub.daily_return).prod() - 1.0) for y, sub in tmp.groupby("year")}
    return {
        "scheme": name,
        "days": int(len(curve)),
        "cum": float(nav.iloc[-1] - 1.0),
        "ann": ann,
        "mdd": mdd,
        "avg_hold": float(curve.n_hold.mean()),
        "avg_turnover": float(curve.turnover.mean()),
        "y2024": years.get("2024"),
        "y2025": years.get("2025"),
        "y2026": years.get("2026"),
        "y2020": years.get("2020"),
        "y2021": years.get("2021"),
        "y2022": years.get("2022"),
        "y2023": years.get("2023"),
        "pass_gate": bool(ann >= 0.10 and mdd >= -0.20),
    }


def diagnose(panel: pd.DataFrame, dates: list[pd.Timestamp]) -> dict:
    by_date = {d: prepare_day(frame) for d, frame in panel.groupby("trade_date", sort=False)}
    held: list[str] = []
    picked = 0
    limit_up = 0
    for day in dates:
        dayf = by_date.get(day, pd.DataFrame())
        target = pick("C6", dayf, held, True)
        if target and not dayf.empty:
            sub = dayf[dayf.code.isin(target)]
            picked += len(sub)
            limit_up += int((sub.pct_chg.fillna(0) >= 9.5).sum())
        held = target
    return {
        "picked": picked,
        "limit_up": limit_up,
        "limit_up_share": (limit_up / picked) if picked else None,
    }


def run_window(tag: str, start: str, end: str, load_start: str, rules: list[tuple[str, bool]]) -> pd.DataFrame:
    print(f"load {tag}", flush=True)
    panel = load(start, end, load_start)
    dates = sorted(d for d in panel.trade_date.unique() if start <= pd.Timestamp(d).strftime("%Y-%m-%d") <= end)
    print(f"{tag} rows {len(panel)} days {len(dates)}", flush=True)
    if tag == "2024_2026":
        diag = diagnose(panel, dates)
        print("diagnose", diag, flush=True)
        (OUT / "diagnose.txt").write_text(str(diag), encoding="utf-8")
    rows = []
    for rule, next_open in rules:
        name = f"{rule}_{'open' if next_open else 'close'}"
        print(f"run {tag} {name}", flush=True)
        curve = backtest(rule, panel, dates, next_open)
        curve.to_csv(OUT / f"curve_{tag}_{name}.csv", index=False)
        row = summarize(name, curve)
        row["window"] = tag
        rows.append(row)
        print(row, flush=True)
    return pd.DataFrame(rows)


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    rules = [
        ("C6", False),
        ("C6_nochase", False),
        ("C6_nochase", True),
        ("C6_flow1", True),
        ("C6_rps", True),
        ("C6_week", True),
    ]
    first = run_window("2024_2026", "2024-01-02", "2026-12-30", "2023-11-01", rules)
    first.to_csv(OUT / "summary_2024_2026.csv", index=False)
    passed = first.loc[first.pass_gate, "scheme"].tolist()
    print("passed", passed, flush=True)
    if passed:
        rule_map = {
            "C6_close": ("C6", False),
            "C6_nochase_close": ("C6_nochase", False),
            "C6_nochase_open": ("C6_nochase", True),
            "C6_flow1_open": ("C6_flow1", True),
            "C6_rps_open": ("C6_rps", True),
            "C6_week_open": ("C6_week", True),
        }
        oos_rules = [rule_map[name] for name in passed if name in rule_map]
        second = run_window("2020_2023", "2020-01-02", "2023-12-29", "2019-11-01", oos_rules)
        second.to_csv(OUT / "summary_2020_2023.csv", index=False)
    else:
        print("no scheme passed the 2024-2026 gate; skip 2020-2023", flush=True)
    print("done", flush=True)
    close_storage()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
