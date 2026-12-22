"""One-off: style/light distribution by year on HS300."""
import asyncio
from collections import Counter

import pandas as pd

from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
from zstock.strategy_management.sentiment import detect_style, score_market_from_closes


async def main() -> None:
    await init_zstock_database()
    try:
        from zstock.data_management.market_data import get_index_ohlcv

        df = await get_index_ohlcv("399300", start_date="2019-06-01", end_date="2026-11-13")
    finally:
        await close_zstock_database()
    if df is None or df.empty:
        print("no data")
        return
    df = df.sort_values("trade_date")
    dates = df["trade_date"].astype(str).tolist()
    by_year: dict[int, list[tuple[str, str]]] = {}
    for i in range(120, len(df)):
        sub = df.iloc[: i + 1]
        td = dates[i]
        y = int(td[:4])
        st = str(detect_style(sub, trade_date=td)["regime"])
        closes = [
            float(x)
            for x in pd.to_numeric(sub["close"], errors="coerce")
            if pd.notna(x) and float(x) > 0
        ]
        light = str(score_market_from_closes(closes)["market_risk_level"])
        by_year.setdefault(y, []).append((st, light))
    print("HS300 style/light by year (detect_style replay)\n")
    scales = {"momentum": 1.0, "neutral": 0.5, "reversal": 0.2}
    light_sc = {"green": 1.0, "yellow": 0.5, "red": 0.0}
    for y in sorted(by_year):
        rows = by_year[y]
        n = len(rows)
        c_st = Counter(r[0] for r in rows)
        c_lt = Counter(r[1] for r in rows)
        avg_room = sum(light_sc[r[1]] * scales.get(r[0], 0.5) for r in rows) / n
        print(f"{y} n={n}")
        for k in ["momentum", "neutral", "reversal"]:
            print(f"  style {k}: {c_st[k] / n * 100:5.1f}%")
        for k in ["green", "yellow", "red"]:
            print(f"  light {k}: {c_lt[k] / n * 100:5.1f}%")
        print(f"  avg light x style room: {avg_room:.3f}\n")


if __name__ == "__main__":
    asyncio.run(main())
