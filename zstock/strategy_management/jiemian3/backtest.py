"""多资产 ETF 截面趋势动量回测。规则见 PLAN.md。不改生产配置。"""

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
END = "2026-12-25"
LOAD_START = "2022-01-01"

RISK = (
    "159869",
    "159919",
    "159928",
    "159995",
    "510300",
    "512010",
    "512170",
    "512200",
    "512400",
    "512480",
    "512580",
    "512660",
    "512690",
    "512710",
    "512720",
    "512800",
    "512880",
    "512980",
    "513100",
    "513180",
    "513500",
    "515030",
    "515220",
    "515790",
    "516010",
    "516160",
    "561170",
    "561360",
    "562500",
)
DEFENSIVE = ("511010", "511090", "511260", "511520", "518880")
UNIVERSE = RISK + DEFENSIVE
LOW_VOL = frozenset({"511010", "511090", "511260", "511520", "518880"})
INDEX = "399300"

LOOKBACKS = (21, 63, 126, 252)
WEIGHTS = (0.15, 0.35, 0.30, 0.20)
SKIP = 5
TREND = 200
TOP_N = 8
MAX_WEIGHT = 0.35
CAP_ON = 0.75
CAP_OFF = 0.35


def _frame(sql: str, params: tuple) -> pd.DataFrame:
    return pd.DataFrame(fetch_all(sql, params))


def load_bars(codes: tuple[str, ...], start: str, end: str) -> pd.DataFrame:
    df = _frame(
        """
        select code, trade_date::date as trade_date,
               open, close, suspend_flag
        from ohlcv
        where period = 'D'
          and code = any(%s)
          and trade_date >= %s and trade_date <= %s
        """,
        (list(codes), start, end),
    )
    df["code"] = df["code"].astype(str)
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    for col in ("open", "close"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df["suspend_flag"] = pd.to_numeric(df["suspend_flag"], errors="coerce").fillna(0)
    return df.sort_values(["code", "trade_date"]).drop_duplicates(["code", "trade_date"])


def wide(df: pd.DataFrame, col: str) -> pd.DataFrame:
    return df.pivot(index="trade_date", columns="code", values=col).sort_index()


def momentum(close: pd.DataFrame, lookback: int) -> pd.DataFrame:
    return close.shift(SKIP) / close.shift(SKIP + lookback) - 1.0


def build_signal(close: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.Series]:
    ranks = []
    moms = []
    for lookback in LOOKBACKS:
        mom = momentum(close, lookback)
        moms.append(mom)
        ranks.append(mom.rank(axis=1, pct=True, method="average"))
    score = sum(weight * rank for weight, rank in zip(WEIGHTS, ranks))
    # 四个窗口必须都有值，缺一个就不进当日截面。
    ready = moms[0].notna()
    for mom in moms[1:]:
        ready &= mom.notna()
    score = score.where(ready)
    trend = close / close.rolling(TREND, min_periods=TREND).mean() - 1.0
    medium = momentum(close, 63)
    return score, trend, medium, ready


def risk_on_series(index_close: pd.Series) -> pd.Series:
    trend = index_close / index_close.rolling(TREND, min_periods=TREND).mean() - 1.0
    medium = index_close.shift(SKIP) / index_close.shift(SKIP + 63) - 1.0
    return (trend > 0) & (medium > 0)


def _cap_and_fill(selected: list[str], score: pd.Series, equity_cap: float) -> dict[str, float]:
    if not selected:
        return {}
    weights = {code: 1.0 / len(selected) for code in selected}
    equity = [code for code in selected if code not in LOW_VOL]
    equity_weight = sum(weights[code] for code in equity)
    if equity_weight > equity_cap + 1e-12 and equity_weight > 0:
        scale = equity_cap / equity_weight
        for code in equity:
            weights[code] *= scale
    budget = 1.0 - sum(weights.values())
    if budget > 1e-12:
        held_def = [code for code in weights if code in LOW_VOL]
        ranked_def = [
            code
            for code in score.dropna().sort_values(ascending=False).index
            if code in LOW_VOL and code not in weights
        ]
        for code in held_def + ranked_def:
            if budget <= 1e-12:
                break
            room = MAX_WEIGHT - weights.get(code, 0.0)
            if room <= 1e-12:
                continue
            add = min(room, budget)
            weights[code] = weights.get(code, 0.0) + add
            budget -= add
    # 单只上限。超出的部分先分给还有空间的已选代码，再分给防守代码。
    overflow = 0.0
    for code, weight in list(weights.items()):
        if weight > MAX_WEIGHT:
            overflow += weight - MAX_WEIGHT
            weights[code] = MAX_WEIGHT
    if overflow > 1e-12:
        receivers = [code for code, weight in weights.items() if weight < MAX_WEIGHT - 1e-12]
        receivers += [
            code
            for code in score.dropna().sort_values(ascending=False).index
            if code in LOW_VOL and code not in weights
        ]
        for code in receivers:
            if overflow <= 1e-12:
                break
            room = MAX_WEIGHT - weights.get(code, 0.0)
            if room <= 1e-12:
                continue
            add = min(room, overflow)
            weights[code] = weights.get(code, 0.0) + add
            overflow -= add
    return {code: weight for code, weight in weights.items() if weight > 1e-12}


def target_weights(
    signal_day: pd.Timestamp,
    score: pd.DataFrame,
    trend: pd.DataFrame,
    medium: pd.DataFrame,
    risk_on: pd.Series,
) -> tuple[dict[str, float], bool]:
    row = score.loc[signal_day].dropna().sort_values(ascending=False)
    if row.empty:
        return {}, bool(risk_on.get(signal_day, False))
    eligible = []
    for code in row.index:
        tr = trend.at[signal_day, code] if code in trend.columns else np.nan
        md = medium.at[signal_day, code] if code in medium.columns else np.nan
        if pd.notna(tr) and tr > 0 and pd.notna(md) and md > 0:
            eligible.append(code)
    selected = eligible[:TOP_N]
    if not selected:
        selected = list(row.index[:TOP_N])
    on = bool(risk_on.get(signal_day, False))
    cap = CAP_ON if on else CAP_OFF
    return _cap_and_fill(selected, row, cap), on


def equal_weights(signal_day: pd.Timestamp, close: pd.DataFrame) -> dict[str, float]:
    row = close.loc[signal_day].dropna()
    row = row[row > 0]
    if row.empty:
        return {}
    weight = 1.0 / len(row)
    return {code: weight for code in row.index}


def _cost(code: str, delta: float) -> float:
    traded = abs(delta)
    if code in LOW_VOL:
        return traded * 0.0002
    if delta > 0:
        return traded * (0.0010 + 0.00005)
    return traded * 0.00005


def _month_ends(dates: list[pd.Timestamp]) -> set[pd.Timestamp]:
    ends = set()
    for i, day in enumerate(dates):
        if i + 1 == len(dates) or dates[i + 1].month != day.month or dates[i + 1].year != day.year:
            ends.add(day)
    return ends


def backtest(
    scheme: str,
    dates: list[pd.Timestamp],
    opens: pd.DataFrame,
    closes: pd.DataFrame,
    suspended: pd.DataFrame,
    score: pd.DataFrame,
    trend: pd.DataFrame,
    medium: pd.DataFrame,
    risk_on: pd.Series,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    month_ends = _month_ends(dates)
    weights: dict[str, float] = {}
    cash = 1.0
    equity = 1.0
    pending: dict[str, float] | None = None
    rows = []
    holds = []

    def price(table: pd.DataFrame, day: pd.Timestamp, code: str) -> float:
        if code not in table.columns or day not in table.index:
            return np.nan
        value = table.at[day, code]
        return float(value) if pd.notna(value) else np.nan

    for i, day in enumerate(dates):
        turnover = 0.0
        if weights and i > 0:
            prev = dates[i - 1]
            grown = {}
            port = cash
            for code, weight in weights.items():
                c0 = price(closes, prev, code)
                o1 = price(opens, day, code)
                if c0 > 0 and o1 > 0:
                    grown[code] = weight * o1 / c0
                else:
                    grown[code] = weight
                port += grown[code]
            if port > 0:
                weights = {code: value / port for code, value in grown.items()}
                cash = cash / port
                equity *= port

        if pending is not None:
            target = dict(pending)
            pending = None
            # 卖不掉的留着；买不到的名额留现金。
            locked = {}
            for code, weight in weights.items():
                o1 = price(opens, day, code)
                halt = price(suspended, day, code)
                can_trade = o1 > 0 and not (pd.notna(halt) and halt == 1)
                if code in target and can_trade:
                    continue
                if code not in target and can_trade:
                    cash += weight
                    continue
                locked[code] = weight
            locked_weight = sum(locked.values())
            free = max(0.0, 1.0 - locked_weight)
            desired = {code: weight for code, weight in target.items() if code not in locked}
            desired_sum = sum(desired.values())
            new_weights = dict(locked)
            if desired_sum > 0 and free > 0:
                scale = free / desired_sum if desired_sum > free else 1.0
                # 目标权重按原比例落在可用仓位里；买不到的不再分给别人。
                for code, weight in desired.items():
                    o1 = price(opens, day, code)
                    halt = price(suspended, day, code)
                    can_buy = o1 > 0 and not (pd.notna(halt) and halt == 1)
                    if can_buy:
                        new_weights[code] = weight * scale
            cost = 0.0
            for code in set(weights) | set(new_weights):
                delta = new_weights.get(code, 0.0) - weights.get(code, 0.0)
                if abs(delta) > 1e-12:
                    cost += _cost(code, delta)
                    turnover += abs(delta)
            weights = {code: weight for code, weight in new_weights.items() if weight > 1e-12}
            cash = max(0.0, 1.0 - sum(weights.values()))
            equity *= 1.0 - cost

        if weights:
            grown = {}
            port = cash
            for code, weight in weights.items():
                o1 = price(opens, day, code)
                c1 = price(closes, day, code)
                if o1 > 0 and c1 > 0:
                    grown[code] = weight * c1 / o1
                else:
                    grown[code] = weight
                port += grown[code]
            if port > 0:
                weights = {code: value / port for code, value in grown.items()}
                cash = cash / port
                equity *= port

        if day in month_ends and i + 1 < len(dates):
            if scheme == "EW":
                pending = equal_weights(day, closes)
                on = False
            else:
                pending, on = target_weights(day, score, trend, medium, risk_on)
            for code, weight in sorted(pending.items()):
                holds.append(
                    {
                        "signal_date": day.strftime("%Y-%m-%d"),
                        "trade_date": dates[i + 1].strftime("%Y-%m-%d"),
                        "code": code,
                        "weight": weight,
                        "risk_on": on,
                        "score": float(score.at[day, code]) if code in score.columns and pd.notna(score.at[day, code]) else np.nan,
                    }
                )

        rows.append(
            {
                "date": day.strftime("%Y-%m-%d"),
                "equity": equity,
                "n_hold": len(weights),
                "cash": cash,
                "turnover": turnover,
            }
        )

    curve = pd.DataFrame(rows)
    curve["daily_return"] = curve["equity"].pct_change().fillna(curve["equity"] - 1.0)
    return curve, pd.DataFrame(holds)


def summarize(name: str, curve: pd.DataFrame) -> dict:
    returns = curve["daily_return"].astype(float)
    nav = curve["equity"].astype(float)
    ann = float(nav.iloc[-1] ** (252 / max(len(returns), 1)) - 1.0)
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


def hs300_curve(index_close: pd.Series, dates: list[pd.Timestamp]) -> pd.DataFrame:
    px = index_close.reindex(dates).ffill()
    nav = px / float(px.iloc[0])
    curve = pd.DataFrame(
        {
            "date": [day.strftime("%Y-%m-%d") for day in dates],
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
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    bars = load_bars(UNIVERSE, args.load_start, args.end)
    index_bars = load_bars((INDEX,), args.load_start, args.end)
    print(f"bars {len(bars)} index {len(index_bars)}", flush=True)
    opens = wide(bars, "open")
    closes = wide(bars, "close")
    suspended = wide(bars, "suspend_flag")
    index_close = index_bars.set_index("trade_date")["close"].sort_index()

    score, trend, medium, _ready = build_signal(closes)
    risk_on = risk_on_series(index_close)
    all_dates = [pd.Timestamp(day) for day in closes.index]
    dates = [day for day in all_dates if args.start <= day.strftime("%Y-%m-%d") <= args.end]
    # 回测从区间前一个交易日开始，让第一天能按上月末信号成交。
    lead = [day for day in all_dates if day < dates[0]]
    run_dates = ([lead[-1]] if lead else []) + dates
    print(f"days {len(dates)} lead {run_dates[0].date()}", flush=True)

    summaries = []
    hs = hs300_curve(index_close, dates)
    hs.to_csv(out / "curve_HS300.csv", index=False)
    row = summarize("HS300", hs)
    summaries.append(row)
    print(row, flush=True)

    for scheme in ("EW", "TM"):
        print(f"run {scheme}", flush=True)
        curve, holds = backtest(
            scheme, run_dates, opens, closes, suspended, score, trend, medium, risk_on
        )
        lead_equity = float(curve.loc[curve.date < args.start, "equity"].iloc[-1]) if (curve.date < args.start).any() else 1.0
        curve = curve[curve.date >= args.start].reset_index(drop=True)
        curve["daily_return"] = curve["equity"].pct_change()
        curve.loc[0, "daily_return"] = float(curve.loc[0, "equity"]) / lead_equity - 1.0
        curve.to_csv(out / f"curve_{scheme}.csv", index=False)
        if not holds.empty:
            holds = holds[holds.trade_date >= args.start]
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
