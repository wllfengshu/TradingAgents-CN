"""截面持仓：连续出现在要买的名单里才买。卖掉只看这只股票自己的走势。"""

from __future__ import annotations

from typing import Dict, Iterable, List, Mapping, Optional, Sequence

import pandas as pd

from zstock.common.utils.common_utils import normalize_code, normalize_date


def intended_buys(
    signals: Optional[pd.DataFrame],
    n: int,
    max_per_sector: Optional[int] = None,
) -> List[str]:
    """当天想买的 n 只。同一板块超限就跳过，继续往下补，直到满 n 或名单用完。"""
    count = max(int(n), 0)
    if count <= 0:
        return []
    ranks = _ranks(signals)
    sectors = _sectors(signals, None)
    kept: List[str] = []
    for code, _rank in sorted(ranks.items(), key=lambda item: item[1]):
        if len(kept) >= count:
            break
        if _sector_room(code, kept, sectors, max_per_sector):
            kept.append(code)
    return kept


def rank_stock_weights(
    signals: Optional[pd.DataFrame],
    held: Iterable[str],
    *,
    n: int,
    cap: float,
    exit_codes: Optional[Iterable[str]] = None,
    confirmed: Optional[Iterable[str]] = None,
    max_per_sector: Optional[int] = None,
    remembered_sectors: Optional[Mapping[str, str]] = None,
) -> Dict[str, float]:
    """已经拿着的留下，哪怕不在当天候选里。exit_codes 里的卖掉。

    新买必须在 confirmed 里。confirmed 为 None 时，当天名单里的都可以买。
    名额不满 n 时按名次往下补，同一板块超限就跳过。
    每只权重不超过 cap。凑不满 1 的部分留给后面的行业 ETF。
    """
    count = max(int(n), 0)
    single = float(cap)
    if count <= 0 or single <= 0:
        return {}
    ranks = _ranks(signals)
    sectors = _sectors(signals, remembered_sectors)
    leaving = {normalize_code(str(code)) for code in (exit_codes or []) if normalize_code(str(code))}
    allowed = None if confirmed is None else {
        normalize_code(str(code)) for code in confirmed if normalize_code(str(code))
    }
    kept: List[str] = []

    def _admit(code: str, *, new: bool) -> None:
        if code in kept or code in leaving:
            return
        if new and allowed is not None and code not in allowed:
            return
        if new and not _sector_room(code, kept, sectors, max_per_sector):
            return
        kept.append(code)

    for raw in held:
        code = normalize_code(str(raw))
        if code:
            _admit(code, new=False)
    for code, _rank in sorted(ranks.items(), key=lambda item: item[1]):
        if len(kept) >= count:
            break
        _admit(code, new=True)
    if not kept:
        return {}
    weight = min(single, 1.0 / len(kept))
    return {code: weight for code in kept}


def trail_from_high_broken(
    closes: Sequence[float],
    trail: float = -0.08,
    *,
    entry_price: Optional[float] = None,
    arm_min_profit_pct: float = 0.05,
) -> bool:
    """收盘离买入以来最高收盘达到 trail（负数）就卖。

    只有一根收盘时，最高点就是它自己，不卖。
    涨过之后，卖出价跟着最高收盘上移，可以在仍有盈利时卖出。

    entry_price 给定时：持有期最高收盘须达到「买入价×(1+arm_min_profit_pct)」
    才启用移动止盈（无浮盈不因回撤触发卖出，仍可由硬止损/红灯处理）。
    """
    if trail >= 0:
        return False
    bars = [float(value) for value in closes if value == value and float(value) > 0]
    if len(bars) < 2:
        return False
    peak = max(bars)
    if entry_price is not None:
        try:
            entry = float(entry_price)
        except (TypeError, ValueError):
            entry = 0.0
        if entry <= 0:
            return False
        arm = entry * (1.0 + float(arm_min_profit_pct))
        if peak <= arm + 1e-12:
            return False
    return bars[-1] <= peak * (1.0 + float(trail)) + 1e-12


def _bars_through(
    frame: Optional[pd.DataFrame],
    trade_date: str,
    start: Optional[str] = None,
) -> pd.DataFrame:
    """按日期排序后，留到 trade_date 为止的行情。start 含当天。"""
    if frame is None or getattr(frame, "empty", True):
        return pd.DataFrame()
    if "trade_date" not in frame.columns:
        return frame
    days = frame["trade_date"].map(lambda value: normalize_date(str(value)[:10]))
    end = normalize_date(str(trade_date)[:10])
    mask = days <= end
    if start:
        mask = mask & (days >= normalize_date(str(start)[:10]))
    view = frame.loc[mask].copy()
    if view.empty:
        return view
    view["_asof"] = days.loc[mask].to_numpy()
    return view.sort_values("_asof")


def last_bar_asof(
    frame: Optional[pd.DataFrame],
    trade_date: str,
) -> Optional[pd.Series]:
    """trade_date 当天及之前的最后一根。日期乱序时也不拿未来的 bar。"""
    view = _bars_through(frame, trade_date)
    if view is None or view.empty:
        return None
    return view.iloc[-1]


def closes_asof(
    frame: Optional[pd.DataFrame],
    trade_date: str,
    start: Optional[str] = None,
) -> List[float]:
    """用到当天为止的收盘。给出 start 时从那天起算，不把更早的高点算进移动止盈。"""
    if frame is None or getattr(frame, "empty", True) or "close" not in frame.columns:
        return []
    view = _bars_through(frame, trade_date, start)
    if view is None or view.empty:
        return []
    values = pd.to_numeric(view["close"], errors="coerce").dropna()
    out: List[float] = []
    for value in values.tolist():
        try:
            price = float(value)
        except (TypeError, ValueError):
            continue
        if price > 0:
            out.append(price)
    return out


def amounts_asof(
    frame: Optional[pd.DataFrame],
    trade_date: str,
    start: Optional[str] = None,
) -> List[float]:
    """用到当天为止的成交额（元）。供流动性筛选用——用法和 closes_asof 一致。"""
    if frame is None or getattr(frame, "empty", True) or "amount" not in frame.columns:
        return []
    view = _bars_through(frame, trade_date, start)
    if view is None or view.empty:
        return []
    values = pd.to_numeric(view["amount"], errors="coerce").dropna()
    out: List[float] = []
    for value in values.tolist():
        try:
            amt = float(value)
        except (TypeError, ValueError):
            continue
        if amt > 0:
            out.append(amt)
    return out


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
    used = sum(1 for name in kept if sectors.get(name) == sector)
    return used < int(max_per_sector)


def _sectors(
    signals: Optional[pd.DataFrame],
    remembered: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for code, sector in (remembered or {}).items():
        code_s = normalize_code(str(code))
        sector_s = str(sector or "").strip()
        if code_s and sector_s:
            out[code_s] = sector_s
    if signals is None or getattr(signals, "empty", True):
        return out
    if "code" not in signals.columns or "sector_code" not in signals.columns:
        return out
    for _, row in signals.iterrows():
        code = normalize_code(str(row["code"]))
        sector = str(row.get("sector_code") or "").strip()
        if code and sector:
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
