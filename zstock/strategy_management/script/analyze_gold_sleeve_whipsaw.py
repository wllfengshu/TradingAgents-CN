"""黄金机动仓：双均线 vs 方案 A 价格确认，统计 2025-2026 横跳与持仓天数。

用法:
  python -m zstock.strategy_management.script.analyze_gold_sleeve_whipsaw
  python -m zstock.strategy_management.script.analyze_gold_sleeve_whipsaw --start 2025-01-02 --end 2026-11-13
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zstock.common.book_codes import GOLD
from zstock.common.utils.common_utils import normalize_date
from zstock.factor_management.factors_low import LowFactors


def _replay(closes: list[float], confirm: int, short_n: int = 20, trend_n: int = 60) -> list[bool]:
    flags: list[bool] = []
    for i in range(len(closes)):
        ok = LowFactors.gold_sleeve_ok(
            closes, i, short_n, trend_n, price_confirm_days=confirm
        )
        flags.append(bool(ok) if ok is not None else False)
    return flags


def _stats(flags: list[bool], dates: list[str]) -> dict:
    n = len(flags)
    if n < 2:
        return {}
    in_gold = sum(1 for f in flags if f)
    transitions = 0
    off_to_on = 0
    on_to_off = 0
    seg_lens: list[int] = []
    cur = flags[0]
    seg = 1
    for j in range(1, n):
        if flags[j] != cur:
            transitions += 1
            if flags[j]:
                off_to_on += 1
            else:
                on_to_off += 1
            seg_lens.append(seg)
            cur = flags[j]
            seg = 1
        else:
            seg += 1
    seg_lens.append(seg)
    short_segs = sum(1 for s in seg_lens if s <= 3)
    return {
        "days": n,
        "gold_on_days": in_gold,
        "gold_on_pct": in_gold / n,
        "transitions": transitions,
        "entries": off_to_on,
        "exits": on_to_off,
        "segments": len(seg_lens),
        "seg_len_median": float(pd.Series(seg_lens).median()),
        "seg_len_mean": float(pd.Series(seg_lens).mean()),
        "short_segments_le3": short_segs,
    }


async def _main(start: str, end: str) -> int:
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.data_management.query_service import get_data_query_service

    await init_zstock_database()
    try:
        qs = get_data_query_service()
        lookback = (datetime.strptime(start, "%Y-%m-%d") - timedelta(days=400)).strftime("%Y-%m-%d")
        frames = await qs.get_ohlcv_batch([GOLD], lookback, end, period="daily")
        frame = frames.get(GOLD)
        if frame is None:
            frame = frames.get(str(GOLD))
        if frame is None or getattr(frame, "empty", True):
            print("无黄金 OHLCV")
            return 2
        df = frame.copy()
        df["trade_date"] = df["trade_date"].astype(str).str[:10]
        df = df.sort_values("trade_date")
        df = df[(df["trade_date"] >= start) & (df["trade_date"] <= end)]
        closes = [float(x) for x in df["close"].tolist() if float(x) > 0]
        dates = df["trade_date"].tolist()[: len(closes)]
        if len(closes) < 80:
            print("样本太短", len(closes))
            return 2

        dm_only = []
        for i in range(len(closes)):
            dm = LowFactors.dual_ma_trend(closes, i, 20, 60)
            dm_only.append(dm is True)
        dm_stats = _stats(dm_only, dates)

        rows = []
        for confirm in (0, 1, 2, 3):
            fl = _replay(closes, confirm)
            st = _stats(fl, dates)
            st["confirm_days"] = confirm
            rows.append(st)

        print(f"区间: {start} ~ {end}  交易日 {len(closes)}")
        print(f"标的: {GOLD}  MA20/MA60")
        print()
        print("【仅双均线 MA20>MA60，等价 gold_price_confirm_days=0 的核心】")
        for k, v in dm_stats.items():
            if k == "gold_on_pct":
                print(f"  {k}: {v:.1%}")
            elif isinstance(v, float) and k.endswith("mean") or k.endswith("median"):
                print(f"  {k}: {v:.1f}")
            else:
                print(f"  {k}: {v}")
        print()
        print("【gold_sleeve_ok 全状态机（含金叉内价位确认）】")
        tab = pd.DataFrame(rows).set_index("confirm_days")
        for col in tab.columns:
            if col == "gold_on_pct":
                tab[col] = tab[col].map(lambda x: f"{x:.1%}")
        print(tab.to_string())
        print()
        # 事件列表：confirm=0 vs 2 入场日差异
        f0 = _replay(closes, 0)
        f2 = _replay(closes, 2)
        diffs = []
        for i in range(1, len(closes)):
            if f0[i] != f0[i - 1] or f2[i] != f2[i - 1]:
                if f0[i] != f2[i]:
                    diffs.append((dates[i], f0[i - 1], f0[i], f2[i - 1], f2[i]))
        print(f"confirm=0 与 confirm=2 状态不一致的切换附近: {len(diffs)} 天（展示前 15 条）")
        for row in diffs[:15]:
            d, a0, b0, a2, b2 = row
            print(f"  {d}  c0:{a0}->{b0}  c2:{a2}->{b2}")
        return 0
    finally:
        await close_zstock_database()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--start", default="2025-01-02")
    p.add_argument("--end", default="2026-11-13")
    args = p.parse_args()
    return asyncio.run(_main(normalize_date(args.start), normalize_date(args.end)))


if __name__ == "__main__":
    sys.exit(main())
