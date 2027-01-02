"""jiemian2 冻结排名，按月供给现有三腿账本。规则见 PLAN.md。"""

from __future__ import annotations

from datetime import datetime
from typing import Dict, List

import pandas as pd

from zstock.strategy_management.jiemian2.backtest import (
    add_features,
    asof_fundamentals,
    load_flow,
    load_fundamentals,
    load_prices,
    score_pool,
)
from zstock.strategy_management.strategy_section.schema import ranked_to_signals_df

RANK_N = 30


def month_end_dates(dates: List[pd.Timestamp]) -> List[pd.Timestamp]:
    ends = []
    for i, day in enumerate(dates):
        if i + 1 == len(dates) or (dates[i + 1].year, dates[i + 1].month) != (day.year, day.month):
            ends.append(day)
    return ends


def build_month_ranks(load_start: str, end: str) -> Dict[str, pd.DataFrame]:
    px = add_features(load_prices(load_start, end))
    flow = load_flow(load_start, end)
    px = px.merge(flow, on=["code", "trade_date"], how="left")
    fund = load_fundamentals(end)
    dates = sorted(pd.Timestamp(d) for d in px.trade_date.unique())
    by_date = {d: f for d, f in px.groupby("trade_date", sort=False)}
    ranks: Dict[str, pd.DataFrame] = {}
    ends = month_end_dates(dates)
    for i, signal_day in enumerate(ends):
        later = [d for d in dates if d > signal_day]
        asof = later[0] if later else signal_day + pd.Timedelta(days=1)
        snap = by_date.get(signal_day, pd.DataFrame()).copy()
        if snap.empty:
            ranks[signal_day.strftime("%Y-%m-%d")] = pd.DataFrame()
            continue
        fund_asof = asof_fundamentals(fund, snap.code, asof)
        snap = snap.merge(fund_asof, on="code", how="left")
        ranked = score_pool(snap, signal_day).head(RANK_N)
        ranks[signal_day.strftime("%Y-%m-%d")] = ranked
        print(f"rank {signal_day.date()} n={len(ranked)} ({i + 1}/{len(ends)})", flush=True)
    return ranks


class MonthRankSignals:
    """每个交易日返回最近一个已完成月末的冻结排名。"""

    def __init__(self, ranks: Dict[str, pd.DataFrame]):
        self.ranks = ranks
        self.ends = sorted(ranks)

    def target_codes(self, trade_date: str, n: int = 8) -> set[str]:
        rank_day = self._rank_day(trade_date)
        ranked = self.ranks.get(rank_day) if rank_day else None
        if ranked is None or ranked.empty:
            return set()
        return {str(code) for code in ranked.code.head(n).tolist()}

    def _rank_day(self, trade_date: str) -> str | None:
        td = trade_date[:10]
        chosen = None
        for day in self.ends:
            if day <= td:
                chosen = day
            else:
                break
        return chosen

    async def score_signals(self, trade_date: str) -> pd.DataFrame:
        td = str(trade_date)[:10]
        rank_day = self._rank_day(td)
        ranked = self.ranks.get(rank_day) if rank_day else None
        if ranked is None or ranked.empty:
            return ranked_to_signals_df([], td, "unknown", 1.0, top_k=8)
        rows = []
        for rec in ranked.itertuples(index=False):
            rows.append(
                {
                    "code": str(rec.code),
                    "sector_code": "",
                    "final_score": float(rec.score),
                    "dragon_score": float(rec.score),
                    "force_composite_score": 0.0,
                }
            )
        df = ranked_to_signals_df(rows, td, "unknown", 1.0, top_k=8)
        df.attrs["rank_day"] = rank_day
        df.attrs["built_at"] = datetime.now().isoformat(timespec="seconds")
        return df
