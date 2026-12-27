"""仓储共用的小工具：把 PG 返回的行转成对外的字段形态（历史文档口径）。

旧调用方（策略/研究/前端）长期按该口径消费数据，例如：
- ``trade_date`` / ``ann_date`` / ``end_date`` 是 ``"YYYY-MM-DD"`` 字符串
  （分钟线是 ``"YYYY-MM-DD HH:MM:SS"``）；
- ``updated_at`` 是不带时区的 UTC ``datetime``。
统一在这里做转换，保证门面输出与迁移前逐字段一致。
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List


def to_naive_utc(value: datetime) -> datetime:
    """带时区的 datetime 转成 naive UTC。"""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def format_value(column: str, value: Any) -> Any:
    """把单个列值转成旧文档口径。"""
    if isinstance(value, datetime):
        if column == "updated_at":
            return to_naive_utc(value)
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        if value.time() == time(0, 0):
            return value.strftime("%Y-%m-%d")
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, Decimal):
        return float(value)
    return value


def convert_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: format_value(k, v) for k, v in row.items()}


def convert_rows(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [convert_row(r) for r in rows]
