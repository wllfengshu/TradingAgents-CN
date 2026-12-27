"""每日对账（daily_reconciliation）仓储（PostgreSQL）。

一天一条（主键 ``trade_date``），``payload`` 是日结文档全文（历史文档去掉
``_id``）；对外返回时补一个稳定 ``id``（= trade_date，旧实现是 ObjectId 字符串，
调用方只当不透明主键）。
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from zstock.data_management.db.connection import execute, fetch_all, fetch_one, run_sync


def _jsonb(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _out(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    body = row.get("payload")
    if isinstance(body, str):
        body = json.loads(body)
    doc = dict(body or {})
    doc["id"] = str(doc.get("trade_date") or "")
    return doc


def save_reconciliation_sync(doc: Dict[str, Any]) -> str:
    """按 trade_date 整条覆盖（同日重跑覆盖编辑）；返回交易日。"""
    day = str(doc.get("trade_date") or "")[:10]
    body = {k: v for k, v in dict(doc).items() if k not in ("id", "_id")}
    body["trade_date"] = day
    execute(
        "INSERT INTO daily_reconciliation (trade_date, status, generated_at, payload) "
        "VALUES (%s, %s, %s, %s::jsonb) "
        "ON CONFLICT (trade_date) DO UPDATE SET "
        "status = EXCLUDED.status, generated_at = EXCLUDED.generated_at, payload = EXCLUDED.payload",
        (day, body.get("status"), body.get("generated_at"), _jsonb(body)),
    )
    return day


def list_reconciliations_sync(limit: int = 30) -> List[Dict[str, Any]]:
    rows = fetch_all(
        "SELECT payload FROM daily_reconciliation ORDER BY trade_date DESC LIMIT %s",
        (max(1, int(limit)),),
    )
    return [d for d in (_out(r) for r in rows) if d]


def get_reconciliation_sync(trade_date: str) -> Optional[Dict[str, Any]]:
    day = (trade_date or "")[:10]
    if not day:
        return None
    return _out(
        fetch_one("SELECT payload FROM daily_reconciliation WHERE trade_date = %s::date", (day,))
    )


def all_reconciliations_sync() -> List[Dict[str, Any]]:
    """按交易日升序返回全部日结（收益曲线叠加实盘总资产用）。"""
    rows = fetch_all("SELECT payload FROM daily_reconciliation ORDER BY trade_date ASC")
    return [d for d in (_out(r) for r in rows) if d]


async def save_reconciliation(doc: Dict[str, Any]) -> str:
    return await run_sync(save_reconciliation_sync, doc)


async def list_reconciliations(limit: int = 30) -> List[Dict[str, Any]]:
    return await run_sync(list_reconciliations_sync, limit)


async def get_reconciliation(trade_date: str) -> Optional[Dict[str, Any]]:
    return await run_sync(get_reconciliation_sync, trade_date)


async def all_reconciliations() -> List[Dict[str, Any]]:
    return await run_sync(all_reconciliations_sync)
