"""任务（jobs）与因子评估记录（factor_evals）仓储（PostgreSQL）。

表结构见 ``db/schema/001_init.sql``：
    jobs(id text PK, kind, status, message, params jsonb, result jsonb, logs jsonb,
         created_at, updated_at, finished_at, payload jsonb)
    factor_evals(id bigserial PK, job_id, layer, field, created_at, payload jsonb)

口径说明：
- jobs 的时间字段在旧实现里就是 **UTC ISO 字符串**（``Job.created_at``），
  所以 ``payload`` 是输出真源（原样返回字符串），timestamptz 列只用于
  ``ORDER BY created_at`` / 过滤，不参与输出，避免格式漂移。
- factor_evals 的 ``payload`` 即旧文档去掉 ``_id`` 后的全量字段；``id`` 由
  bigserial 生成、对外仍是字符串（旧实现是 ObjectId 字符串，调用方只当不透明 id）。
- ``prune_scheduled_jobs`` 的裁剪条件 ``params.trigger == "scheduled"`` 改为
  jsonb 取值 ``params->>'trigger'``（与 ``002_indexes.sql`` 的表达式索引对齐）。
- 原子状态收尾：``reap_orphan_jobs`` / ``mark_job_error`` 用单条 UPDATE ... RETURNING
  完成（对应旧 ``update_many`` / ``find_one_and_update(AFTER)``）。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from zstock.data_management.db.connection import execute, execute_returning, fetch_all, fetch_one, run_sync

logger = logging.getLogger(__name__)

_JOB_KEYS = (
    "id",
    "kind",
    "status",
    "message",
    "created_at",
    "started_at",
    "finished_at",
    "logs",
    "result",
    "params",
)


def _jsonb(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _ts(value: Any) -> Optional[datetime]:
    """把 ISO 字符串 / datetime 转成可写入 timestamptz 的值（非法值返回 None）。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _payload(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    body = row.get("payload")
    if isinstance(body, str):
        body = json.loads(body)
    return dict(body or {})


def _job_out(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """按旧 ``get_job`` / ``list_jobs`` 的输出键集合裁剪（缺省值也一致）。"""
    body = _payload(row)
    if body is None:
        return None
    body["id"] = str(row["id"])
    return {
        "id": body["id"],
        "kind": body.get("kind"),
        "status": body.get("status"),
        "message": body.get("message") or "",
        "created_at": body.get("created_at") or "",
        "started_at": body.get("started_at"),
        "finished_at": body.get("finished_at"),
        "logs": body.get("logs") or [],
        "result": body.get("result"),
        "params": body.get("params") or {},
    }


# ---------------------------------------------------------------- jobs
_UPSERT_JOB_SQL = """
INSERT INTO jobs (id, kind, status, message, params, result, logs,
                  created_at, updated_at, finished_at, payload)
VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s, %s, %s::jsonb)
ON CONFLICT (id) DO UPDATE SET
    kind = EXCLUDED.kind,
    status = EXCLUDED.status,
    message = EXCLUDED.message,
    params = EXCLUDED.params,
    result = EXCLUDED.result,
    logs = EXCLUDED.logs,
    created_at = EXCLUDED.created_at,
    updated_at = EXCLUDED.updated_at,
    finished_at = EXCLUDED.finished_at,
    payload = EXCLUDED.payload
"""


def upsert_job_sync(doc: Dict[str, Any]) -> None:
    """整份覆盖写入一条任务记录（id = doc["id"]）。"""
    body = {k: v for k, v in dict(doc).items() if k in _JOB_KEYS or k == "updated_at"}
    body.setdefault("logs", [])
    body.setdefault("params", {})
    execute(
        _UPSERT_JOB_SQL,
        (
            str(body.get("id")),
            body.get("kind"),
            body.get("status"),
            body.get("message"),
            _jsonb(body.get("params") or {}),
            _jsonb(body.get("result")),
            _jsonb(list(body.get("logs") or [])),
            _ts(body.get("created_at")),
            _ts(body.get("updated_at")),
            _ts(body.get("finished_at")),
            _jsonb(body),
        ),
    )


def prune_scheduled_jobs_sync(kind: str, keep: int, *, scan_limit: int = 500) -> List[str]:
    """同一 kind 的定时执行记录只保留最近 keep 条；返回被裁剪的 job id 列表。"""
    rows = fetch_all(
        "SELECT id FROM jobs WHERE kind = %s AND params->>'trigger' = 'scheduled' "
        "ORDER BY created_at DESC NULLS LAST OFFSET %s LIMIT %s",
        (kind, max(0, int(keep)), max(0, int(scan_limit))),
    )
    ids = [str(r["id"]) for r in rows]
    if ids:
        execute("DELETE FROM jobs WHERE id = ANY(%s)", (ids,))
    return ids


def list_jobs_sync(limit: int = 50) -> List[Dict[str, Any]]:
    rows = fetch_all(
        "SELECT id, payload FROM jobs ORDER BY created_at DESC NULLS LAST LIMIT %s",
        (int(limit),),
    )
    return [o for o in (_job_out(r) for r in rows) if o]


def get_job_sync(job_id: str) -> Optional[Dict[str, Any]]:
    row = fetch_one("SELECT id, payload FROM jobs WHERE id = %s", (str(job_id),))
    return _job_out(row)


_REAP_WHERE = (
    "payload = payload || jsonb_build_object("
    "'status', 'error', 'message', %s::text, 'finished_at', %s::text, 'updated_at', %s::text)"
)


def reap_orphan_jobs_sync(keep_ids: Optional[Iterable[str]], message: str, now_iso: str) -> int:
    """把仍为 queued/running、且不在本进程内存 keep_ids 里的任务收成 error；返回更新条数。"""
    keep = [str(i) for i in (keep_ids or [])]
    sql = (
        "UPDATE jobs SET status = 'error', message = %s, finished_at = %s, updated_at = %s, "
        f"{_REAP_WHERE} WHERE status IN ('queued', 'running')"
    )
    params: List[Any] = [message, now_iso, now_iso, message, now_iso, now_iso]
    if keep:
        sql += " AND NOT (id = ANY(%s))"
        params.append(keep)
    return execute(sql, tuple(params))


def mark_job_error_sync(job_id: str, message: str, now_iso: str) -> Optional[Dict[str, Any]]:
    """把单个活跃任务原子置为 error 并返回更新后的记录；不存在或已结束返回 None。

    2026-12-27 修复 P2-11：原 SQL 只有 ``WHERE id = %s``，对历史上已 ok/error
    的任务调一次 abort 会把成功记录改写成 error（finished_at 也会被覆盖）。
    加上状态守卫，只允许 queued/running 被终止；已结束的任务原样保留、返回
    None，由路由层区分「不存在」与「已结束」。
    """
    row = execute_returning(
        "UPDATE jobs SET status = 'error', message = %s, finished_at = %s, updated_at = %s, "
        f"{_REAP_WHERE} WHERE id = %s AND status IN ('queued', 'running') "
        "RETURNING id, payload",
        (message, now_iso, now_iso, message, now_iso, now_iso, str(job_id)),
    )
    return _job_out(row)


# ---------------------------------------------------------------- factor_evals
def _eval_out(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    body = _payload(row)
    if body is None:
        return None
    body["id"] = str(row["id"])
    return body


def _eval_id(eval_id: Any) -> Optional[int]:
    try:
        return int(str(eval_id))
    except (TypeError, ValueError):
        return None


def insert_factor_eval_sync(doc: Dict[str, Any]) -> str:
    """新建一条因子评估记录，返回其 id（十进制字符串）。"""
    body = {k: v for k, v in dict(doc).items() if k not in ("id", "_id")}
    row = execute_returning(
        "INSERT INTO factor_evals (job_id, layer, field, created_at, payload) "
        "VALUES (%s, %s, %s, %s, %s::jsonb) RETURNING id",
        (
            body.get("job_id"),
            body.get("layer"),
            body.get("field"),
            _ts(body.get("created_at")),
            _jsonb(body),
        ),
    )
    return str(row["id"])


def update_factor_eval_sync(eval_id: str, patch: Dict[str, Any]) -> None:
    """按顶层字段合并更新（对应旧 ``$set``）；id 非法或不存在时静默跳过。"""
    key = _eval_id(eval_id)
    if key is None:
        return
    execute(
        "UPDATE factor_evals SET payload = payload || %s::jsonb WHERE id = %s",
        (_jsonb(patch), key),
    )


def get_factor_eval_sync(eval_id: str) -> Optional[Dict[str, Any]]:
    key = _eval_id(eval_id)
    if key is None:
        return None
    return _eval_out(fetch_one("SELECT id, payload FROM factor_evals WHERE id = %s", (key,)))


def list_factor_evals_sync(limit: int = 30) -> List[Dict[str, Any]]:
    rows = fetch_all(
        "SELECT id, payload FROM factor_evals ORDER BY created_at DESC NULLS LAST, id DESC LIMIT %s",
        (int(limit),),
    )
    return [o for o in (_eval_out(r) for r in rows) if o]


# ---------------------------------------------------------------- async 包装
async def upsert_job(doc: Dict[str, Any]) -> None:
    await run_sync(upsert_job_sync, doc)


async def prune_scheduled_jobs(kind: str, keep: int, *, scan_limit: int = 500) -> List[str]:
    return await run_sync(prune_scheduled_jobs_sync, kind, keep, scan_limit=scan_limit)


async def list_jobs(limit: int = 50) -> List[Dict[str, Any]]:
    return await run_sync(list_jobs_sync, limit)


async def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    return await run_sync(get_job_sync, job_id)


async def reap_orphan_jobs(keep_ids: Optional[Iterable[str]], message: str, now_iso: str) -> int:
    return await run_sync(reap_orphan_jobs_sync, keep_ids, message, now_iso)


async def mark_job_error(job_id: str, message: str, now_iso: str) -> Optional[Dict[str, Any]]:
    return await run_sync(mark_job_error_sync, job_id, message, now_iso)


async def insert_factor_eval(doc: Dict[str, Any]) -> str:
    return await run_sync(insert_factor_eval_sync, doc)


async def update_factor_eval(eval_id: str, patch: Dict[str, Any]) -> None:
    await run_sync(update_factor_eval_sync, eval_id, patch)


async def get_factor_eval(eval_id: str) -> Optional[Dict[str, Any]]:
    return await run_sync(get_factor_eval_sync, eval_id)


async def list_factor_evals(limit: int = 30) -> List[Dict[str, Any]]:
    return await run_sync(list_factor_evals_sync, limit)
