"""在已重放的买入信号上评估追加实验组。规则见 PLAN_groups.md。"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from zstock.data_management.db.connection import close_storage, fetch_all
from zstock.strategy_management.sparse_signal.run import (
    attach_returns,
    choose_threshold,
    load_prices,
    summarize,
)

OUT = Path(__file__).resolve().parent / "out_2024_2026"
HOLDS = (5, 10, 20, 60)


def with_hold(signals: pd.DataFrame, px: pd.DataFrame, hold: int) -> pd.DataFrame:
    import zstock.strategy_management.sparse_signal.run as run

    old = run.HOLD
    run.HOLD = hold
    try:
        return attach_returns(signals, px)
    finally:
        run.HOLD = old


def persistence(buys: pd.DataFrame, days: list[str]) -> pd.DataFrame:
    by_day = {d: set(g.code) for d, g in buys.groupby("signal_date")}
    keep = []
    for i, day in enumerate(days):
        if i < 4:
            continue
        prev = days[i - 4 : i]
        codes = by_day.get(day, set())
        for code in codes:
            if all(code in by_day.get(p, set()) for p in prev):
                keep.append((day, code))
    if not keep:
        return buys.iloc[0:0].copy()
    key = pd.DataFrame(keep, columns=["signal_date", "code"])
    return buys.merge(key, on=["signal_date", "code"], how="inner")


def rank1(buys: pd.DataFrame) -> pd.DataFrame:
    if buys.empty:
        return buys
    ordered = buys.sort_values(["signal_date", "final_score", "code"], ascending=[True, False, True])
    return ordered.groupby("signal_date", as_index=False).head(1)


def green_turns(buys: pd.DataFrame) -> pd.DataFrame:
    rows = fetch_all(
        """
        select trade_date, trend_gap
        from factor_market
        where trade_date >= %s and trade_date <= %s
        order by trade_date
        """,
        ("2023-12-01", "2026-12-31"),
    )
    m = pd.DataFrame(rows)
    m["trade_date"] = pd.to_datetime(m["trade_date"]).dt.strftime("%Y-%m-%d")
    m["trend_gap"] = pd.to_numeric(m["trend_gap"], errors="coerce")
    grades = []
    for gap in m.trend_gap:
        if pd.isna(gap):
            grades.append("yellow")
        elif gap > 0:
            grades.append("green")
        elif gap <= -0.03:
            grades.append("red")
        else:
            grades.append("yellow")
    m["grade"] = grades
    m["prev"] = m.grade.shift(1)
    turn = set(m.loc[(m.grade == "green") & (m.prev != "green"), "trade_date"])
    return buys[buys.signal_date.isin(turn)].copy()


def main() -> int:
    buys = pd.read_csv(OUT / "buy_signals.csv")
    buys["code"] = buys.code.astype(str).str.zfill(6)
    buys["signal_date"] = buys.signal_date.astype(str).str[:10]
    px = load_prices()
    days = sorted(buys.signal_date.unique())
    # persistence needs the exchange calendar, including days with no buy signal
    cal = sorted(
        pd.to_datetime(px.loc[px.code == "399300", "trade_date"]).dt.strftime("%Y-%m-%d").unique()
    )
    cal = [d for d in cal if "2024-01-02" <= d <= "2026-12-31"]

    threshold = choose_threshold(buys)
    groups = {
        "A_current": buys,
        "C_persist5": persistence(buys, cal),
        "D_rank1": rank1(buys),
        "E_green_turn": green_turns(buys),
    }
    if threshold is not None:
        sparse = buys[buys.final_score >= threshold].copy()
        groups["B_score"] = sparse
        groups["F_score_rank1"] = rank1(sparse)

    rows = []
    for name, frame in groups.items():
        events = with_hold(frame, px, 20) if len(frame) else frame
        if len(events):
            events.to_csv(OUT / f"events_{name}.csv", index=False)
        row = summarize(events, name)
        row["hold"] = 20
        if name.startswith("B") or name.startswith("F"):
            row["threshold"] = threshold
        rows.append(row)
        for hold in HOLDS:
            if hold == 20:
                continue
            alt = with_hold(frame, px, hold) if len(frame) else frame
            alt_row = summarize(alt, name)
            alt_row["hold"] = hold
            rows.append(alt_row)
        print(name, row, flush=True)

    if threshold is None:
        rows.append({"label": "B_score", "hold": 20, "signal_days": 0, "note": "no threshold meets yearly frequency"})
        rows.append({"label": "F_score_rank1", "hold": 20, "signal_days": 0, "note": "skipped because B has no threshold"})

    out = pd.DataFrame(rows)
    out.to_csv(OUT / "groups_summary.csv", index=False)
    print(out.to_string(index=False), flush=True)
    close_storage()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
