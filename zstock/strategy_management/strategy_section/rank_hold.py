"""截面持仓：每天按排名买前 n 只，掉出缓冲带才卖。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, Iterable, Mapping, Optional

import pandas as pd

from zstock.common.utils.common_utils import normalize_code


def rank_stock_weights(
    signals: Optional[pd.DataFrame],
    held: Iterable[str],
    *,
    n: int,
    buffer: int,
    cap: float,
    drop_unranked: bool = False,
    held_since: Optional[Mapping[str, object]] = None,
    trade_date: Optional[str] = None,
    min_hold_days: int = 0,
    max_per_sector: Optional[int] = None,
    hold_respects_cap: bool = False,
) -> Dict[str, float]:
    """买排名 1..n 的股票。已持有且排名仍在 n+buffer 内的继续留着。

    名额满了不再换入。排名已经差于 n+buffer 的卖掉。
    排名差于 n+buffer 的卖掉。drop_unranked 为假时，不在当日短名单里的先留着。
    买入不满 min_hold_days 个交易日（按周一到周五计）的，不因排名差于 n+buffer 被卖，
    当天排在前 n 里的也先留着。
    每只权重不超过 cap。凑不满 1 的部分留给后面的行业 ETF。
    max_per_sector 限制同一板块的只数。hold_respects_cap 为真时，
    因最短持有而留下的股票也受这个只数限制。
    """
    count = max(int(n), 0)
    hold_limit = count + max(int(buffer), 0)
    single = float(cap)
    if count <= 0 or single <= 0:
        return {}
    ranks = _ranks(signals)
    sectors = _sectors(signals)
    since = held_since or {}
    kept: list[str] = []

    def _admit(code: str, *, force: bool) -> None:
        if code in kept:
            return
        if (hold_respects_cap or not force) and not _sector_room(
            code, kept, sectors, max_per_sector
        ):
            return
        kept.append(code)

    for raw in held:
        code = normalize_code(str(raw))
        if not code or code in kept:
            continue
        rank = ranks.get(code)
        young = _within_min_hold(since.get(code), trade_date, min_hold_days)
        if rank is None:
            if drop_unranked:
                if young:
                    _admit(code, force=True)
            else:
                _admit(code, force=False)
            continue
        if rank <= hold_limit:
            _admit(code, force=False)
        elif young:
            _admit(code, force=True)
    for code, rank in sorted(ranks.items(), key=lambda item: item[1]):
        if len(kept) >= count:
            break
        if max_per_sector and rank > count and code not in kept:
            if not _sector_room(code, kept, sectors, max_per_sector):
                continue
            _admit(code, force=False)
            continue
        if rank > count:
            break
        if code not in kept:
            _admit(code, force=False)
    if not kept:
        return {}
    weight = min(single, 1.0 / len(kept))
    return {code: weight for code in kept}


def _within_min_hold(entry, trade_date: Optional[str], min_hold_days: int) -> bool:
    if int(min_hold_days) <= 0 or entry is None or not trade_date:
        return False
    try:
        start = datetime.strptime(str(entry)[:10], "%Y-%m-%d")
        today = datetime.strptime(str(trade_date)[:10], "%Y-%m-%d")
    except ValueError:
        return False
    held = 0
    day = start
    while day < today:
        if day.weekday() < 5:
            held += 1
        day += timedelta(days=1)
    return held < int(min_hold_days)


def _sector_room(
    code: str,
    kept: list[str],
    sectors: Dict[str, str],
    max_per_sector: Optional[int],
) -> bool:
    if not max_per_sector or int(max_per_sector) <= 0:
        return True
    sector = sectors.get(code) or ""
    if not sector:
        return True
    used = sum(1 for held in kept if sectors.get(held) == sector)
    return used < int(max_per_sector)


def _sectors(signals: Optional[pd.DataFrame]) -> Dict[str, str]:
    if signals is None or getattr(signals, "empty", True):
        return {}
    if "code" not in signals.columns or "sector_code" not in signals.columns:
        return {}
    out: Dict[str, str] = {}
    for _, row in signals.iterrows():
        code = normalize_code(str(row["code"]))
        sector = str(row.get("sector_code") or "").strip()
        if code and sector and code not in out:
            out[code] = sector
    return out


def _ranks(signals: Optional[pd.DataFrame]) -> Dict[str, int]:
    if signals is None or getattr(signals, "empty", True):
        return {}
    if "code" not in signals.columns or "rank" not in signals.columns:
        return {}
    out: Dict[str, int] = {}
    frame = signals.sort_values("rank")
    for _, row in frame.iterrows():
        code = normalize_code(str(row["code"]))
        if not code or code in out:
            continue
        try:
            rank = int(row["rank"])
        except (TypeError, ValueError):
            continue
        if rank > 0:
            out[code] = rank
    return out
