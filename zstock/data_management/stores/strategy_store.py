"""策略与回测记录仓储（PostgreSQL）。

表结构见 ``db/schema/001_init.sql``：
    strategies(id PK, name, description, params jsonb, created_at, updated_at, payload jsonb)
    backtests(id PK, strategy_id, job_id, status, start_date, end_date, metrics jsonb,
              equity jsonb, error, created_at, finished_at, payload jsonb)

口径说明：
- **id 是 24 位十六进制随机串**（不透明字符串，与历史 id 外观一致，
  调用方只当它是不透明字符串用）。
- **时间输出**：以 timestamptz 列为准，统一 ``astimezone(utc).isoformat()``，
  与旧 ``strategy_store._serialize`` 输出逐字符一致（如 ``2026-11-15T04:49:19.729000+00:00``）。
  迁移时 payload 里的时间戳是不带时区的字符串（``2026-11-15T04:49:19.729000``），
  不能作为真源，只在列缺失时兜底。
- ``payload`` 存除时间戳/主键外的原文档字段；业务拼装（active_factors 合并、
  列表摘要）留在兼容层 ``zstock/data_management/strategy_store.py``，本模块只管存取。
"""
from __future__ import annotations

import json
import secrets
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from zstock.data_management.db.connection import execute, execute_returning, fetch_all, fetch_one, run_sync

_TS_KEYS = ("created_at", "updated_at", "finished_at")


def new_id() -> str:
    """生成 24 位十六进制记录 id（外观同旧 ObjectId，业务上是不透明字符串）。"""
    return secrets.token_hex(12)


def _jsonb(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _iso_utc(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _date_or_none(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if len(raw) == 8 and raw.isdigit():
        raw = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        # 回测区间允许留空字符串；非法日期不阻断建档，列置空、原值留在 payload
        return None


def _body(doc: Dict[str, Any]) -> Dict[str, Any]:
    """去掉主键与时间戳后的 payload 体（时间统一由列承载）。"""
    return {k: v for k, v in dict(doc).items() if k not in _TS_KEYS and k not in ("_id", "id")}


def _out(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    payload = row.get("payload")
    if isinstance(payload, str):
        payload = json.loads(payload)
    out = dict(payload or {})
    out["id"] = row["id"]
    for key in _TS_KEYS:
        if key in row:
            out[key] = _iso_utc(row.get(key))
    return out


# ---------------------------------------------------------------- 策略
_STRATEGY_COLS = ("id", "name", "description", "params", "created_at", "updated_at", "payload")


def insert_strategy_sync(doc: Dict[str, Any], strategy_id: Optional[str] = None) -> Dict[str, Any]:
    """新建策略记录，返回与旧序列化一致的 dict。"""
    sid = strategy_id or new_id()
    body = dict(doc)
    body["id"] = sid
    row = execute_returning(
        "INSERT INTO strategies (id, name, description, params, created_at, updated_at, payload) "
        "VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s::jsonb) RETURNING *",
        (
            sid,
            doc.get("name"),
            doc.get("description"),
            _jsonb(doc.get("params") or {}),
            doc.get("created_at"),
            doc.get("updated_at"),
            _jsonb(_body(doc)),
        ),
    )
    return _out(row)  # type: ignore[return-value]


def get_strategy_sync(strategy_id: str) -> Optional[Dict[str, Any]]:
    return _out(fetch_one("SELECT * FROM strategies WHERE id = %s", (str(strategy_id),)))


def list_strategies_sync(limit: int = 100) -> List[Dict[str, Any]]:
    rows = fetch_all(
        "SELECT * FROM strategies ORDER BY updated_at DESC NULLS LAST LIMIT %s", (int(limit),)
    )
    return [o for o in (_out(r) for r in rows) if o]


def replace_strategy_sync(strategy_id: str, doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """整份替换（name/description/params/updated_at）；不存在返回 None。"""
    row = execute_returning(
        "UPDATE strategies SET name = %s, description = %s, params = %s::jsonb, "
        "updated_at = %s, payload = %s::jsonb WHERE id = %s RETURNING *",
        (
            doc.get("name"),
            doc.get("description"),
            _jsonb(doc.get("params") or {}),
            doc.get("updated_at"),
            _jsonb(_body(doc)),
            str(strategy_id),
        ),
    )
    return _out(row)


def delete_strategy_sync(strategy_id: str) -> bool:
    return execute("DELETE FROM strategies WHERE id = %s", (str(strategy_id),)) > 0


# ---------------------------------------------------------------- 回测记录
def insert_backtest_sync(doc: Dict[str, Any], backtest_id: Optional[str] = None) -> Dict[str, Any]:
    bid = backtest_id or new_id()
    row = execute_returning(
        "INSERT INTO backtests (id, strategy_id, job_id, status, start_date, end_date, metrics, "
        "equity, error, created_at, finished_at, payload) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s, %s::jsonb) RETURNING *",
        (
            bid,
            doc.get("strategy_id"),
            doc.get("job_id"),
            doc.get("status"),
            _date_or_none(doc.get("start_date")),
            _date_or_none(doc.get("end_date")),
            _jsonb(doc.get("metrics") or {}),
            _jsonb(doc.get("equity") or []),
            doc.get("error"),
            doc.get("created_at"),
            doc.get("finished_at"),
            _jsonb(_body(doc)),
        ),
    )
    return _out(row)  # type: ignore[return-value]


def update_backtest_sync(backtest_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """回填回测终态（status/finished_at/metrics/equity/error）；不存在也返回当前记录（对齐旧行为）。"""
    allowed = ("status", "metrics", "equity", "error", "finished_at", "job_id", "start_date", "end_date")
    patch = {k: v for k, v in fields.items() if k in allowed}
    row = fetch_one("SELECT * FROM backtests WHERE id = %s", (str(backtest_id),))
    if not row:
        return None
    payload = row.get("payload") if isinstance(row.get("payload"), dict) else json.loads(row.get("payload") or "{}")
    payload.update({k: v for k, v in patch.items() if k not in _TS_KEYS})
    sets = ["payload = %s::jsonb"]
    params: List[Any] = [_jsonb(payload)]
    if "status" in patch:
        sets.append("status = %s")
        params.append(patch["status"])
    if "error" in patch:
        sets.append("error = %s")
        params.append(patch["error"])
    if "metrics" in patch:
        sets.append("metrics = %s::jsonb")
        params.append(_jsonb(patch["metrics"]))
    if "equity" in patch:
        sets.append("equity = %s::jsonb")
        params.append(_jsonb(patch["equity"]))
    if "finished_at" in patch:
        sets.append("finished_at = %s")
        params.append(patch["finished_at"])
    if "job_id" in patch:
        sets.append("job_id = %s")
        params.append(patch["job_id"])
    params.append(str(backtest_id))
    updated = execute_returning(
        f"UPDATE backtests SET {', '.join(sets)} WHERE id = %s RETURNING *", tuple(params)
    )
    return _out(updated)


def get_backtest_sync(backtest_id: str) -> Optional[Dict[str, Any]]:
    return _out(fetch_one("SELECT * FROM backtests WHERE id = %s", (str(backtest_id),)))


def list_backtests_sync(strategy_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    if strategy_id:
        rows = fetch_all(
            "SELECT * FROM backtests WHERE strategy_id = %s ORDER BY created_at DESC NULLS LAST LIMIT %s",
            (str(strategy_id), int(limit)),
        )
    else:
        rows = fetch_all(
            "SELECT * FROM backtests ORDER BY created_at DESC NULLS LAST LIMIT %s", (int(limit),)
        )
    return [o for o in (_out(r) for r in rows) if o]


# ---------------------------------------------------------------- async 包装
async def insert_strategy(doc: Dict[str, Any], strategy_id: Optional[str] = None) -> Dict[str, Any]:
    return await run_sync(insert_strategy_sync, doc, strategy_id)


async def get_strategy(strategy_id: str) -> Optional[Dict[str, Any]]:
    return await run_sync(get_strategy_sync, strategy_id)


async def list_strategies(limit: int = 100) -> List[Dict[str, Any]]:
    return await run_sync(list_strategies_sync, limit)


async def replace_strategy(strategy_id: str, doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return await run_sync(replace_strategy_sync, strategy_id, doc)


async def delete_strategy(strategy_id: str) -> bool:
    return await run_sync(delete_strategy_sync, strategy_id)


async def insert_backtest(doc: Dict[str, Any], backtest_id: Optional[str] = None) -> Dict[str, Any]:
    return await run_sync(insert_backtest_sync, doc, backtest_id)


async def update_backtest(backtest_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return await run_sync(update_backtest_sync, backtest_id, fields)


async def get_backtest(backtest_id: str) -> Optional[Dict[str, Any]]:
    return await run_sync(get_backtest_sync, backtest_id)


async def list_backtests(strategy_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    return await run_sync(list_backtests_sync, strategy_id, limit)
