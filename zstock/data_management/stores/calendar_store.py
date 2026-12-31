"""A 股交易日历仓储。

trade_calendar 只保存开市日。某年是否可用于判断休市，以 trade_calendar_years
是否有该年记录为准：年份没同步时返回 None，不能把缺行当成休市。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Iterable, List, Optional, Sequence

from zstock.data_management.db.connection import connection, fetch_all, fetch_one


def _as_day(value: str) -> Optional[date]:
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def year_synced(year: int) -> bool:
    row = fetch_one(
        "SELECT year FROM trade_calendar_years WHERE year = %s",
        (int(year),),
    )
    return row is not None


def replace_year(year: int, days: Sequence[str], *, source: str = "stockdb") -> int:
    """用一份完整年度交易日覆盖该年。days 必须都属于 year。"""
    year = int(year)
    normalized: List[str] = []
    seen = set()
    for raw in days:
        day = _as_day(raw)
        if day is None or day.year != year:
            raise ValueError(f"交易日 {raw!r} 不属于 {year} 年")
        iso = day.isoformat()
        if iso not in seen:
            seen.add(iso)
            normalized.append(iso)
    if len(normalized) < 200:
        raise ValueError(f"{year} 年交易日只有 {len(normalized)} 天，不像完整年历，拒绝落库")
    normalized.sort()
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM trade_calendar WHERE trade_date >= %s AND trade_date < %s",
                (date(year, 1, 1), date(year + 1, 1, 1)),
            )
            cur.executemany(
                "INSERT INTO trade_calendar (trade_date, source, updated_at) "
                "VALUES (%s, %s, now())",
                [(day, source) for day in normalized],
            )
            cur.execute(
                "INSERT INTO trade_calendar_years (year, day_count, source, synced_at) "
                "VALUES (%s, %s, %s, now()) "
                "ON CONFLICT (year) DO UPDATE SET "
                "day_count = EXCLUDED.day_count, source = EXCLUDED.source, synced_at = now()",
                (year, len(normalized), source),
            )
    try:
        from zstock.common.utils.common_utils import invalidate_trade_calendar_cache

        invalidate_trade_calendar_cache()
    except Exception:
        pass
    return len(normalized)


def is_trading_day(day: str) -> Optional[bool]:
    """True=开市，False=休市，None=该年尚未同步。"""
    parsed = _as_day(day)
    if parsed is None:
        return None
    if not year_synced(parsed.year):
        return None
    row = fetch_one(
        "SELECT trade_date FROM trade_calendar WHERE trade_date = %s",
        (parsed,),
    )
    return row is not None


def next_trading_day_after(day: str, *, limit_days: int = 40) -> Optional[str]:
    """day 之后的下一个开市日。所需年份未同步时返回 None。"""
    parsed = _as_day(day)
    if parsed is None:
        return None
    candidate = parsed + timedelta(days=1)
    for _ in range(max(1, int(limit_days))):
        status = is_trading_day(candidate.isoformat())
        if status is None:
            return None
        if status:
            return candidate.isoformat()
        candidate += timedelta(days=1)
    return None


def previous_trading_day_before(day: str, *, limit_days: int = 40) -> Optional[str]:
    """day 之前的上一个开市日。所需年份未同步时返回 None。"""
    parsed = _as_day(day)
    if parsed is None:
        return None
    candidate = parsed - timedelta(days=1)
    for _ in range(max(1, int(limit_days))):
        status = is_trading_day(candidate.isoformat())
        if status is None:
            return None
        if status:
            return candidate.isoformat()
        candidate -= timedelta(days=1)
    return None


def days_between(start: str, end: str) -> Optional[List[str]]:
    """闭区间内的开市日。区间内任一年未同步时返回 None，不能把缺行当成休市。"""
    start_day = _as_day(start)
    end_day = _as_day(end)
    if start_day is None or end_day is None or end_day < start_day:
        return None
    for year in range(start_day.year, end_day.year + 1):
        if not year_synced(year):
            return None
    rows = fetch_all(
        "SELECT trade_date FROM trade_calendar "
        "WHERE trade_date >= %s AND trade_date <= %s ORDER BY trade_date",
        (start_day, end_day),
    )
    out: List[str] = []
    for row in rows:
        value = row.get("trade_date")
        if isinstance(value, datetime):
            out.append(value.date().isoformat())
        elif isinstance(value, date):
            out.append(value.isoformat())
        else:
            out.append(str(value)[:10])
    return out


def year_rows() -> List[dict]:
    rows = fetch_all(
        "SELECT year, day_count, source, synced_at FROM trade_calendar_years ORDER BY year"
    )
    out = []
    for row in rows:
        synced = row.get("synced_at")
        out.append(
            {
                "year": int(row["year"]),
                "day_count": int(row["day_count"]),
                "source": row.get("source"),
                "synced_at": synced.isoformat() if hasattr(synced, "isoformat") else synced,
            }
        )
    return out


def list_days(year: int) -> List[str]:
    rows = fetch_all(
        "SELECT trade_date FROM trade_calendar "
        "WHERE trade_date >= %s AND trade_date < %s ORDER BY trade_date",
        (date(int(year), 1, 1), date(int(year) + 1, 1, 1)),
    )
    out: List[str] = []
    for row in rows:
        value = row.get("trade_date")
        if isinstance(value, datetime):
            out.append(value.date().isoformat())
        elif isinstance(value, date):
            out.append(value.isoformat())
        else:
            out.append(str(value)[:10])
    return out


def synced_years() -> List[int]:
    rows = fetch_all("SELECT year FROM trade_calendar_years ORDER BY year")
    return [int(row["year"]) for row in rows]


def ensure_days(days: Iterable[str]) -> None:
    """测试辅助：不校验年完整度，直接写入给定开市日并标记这些年份已同步。"""
    by_year = {}
    for raw in days:
        parsed = _as_day(raw)
        if parsed is None:
            continue
        by_year.setdefault(parsed.year, []).append(parsed.isoformat())
    for year, items in by_year.items():
        with connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO trade_calendar (trade_date, source, updated_at) "
                    "VALUES (%s, 'test', now()) ON CONFLICT (trade_date) DO NOTHING",
                    [(day,) for day in items],
                )
                cur.execute(
                    "INSERT INTO trade_calendar_years (year, day_count, source, synced_at) "
                    "VALUES (%s, %s, 'test', now()) "
                    "ON CONFLICT (year) DO UPDATE SET day_count = EXCLUDED.day_count",
                    (year, len(items)),
                )
