"""截面策略单独回测：只有股票，其余是现金。

每年从头算。先按回撤约束缩仓，再比较收益。
排名固定用绿灯那套：前 5 名，缓冲到第 7 名，买入 5 个日历日内不因排名卖，单只上限 20%，单股止损 -8%。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.WARNING)
logging.getLogger("zstock").setLevel(logging.WARNING)

from zstock.common.book_codes import INDEX_CODE
from zstock.common.utils.common_utils import is_limit_down, is_limit_up, normalize_code, normalize_date
from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
from zstock.data_management.query_service import get_data_query_service
from zstock.strategy_management.pipeline import StrategyPipeline
from zstock.strategy_management.strategy_section.rank_hold import rank_stock_weights

OUT = Path(__file__).resolve().parent / "output" / "cross_section_dd"
YEARS = (("2025", "2025-01-02", "2025-12-31"), ("2026", "2026-01-02", "2026-11-13"))
MODES = ("raw", "linear_10_20", "step_10_5", "room_20", "lock8")


async def _trade_dates(start: str, end: str) -> list[str]:
    qs = get_data_query_service()
    start_n, end_n = normalize_date(start), normalize_date(end)
    load_start = (datetime.strptime(start_n, "%Y-%m-%d") - timedelta(days=10)).strftime("%Y-%m-%d")
    batch = await qs.get_ohlcv_batch([INDEX_CODE], load_start, end_n, batch_size=1)
    frame = (batch or {}).get(INDEX_CODE)
    if frame is None or frame.empty:
        raise RuntimeError("没有指数日线")
    days = []
    for raw in frame["trade_date"].tolist():
        day = normalize_date(str(raw))
        if start_n <= day <= end_n:
            days.append(day)
    return sorted(set(days))


async def _load_prices(codes: list[str], start: str, end: str) -> dict[str, dict[str, tuple[float, float, float, float]]]:
    if not codes:
        return {}
    qs = get_data_query_service()
    start_n = normalize_date(start)
    load_start = (datetime.strptime(start_n, "%Y-%m-%d") - timedelta(days=20)).strftime("%Y-%m-%d")
    frames: dict = {}
    for i in range(0, len(codes), 400):
        batch = await qs.get_ohlcv_batch(codes[i : i + 400], load_start, end, batch_size=80)
        for code, df in (batch or {}).items():
            if df is None or df.empty:
                continue
            view = df.copy()
            view["trade_date"] = view["trade_date"].map(lambda x: normalize_date(str(x)))
            frames[normalize_code(str(code))] = view.sort_values("trade_date")
    book: dict[str, dict[str, tuple[float, float, float, float]]] = {}
    for code, view in frames.items():
        days = {}
        prev = float("nan")
        for _, row in view.iterrows():
            day = str(row["trade_date"])
            try:
                open_px = float(row.get("open"))
                low_px = float(row.get("low"))
                close_px = float(row.get("close"))
                pre = float(row.get("pre_close")) if "pre_close" in view.columns else float("nan")
            except (TypeError, ValueError):
                continue
            if not (pre > 0):
                pre = prev
            if close_px > 0:
                days[day] = (open_px, low_px, close_px, pre)
                prev = close_px
        book[code] = days
    return book


async def _signals(pipe, dates: list[str]) -> dict[str, pd.DataFrame]:
    original = pipe.market_sentiment

    async def _green(trade_date: str, **kwargs):
        sentiment = await original(trade_date, **kwargs)
        sentiment = dict(sentiment)
        sentiment["market_risk_level"] = "green"
        sentiment["allow_new_open"] = True
        return sentiment

    pipe.market_sentiment = _green
    out = {}
    for index, day in enumerate(dates, 1):
        if index == 1 or index % 40 == 0:
            print(f"  signal {day} {index}/{len(dates)}", flush=True)
        try:
            frame = await pipe.score_signals(day)
        except ValueError:
            frame = pd.DataFrame(columns=["code", "rank", "sector_code"])
        keep = [c for c in ("code", "rank", "sector_code") if c in getattr(frame, "columns", [])]
        out[day] = frame.loc[:, keep].copy() if keep else pd.DataFrame(columns=["code", "rank"])
    return out


def _scale(mode: str, equity: float, peak: float, state: dict) -> float:
    """现金仓不会自己涨回去，所以清空之后满 10 个交易日把峰值改到当前净值再开仓。"""
    depth = 0.0 if peak <= 0 else max(0.0, 1.0 - equity / peak)
    if state.get("cool", 0) > 0:
        state["cool"] -= 1
        if state["cool"] == 0:
            state["reset_peak"] = True
        return 0.0
    if mode == "raw":
        return 1.0
        if mode == "linear_10_20":
            depth = max(0.0, -(equity / peak - 1.0)) if peak else 0.0
            scale = 1.0 if depth <= 0.10 else (0.0 if depth >= 0.20 else (0.20 - depth) / 0.10)
    elif mode == "step_10_5":
        scale = 0.0 if depth + 1e-12 >= 0.10 else 1.0
    elif mode == "room_20":
        scale = max(0.0, (0.20 - depth) / 0.20)
    elif mode == "lock8":
        scale = 1.0
    else:
        raise KeyError(mode)
    if scale <= 1e-12 and mode != "raw":
        state["cool"] = 10
        return 0.0
    return scale


def _targets(signals: pd.DataFrame, held: pd.DataFrame | None, day: str, scale: float) -> pd.DataFrame:
    held_codes = []
    held_since = {}
    if held is not None and not held.empty and "code" in held.columns:
        for _, row in held.iterrows():
            code = normalize_code(str(row["code"]))
            held_codes.append(code)
            held_since[code] = row.get("entry_date")
    weights = rank_stock_weights(
        signals,
        held_codes,
        n=5,
        buffer=2,
        cap=0.2,
        drop_unranked=True,
        held_since=held_since,
        trade_date=day,
        min_hold_days=5,
    )
    rows = [{"code": code, "weight": weight * scale, "score": 0.0} for code, weight in weights.items() if weight * scale > 1e-8]
    if not rows:
        return pd.DataFrame(columns=["code", "weight", "score"])
    return pd.DataFrame(rows)


def _quote(code: str, day: str, bar: tuple[float, float, float, float] | None, entry: float, filled: bool) -> tuple[float, bool]:
    """返回 (收益, 是否按止损卖出)。买入当天不止损。涨停开盘的新买不成交。"""
    if bar is None:
        return 0.0, False
    open_px, low_px, close_px, pre = bar
    if not filled:
        if not (open_px > 0 and close_px > 0 and pre > 0):
            return float("nan"), False
        if is_limit_up(code, pre, open_px, day):
            return float("nan"), False
        return close_px / open_px - 1.0, False
    if not (close_px > 0 and pre > 0):
        return 0.0, False
    close_ret = close_px / pre - 1.0
    if not (entry > 0 and low_px > 0) or low_px > entry * 0.92 + 1e-12:
        return close_ret, False
    if is_limit_down(code, pre, close_px, day):
        return close_ret, False
    fill = open_px if open_px > 0 and open_px <= entry * 0.92 + 1e-12 else entry * 0.92
    if fill > 0:
        return fill / pre - 1.0, True
    return close_ret, False


def _cost(old: dict[str, float], new: dict[str, float]) -> float:
    buy = sell = 0.0
    for code in set(old) | set(new):
        delta = new.get(code, 0.0) - old.get(code, 0.0)
        if delta > 0:
            buy += delta
        elif delta < 0:
            sell -= delta
    return buy * 0.0015 + sell * 0.002


def _replay(dates: list[str], signals: dict[str, pd.DataFrame], prices: dict, mode: str) -> dict:
    equity = 1.0
    peak = 1.0
    mdd = 0.0
    cost_sum = 0.0
    state = {"cool": 0, "reset_peak": False}
    held: dict[str, dict] = {}
    for day in dates:
        rets: dict[str, float] = {}
        stopped: set[str] = set()
        pnl = 0.0
        for code, pos in held.items():
            ret, sold = _quote(code, day, prices.get(code, {}).get(day), pos["entry"], pos["filled"])
            if ret != ret:
                stopped.add(code)
                continue
            rets[code] = ret
            pnl += pos["weight"] * ret
            if not pos["filled"]:
                bar = prices.get(code, {}).get(day)
                pos["entry"] = bar[0] if bar else float("nan")
                pos["entry_date"] = day
                pos["filled"] = True
            if sold:
                stopped.add(code)
        day_return = pnl
        equity *= 1.0 + day_return
        stop_cost = _cost({code: held[code]["weight"] for code in stopped}, {})
        if stop_cost > 0:
            equity *= 1.0 - stop_cost
            cost_sum += stop_cost
        denom = 1.0 + day_return
        drifted: dict[str, dict] = {}
        if denom > 1e-8:
            for code, pos in held.items():
                if code in stopped or code not in rets:
                    continue
                weight = pos["weight"] * (1.0 + rets[code]) / denom
                if weight > 1e-8:
                    drifted[code] = {"weight": weight, "entry": pos["entry"], "entry_date": pos["entry_date"], "filled": True}
        if mode == "lock8" and day_return <= -0.08 + 1e-12 and state["cool"] <= 0:
            state["cool"] = 10
        peak = max(peak, equity)
        mdd = min(mdd, equity / peak - 1.0)
        scale = _scale(mode, equity, peak, state)
        if state.get("reset_peak"):
            peak = equity
            state["reset_peak"] = False
        held_frame = pd.DataFrame(
            [{"code": code, "weight": pos["weight"], "entry_date": pos["entry_date"]} for code, pos in drifted.items()]
        )
        target = _targets(signals.get(day), held_frame if not held_frame.empty else None, day, scale)
        new_w = {normalize_code(str(row.code)): float(row.weight) for row in target.itertuples()} if not target.empty else {}
        old_w = {code: pos["weight"] for code, pos in drifted.items()}
        reb_cost = _cost(old_w, new_w)
        if reb_cost > 0:
            equity *= 1.0 - reb_cost
            cost_sum += reb_cost
        nxt: dict[str, dict] = {}
        for code, weight in new_w.items():
            prev = drifted.get(code)
            if prev and prev["filled"] and prev["entry"] > 0:
                nxt[code] = dict(prev)
                nxt[code]["weight"] = weight
            else:
                nxt[code] = {
                    "weight": weight,
                    "entry": float("nan"),
                    "entry_date": None,
                    "filled": False,
                }
        held = nxt
    total = equity - 1.0
    n = max(len(dates), 1)
    ann = (equity ** (252.0 / n)) - 1.0 if equity > 0 else float("nan")
    return {
        "mode": mode,
        "total_return": total,
        "annualized_return": ann,
        "max_drawdown": mdd,
        "total_cost": cost_sum,
        "days": n,
        "end_equity": equity,
    }


async def _year(label: str, start: str, end: str) -> list[dict]:
    print(f"YEAR {label}", flush=True)
    dates = await _trade_dates(start, end)
    pipe = StrategyPipeline()
    print(f"  days {len(dates)}", flush=True)
    signals = await _signals(pipe, dates)
    codes = set()
    for frame in signals.values():
        if frame is not None and not frame.empty and "code" in frame.columns:
            codes.update(normalize_code(str(code)) for code in frame["code"].tolist())
    prices = await _load_prices(sorted(codes), start, end)
    print(f"  priced {len(prices)}", flush=True)
    rows = []
    for mode in MODES:
        row = _replay(dates, signals, prices, mode)
        row["year"] = label
        rows.append(row)
        print(
            f"  {label} {mode} ret={row['total_return']:+.2%} ann={row['annualized_return']:+.2%} "
            f"mdd={row['max_drawdown']:.2%} cost={row['total_cost']:.2%}",
            flush=True,
        )
    return rows


async def main() -> None:
    await init_zstock_database()
    try:
        rows = []
        for label, start, end in YEARS:
            rows.extend(await _year(label, start, end))
    finally:
        await close_zstock_database()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "summary.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print("WROTE", OUT / "summary.json", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
