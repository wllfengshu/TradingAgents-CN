"""影子账快照 / 调仓回执仓储（PostgreSQL）。

表结构见 ``db/schema/001_init.sql``：
    shadow_snapshots(trade_date PK, signal_trade_date, market_grade, book_state,
                     regime, volatility_regime, holdings jsonb, payload jsonb)
    shadow_receipts(snapshot_date PK, execution_date, executed_at, status,
                    orders_submitted, by_code jsonb, payload jsonb)

口径说明（与历史行为一致的细节）：
- 写入是「按交易日整份覆盖」（原 replace_one upsert），不是字段合并。
- 读取返回**原始 payload**（等于旧文档去掉 ``_id`` 后的形态），字段类型、
  键名与历史文档完全一致（如 ``trade_date`` 仍是 ``"YYYY-MM-DD"`` 字符串）。
- 顶层列只是给 SQL 侧筛选/统计用的冗余，返回时不从列回填——避免同一字段
  两处真源（列与 payload）不一致。
- 交互形态：async 为主（`save_snapshot`），同步同名加 `_sync` 后缀；
  底层共用同一份 SQL。

失败语义：本模块出错抛 ``StorageError`` 子类，由调用方（兼容层或路由）决定
吞掉还是上抛；“出错返回空 dict/False”的兜底保留在
``zstock/data_management/shadow_store.py`` 兼容层里。
"""
from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any, Dict, List, Optional

from zstock.data_management.db.connection import execute, fetch_all, fetch_one, run_sync
from zstock.data_management.db.errors import DataIntegrityError

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------- 内部工具
def _normalize_day(value: Any) -> Optional[str]:
    """把 ``YYYY-MM-DD`` / ``YYYY-MM-DDTHH:MM:SS`` / ``YYYYMMDD`` 归一成 ISO 日期；非法返回 None。"""
    raw = str(value or "").strip()
    if not raw:
        return None
    if len(raw) == 8 and raw.isdigit():
        raw = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    day = raw[:10]
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    return day


def _jsonb(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _payload(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not row:
        return {}
    body = row.get("payload")
    if isinstance(body, dict):
        return dict(body)
    if isinstance(body, str):
        return json.loads(body)
    return {}


# ---------------------------------------------------------------- 快照
_SNAP_COLS = (
    "trade_date",
    "signal_trade_date",
    "market_grade",
    "book_state",
    "regime",
    "volatility_regime",
    "holdings",
    "payload",
)

_SAVE_SNAPSHOT_SQL = f"""
INSERT INTO shadow_snapshots ({", ".join(_SNAP_COLS)})
VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
ON CONFLICT (trade_date) DO UPDATE SET
    signal_trade_date = EXCLUDED.signal_trade_date,
    market_grade = EXCLUDED.market_grade,
    book_state = EXCLUDED.book_state,
    regime = EXCLUDED.regime,
    volatility_regime = EXCLUDED.volatility_regime,
    holdings = EXCLUDED.holdings,
    payload = EXCLUDED.payload
"""


def save_snapshot_sync(payload: Dict[str, Any]) -> None:
    """按 trade_date 整份覆盖一份影子账快照；缺 trade_date 抛 DataIntegrityError。"""
    day = _normalize_day((payload or {}).get("trade_date"))
    if not day:
        raise DataIntegrityError("影子账快照缺 trade_date，拒写")
    doc = {k: v for k, v in dict(payload).items() if k != "_id"}
    doc["trade_date"] = day
    execute(
        _SAVE_SNAPSHOT_SQL,
        (
            day,
            _normalize_day(doc.get("signal_trade_date")),
            doc.get("market_grade"),
            doc.get("book_state"),
            doc.get("regime"),
            doc.get("volatility_regime"),
            _jsonb(doc.get("holdings")) if doc.get("holdings") is not None else None,
            _jsonb(doc),
        ),
    )


def load_snapshot_sync(day: str) -> Optional[Dict[str, Any]]:
    """按交易日读快照；不存在返回 None。"""
    key = _normalize_day(day)
    if not key:
        return None
    row = fetch_one("SELECT payload FROM shadow_snapshots WHERE trade_date = %s", (key,))
    return _payload(row) if row else None


def list_snapshots_sync() -> List[Dict[str, Any]]:
    """按 trade_date 升序返回全部快照。"""
    rows = fetch_all("SELECT payload FROM shadow_snapshots ORDER BY trade_date ASC")
    return [_payload(r) for r in rows]


def latest_snapshot_sync(before: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """最新一份快照；before 给定时只取严格早于该日的。"""
    key = _normalize_day(before) if before else None
    if key:
        row = fetch_one(
            "SELECT payload FROM shadow_snapshots WHERE trade_date < %s "
            "ORDER BY trade_date DESC LIMIT 1",
            (key,),
        )
    else:
        row = fetch_one(
            "SELECT payload FROM shadow_snapshots ORDER BY trade_date DESC LIMIT 1"
        )
    return _payload(row) if row else None


def previous_snapshot_sync(day: str) -> Optional[Dict[str, Any]]:
    """严格早于 day 的最近一份快照。"""
    return latest_snapshot_sync(before=day)


# ---------------------------------------------------------------- 调仓回执
_RECEIPT_COLS = (
    "snapshot_date",
    "execution_date",
    "executed_at",
    "status",
    "orders_submitted",
    "by_code",
    "payload",
)

_SAVE_RECEIPT_SQL = f"""
INSERT INTO shadow_receipts ({", ".join(_RECEIPT_COLS)})
VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
ON CONFLICT (snapshot_date) DO UPDATE SET
    execution_date = EXCLUDED.execution_date,
    executed_at = EXCLUDED.executed_at,
    status = EXCLUDED.status,
    orders_submitted = EXCLUDED.orders_submitted,
    by_code = EXCLUDED.by_code,
    payload = EXCLUDED.payload
"""


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def save_receipt_sync(payload: Dict[str, Any]) -> None:
    """按 snapshot_date 整份覆盖一份调仓回执；缺 snapshot_date 抛 DataIntegrityError。"""
    day = _normalize_day((payload or {}).get("snapshot_date"))
    if not day:
        raise DataIntegrityError("调仓回执缺 snapshot_date，拒写")
    doc = {k: v for k, v in dict(payload).items() if k != "_id"}
    doc["snapshot_date"] = day
    executed_at = doc.get("executed_at")
    execute(
        _SAVE_RECEIPT_SQL,
        (
            day,
            _normalize_day(doc.get("execution_date")),
            None if executed_at is None else str(executed_at),
            doc.get("status"),
            _int_or_none(doc.get("orders_submitted")),
            _jsonb(doc.get("by_code")) if doc.get("by_code") is not None else None,
            _jsonb(doc),
        ),
    )


def load_receipt_sync(day: str) -> Optional[Dict[str, Any]]:
    """按快照交易日读回执；不存在返回 None。"""
    key = _normalize_day(day)
    if not key:
        return None
    row = fetch_one("SELECT payload FROM shadow_receipts WHERE snapshot_date = %s", (key,))
    return _payload(row) if row else None


def list_receipts_sync() -> List[Dict[str, Any]]:
    """按 snapshot_date 升序返回全部回执。"""
    rows = fetch_all("SELECT payload FROM shadow_receipts ORDER BY snapshot_date ASC")
    return [_payload(r) for r in rows]


def delete_receipts_sync(day: str) -> int:
    """删除某日相关的全部回执（命中 snapshot_date / execution_date，或 payload 的 execution_date）。

    对应旧 intraday_0930 里「重跑前清当日回执」的 ``$or`` 条件；返回删除行数。
    """
    key = _normalize_day(day)
    if not key:
        return 0
    return execute(
        "DELETE FROM shadow_receipts "
        "WHERE snapshot_date = %s::date OR execution_date = %s::date "
        "   OR payload->>'execution_date' = %s",
        (key, key, key),
    )


_PATCH_RECEIPT_SQL = """
INSERT INTO shadow_receipts (snapshot_date, payload)
VALUES (%s, %s::jsonb)
ON CONFLICT (snapshot_date) DO UPDATE SET
    payload = shadow_receipts.payload || EXCLUDED.payload,
    status = COALESCE(EXCLUDED.payload->>'status', shadow_receipts.status),
    execution_date = COALESCE(%s::date, shadow_receipts.execution_date),
    executed_at = COALESCE(EXCLUDED.payload->>'executed_at', shadow_receipts.executed_at),
    orders_submitted = COALESCE(
        (EXCLUDED.payload->>'orders_submitted')::int, shadow_receipts.orders_submitted
    ),
    by_code = COALESCE(EXCLUDED.payload->'by_code', shadow_receipts.by_code)
"""


def patch_receipt_sync(day: str, fields: Dict[str, Any]) -> None:
    """按 snapshot_date 局部合并回执（jsonb 顶层键合并，不存在则新建）；对应旧 ``$set`` + upsert。"""
    key = _normalize_day(day)
    if not key:
        raise DataIntegrityError("调仓回执缺 snapshot_date，拒写")
    patch = {k: v for k, v in dict(fields).items() if k not in ("_id", "snapshot_date")}
    patch["snapshot_date"] = key
    execute(
        _PATCH_RECEIPT_SQL,
        (key, _jsonb(patch), _normalize_day(patch.get("execution_date"))),
    )


# ---------------------------------------------------------------- async 包装
async def save_snapshot(payload: Dict[str, Any]) -> None:
    await run_sync(save_snapshot_sync, payload)


async def load_snapshot(day: str) -> Optional[Dict[str, Any]]:
    return await run_sync(load_snapshot_sync, day)


async def list_snapshots() -> List[Dict[str, Any]]:
    return await run_sync(list_snapshots_sync)


async def latest_snapshot(before: Optional[str] = None) -> Optional[Dict[str, Any]]:
    return await run_sync(latest_snapshot_sync, before)


async def previous_snapshot(day: str) -> Optional[Dict[str, Any]]:
    return await run_sync(previous_snapshot_sync, day)


async def save_receipt(payload: Dict[str, Any]) -> None:
    await run_sync(save_receipt_sync, payload)


async def load_receipt(day: str) -> Optional[Dict[str, Any]]:
    return await run_sync(load_receipt_sync, day)


async def list_receipts() -> List[Dict[str, Any]]:
    return await run_sync(list_receipts_sync)


async def delete_receipts(day: str) -> int:
    return await run_sync(delete_receipts_sync, day)


async def patch_receipt(day: str, fields: Dict[str, Any]) -> None:
    await run_sync(patch_receipt_sync, day, fields)
