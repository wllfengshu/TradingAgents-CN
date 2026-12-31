"""同步 A 股交易日历到 PostgreSQL trade_calendar。

优先 stockdb 在线表：
    rd.get("交易日历", "2026").ol()
    返回 {"dates": ["2026-01-05", ...]}，dates 为该年开市日。
本地 rd.get(...).do() 没有这张表。stockdb 在线不可用时，改用 akshare
的 tool_trade_date_hist_sina，并在 trade_calendar_years.source 记下实际来源。

用法：
    python -m zstock.data_management.script.sync_trade_calendar --year 2026
    python -m zstock.data_management.script.sync_trade_calendar --start-year 2000 --end-year 2027
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger(__name__)

_AKSHARE_DAYS: Optional[List[str]] = None


def parse_calendar_payload(payload: Any, year: int) -> List[str]:
    """把 stockdb 返回值收成该年的 YYYY-MM-DD 列表。"""
    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError(f"stockdb 交易日历返回错误: {payload.get('error')}")
    raw_days: Any = None
    if isinstance(payload, dict):
        raw_days = payload.get("dates")
    elif isinstance(payload, (list, tuple)):
        raw_days = payload
    if not isinstance(raw_days, (list, tuple)) or not raw_days:
        raise RuntimeError(f"stockdb 交易日历 {year} 没有 dates 列表: {type(payload).__name__}")
    days: List[str] = []
    for item in raw_days:
        text = str(item).strip()
        digits = "".join(ch for ch in text if ch.isdigit())
        if len(digits) >= 8:
            iso = f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
        else:
            iso = text[:10]
        if not iso.startswith(f"{int(year):04d}-"):
            raise RuntimeError(f"stockdb 交易日历 {year} 含有其他年份日期: {item!r}")
        days.append(iso)
    return days


def fetch_year_stockdb(year: int, *, sdk=None) -> List[str]:
    """调用 rd.get("交易日历", "YYYY").ol() 取一年开市日。"""
    if sdk is None:
        from zstock.common.utils.stockdb_utils import StockDbClient

        client = StockDbClient()
        client.connect()
        sdk = client._require()
    rd = getattr(sdk, "rd", None)
    if rd is None:
        raise RuntimeError("stock_sdk 无 rd，无法读取交易日历")
    payload = rd.get("交易日历", str(int(year))).ol()
    return parse_calendar_payload(payload, int(year))


def _akshare_days() -> List[str]:
    global _AKSHARE_DAYS
    if _AKSHARE_DAYS is not None:
        return _AKSHARE_DAYS
    from zstock.common.utils.akshare_utils import _get_ak

    ak = _get_ak()
    fn = getattr(ak, "tool_trade_date_hist_sina", None)
    if fn is None:
        raise RuntimeError("akshare 无 tool_trade_date_hist_sina，无法读取交易日历")
    df = fn()
    if df is None or not hasattr(df, "columns") or "trade_date" not in df.columns:
        raise RuntimeError("akshare 交易日历没有 trade_date 列")
    days = []
    for item in df["trade_date"].tolist():
        text = str(item)[:10]
        if len(text) == 10:
            days.append(text)
    if not days:
        raise RuntimeError("akshare 交易日历为空")
    _AKSHARE_DAYS = days
    return days


def fetch_year_akshare(year: int) -> List[str]:
    """从 akshare 新浪交易日历切出一年。该年没有完整覆盖时拒绝。"""
    year = int(year)
    days = [day for day in _akshare_days() if day.startswith(f"{year:04d}-")]
    covered = _akshare_days()
    if not covered or covered[0][:4] > f"{year:04d}" or covered[-1][:4] < f"{year:04d}":
        raise RuntimeError(
            f"akshare 交易日历未覆盖 {year} 年（{covered[0] if covered else '-'} ~ {covered[-1] if covered else '-'}）"
        )
    if covered[-1] < f"{year:04d}-12-31" and year >= date.today().year:
        # 当年或次年若日历还没发布到年底，不能把未发布日期当成已同步全年。
        if year > date.today().year or covered[-1] < date.today().isoformat():
            raise RuntimeError(f"akshare 交易日历只到 {covered[-1]}，{year} 年尚未完整")
    return days


def fetch_year(year: int, *, sdk=None, source: str = "auto") -> Tuple[List[str], str]:
    """取一年开市日。返回 (dates, source)。"""
    source = (source or "auto").strip().lower()
    if source not in {"auto", "stockdb", "akshare"}:
        raise ValueError(f"不支持的日历来源: {source}")
    if source in {"auto", "stockdb"}:
        try:
            return fetch_year_stockdb(year, sdk=sdk), "stockdb"
        except Exception as exc:
            if source == "stockdb":
                raise
            logger.warning("stockdb 交易日历 %s 不可用，改用 akshare: %s", year, exc)
    return fetch_year_akshare(year), "akshare"


def sync_years(
    start_year: int,
    end_year: int,
    *,
    sdk=None,
    source: str = "auto",
) -> Dict[str, Any]:
    from zstock.data_management.db.connection import init_storage
    from zstock.data_management.stores import calendar_store

    if end_year < start_year:
        raise ValueError("end_year 不能早于 start_year")
    init_storage()
    written: Dict[str, int] = {}
    sources: Dict[str, str] = {}
    stockdb_failed = False
    for year in range(int(start_year), int(end_year) + 1):
        year_source = source
        if source == "auto" and stockdb_failed:
            year_source = "akshare"
        try:
            days, used = fetch_year(year, sdk=sdk, source=year_source)
        except Exception:
            if source == "auto" and year_source != "akshare":
                stockdb_failed = True
                days, used = fetch_year(year, sdk=sdk, source="akshare")
            else:
                raise
        if used != "stockdb":
            stockdb_failed = True
        count = calendar_store.replace_year(year, days, source=used)
        written[str(year)] = count
        sources[str(year)] = used
        logger.info("交易日历已写入 %s 年 %s 天 source=%s", year, count, used)
    return {"ok": True, "years": written, "sources": sources}


def main(argv: Optional[List[str]] = None) -> int:
    today = date.today()
    parser = argparse.ArgumentParser(description="同步交易日历到 PostgreSQL")
    parser.add_argument("--year", type=int, default=None, help="只同步这一年")
    parser.add_argument("--start-year", type=int, default=2000)
    parser.add_argument("--end-year", type=int, default=today.year + 1)
    parser.add_argument(
        "--source",
        choices=("auto", "stockdb", "akshare"),
        default="auto",
        help="auto 先试 stockdb，失败再改用 akshare",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    start_year = args.year if args.year is not None else args.start_year
    end_year = args.year if args.year is not None else args.end_year
    try:
        result = sync_years(start_year, end_year, source=args.source)
    except Exception as exc:  # noqa: BLE001
        logger.error("交易日历同步失败: %s", exc)
        return 1
    logger.info("交易日历同步完成 %s", result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
