"""任务与因子测评结果持久化到 Mongo。"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from zstock.common.utils.db_utils import get_database

logger = logging.getLogger(__name__)

COL_JOBS = "zstock_jobs"
COL_FACTOR_EVALS = "zstock_factor_evals"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _jsonable(obj: Any) -> Any:
    """把 numpy/pandas 标量及 NaN/Inf 转成 JSON/Mongo 安全类型。"""
    if obj is None or isinstance(obj, (str, int, bool)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(x) for x in obj]
    try:
        import numpy as np

        if isinstance(obj, np.generic):
            return _jsonable(obj.item())
        if isinstance(obj, np.ndarray):
            return _jsonable(obj.tolist())
    except Exception as e:
        # numpy 未安装或对象不是 numpy 类型时继续走后续兜底
        logger.debug("numpy 转换跳过: %s", e)
    # pandas Timestamp 等
    if hasattr(obj, "isoformat") and callable(obj.isoformat):
        try:
            return obj.isoformat()
        except Exception as e:
            logger.debug("isoformat 转换失败，继续按普通类型兜底: %s", e)
    try:
        num = float(obj)
        return num if math.isfinite(num) else None
    except Exception:
        return str(obj)


async def ensure_job_indexes(db=None) -> None:
    db = db or get_database()
    await db[COL_JOBS].create_index([("created_at", -1)])
    await db[COL_JOBS].create_index([("status", 1), ("created_at", -1)])
    # 定时执行记录按 (kind, trigger) 保留最近 N 条时用得上。
    await db[COL_JOBS].create_index([("kind", 1), ("params.trigger", 1), ("created_at", -1)])
    await db[COL_FACTOR_EVALS].create_index([("created_at", -1)])
    await db[COL_FACTOR_EVALS].create_index([("job_id", 1)])
    await db[COL_FACTOR_EVALS].create_index([("layer", 1), ("field", 1), ("created_at", -1)])


async def upsert_job(job: Any) -> None:
    """把内存 Job 写入 Mongo（_id=job.id）。"""
    try:
        db = get_database()
    except Exception as e:
        logger.error("upsert_job 跳过（无库）: %s", e)
        return
    doc = {
        "_id": job.id,
        "kind": job.kind,
        "status": job.status,
        "message": job.message,
        "created_at": job.created_at,
        "started_at": getattr(job, "started_at", None),
        "finished_at": job.finished_at,
        "logs": list(job.logs or [])[-200:],
        "result": _jsonable(job.result),
        "params": _jsonable(getattr(job, "params", None) or {}),
        "updated_at": _now(),
    }
    try:
        await db[COL_JOBS].replace_one({"_id": job.id}, doc, upsert=True)
    except Exception as e:
        logger.error("upsert_job 失败 %s: %s", job.id, e)


async def prune_scheduled_jobs(kind: str, keep: int, *, scan_limit: int = 500) -> List[str]:
    """同一 kind 的定时执行记录只保留最近 ``keep`` 条，返回被删除的 job id。

    盘中任务 09:15~14:59 每分钟一拍，一天 200+ 条；若不裁剪，页面「异步任务」
    列表（默认取最近 N 条）会被心跳淹没，8:00/9:15 这种定点任务的记录反而
    看不见——正是「任务怎么没运行」错觉的成因。只裁 ``params.trigger ==
    "scheduled"`` 的记录，「立即跑」和其他异步任务不受影响。
    """
    db = get_database()
    query = {"kind": kind, "params.trigger": "scheduled"}
    docs = await (
        db[COL_JOBS]
        .find(query, {"_id": 1})
        .sort("created_at", -1)
        .skip(keep)
        .limit(scan_limit)
        .to_list(scan_limit)
    )
    ids = [str(d["_id"]) for d in docs]
    if ids:
        await db[COL_JOBS].delete_many({"_id": {"$in": ids}})
    return ids


async def list_jobs(limit: int = 50) -> List[Dict[str, Any]]:
    try:
        db = get_database()
    except Exception:
        return []
    cursor = db[COL_JOBS].find({}).sort("created_at", -1).limit(limit)
    rows: List[Dict[str, Any]] = []
    async for doc in cursor:
        rows.append(
            _jsonable(
                {
                    "id": str(doc.get("_id")),
                    "kind": doc.get("kind"),
                    "status": doc.get("status"),
                    "message": doc.get("message") or "",
                    "created_at": doc.get("created_at") or "",
                    "started_at": doc.get("started_at"),
                    "finished_at": doc.get("finished_at"),
                    "logs": doc.get("logs") or [],
                    "result": doc.get("result"),
                    "params": doc.get("params") or {},
                }
            )
        )
    return rows


async def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    try:
        db = get_database()
    except Exception as e:
        logger.debug("读取任务 %s 时数据库未就绪: %s", job_id, e)
        return None
    doc = await db[COL_JOBS].find_one({"_id": job_id})
    if not doc:
        return None
    return _jsonable(
        {
            "id": str(doc.get("_id")),
            "kind": doc.get("kind"),
            "status": doc.get("status"),
            "message": doc.get("message") or "",
            "created_at": doc.get("created_at") or "",
            "started_at": doc.get("started_at"),
            "finished_at": doc.get("finished_at"),
            "logs": doc.get("logs") or [],
            "result": doc.get("result"),
            "params": doc.get("params") or {},
        }
    )


async def reap_orphan_jobs(
    *,
    keep_ids: Optional[set[str]] = None,
    message: str = "服务重启或进程退出，任务已中断",
) -> Dict[str, Any]:
    """把 Mongo 里仍标为 queued/running、但不在本进程内存中的任务收成 error。

    隔离线程任务一旦进程被杀掉，不会走到 job_store 的 finally，容易永久 running。
    """
    try:
        db = get_database()
    except Exception as e:
        return {"ok": False, "updated": 0, "error": str(e)}

    keep = keep_ids or set()
    now = _now()
    query: Dict[str, Any] = {"status": {"$in": ["queued", "running"]}}
    if keep:
        query["_id"] = {"$nin": list(keep)}
    try:
        result = await db[COL_JOBS].update_many(
            query,
            {
                "$set": {
                    "status": "error",
                    "message": message,
                    "finished_at": now,
                    "updated_at": now,
                }
            },
        )
        return {"ok": True, "updated": int(result.modified_count or 0)}
    except Exception as e:
        logger.error("reap_orphan_jobs 失败: %s", e)
        return {"ok": False, "updated": 0, "error": str(e)}


async def mark_job_error(
    job_id: str,
    *,
    message: str = "已手动终止",
) -> Optional[Dict[str, Any]]:
    try:
        db = get_database()
    except Exception as e:
        logger.debug("标记任务 %s 失败时数据库未就绪: %s", job_id, e)
        return None
    now = _now()
    from pymongo import ReturnDocument

    doc = await db[COL_JOBS].find_one_and_update(
        {"_id": job_id},
        {
            "$set": {
                "status": "error",
                "message": message,
                "finished_at": now,
                "updated_at": now,
            }
        },
        return_document=ReturnDocument.AFTER,
    )
    if not doc:
        return None
    return await get_job(job_id)


async def begin_factor_eval(
    *,
    job_id: str,
    start: str,
    end: str,
    universe_mode: str,
    period: int,
    layer: Optional[str],
    field: Optional[str],
    total: int = 0,
) -> str:
    """测评开始即入库，状态 running，便于前端过程中可见。"""
    db = get_database()
    from bson import ObjectId

    oid = ObjectId()
    doc = {
        "_id": oid,
        "job_id": job_id,
        "start": start,
        "end": end,
        "universe_mode": universe_mode,
        "period": period,
        "layer": layer,
        "field": field,
        "status": "running",
        "progress": "启动中",
        "done": 0,
        "total": int(total or 0),
        "rows": [],
        "row_count": 0,
        "created_at": _now(),
        "updated_at": _now(),
    }
    await db[COL_FACTOR_EVALS].insert_one(doc)
    return str(oid)


async def update_factor_eval(
    eval_id: str,
    *,
    rows: Optional[List[Dict[str, Any]]] = None,
    done: Optional[int] = None,
    total: Optional[int] = None,
    progress: Optional[str] = None,
    status: Optional[str] = None,
    error: Optional[str] = None,
) -> None:
    from bson import ObjectId

    db = get_database()
    try:
        oid = ObjectId(eval_id)
    except Exception:
        return
    patch: Dict[str, Any] = {"updated_at": _now()}
    if rows is not None:
        clean = _jsonable(rows)
        patch["rows"] = clean
        patch["row_count"] = len(clean) if isinstance(clean, list) else 0
    if done is not None:
        patch["done"] = int(done)
    if total is not None:
        patch["total"] = int(total)
    if progress is not None:
        patch["progress"] = progress
    if status is not None:
        patch["status"] = status
    if error is not None:
        patch["error"] = error
    await db[COL_FACTOR_EVALS].update_one({"_id": oid}, {"$set": patch})


async def save_factor_eval(
    *,
    job_id: str,
    start: str,
    end: str,
    universe_mode: str,
    period: int,
    layer: Optional[str],
    field: Optional[str],
    rows: List[Dict[str, Any]],
    eval_id: Optional[str] = None,
    status: str = "ok",
) -> str:
    """完成写入；若已有 eval_id 则更新，否则新建。"""
    clean_rows = _jsonable(rows)
    if eval_id:
        await update_factor_eval(
            eval_id,
            rows=clean_rows if isinstance(clean_rows, list) else [],
            done=len(clean_rows) if isinstance(clean_rows, list) else 0,
            progress="完成",
            status=status,
        )
        return eval_id

    db = get_database()
    from bson import ObjectId

    oid = ObjectId()
    doc = {
        "_id": oid,
        "job_id": job_id,
        "start": start,
        "end": end,
        "universe_mode": universe_mode,
        "period": period,
        "layer": layer,
        "field": field,
        "status": status,
        "progress": "完成",
        "done": len(clean_rows) if isinstance(clean_rows, list) else 0,
        "total": len(clean_rows) if isinstance(clean_rows, list) else 0,
        "rows": clean_rows,
        "row_count": len(clean_rows) if isinstance(clean_rows, list) else 0,
        "created_at": _now(),
        "updated_at": _now(),
    }
    await db[COL_FACTOR_EVALS].insert_one(doc)
    return str(oid)


async def get_factor_eval(eval_id: str) -> Optional[Dict[str, Any]]:
    from bson import ObjectId

    db = get_database()
    try:
        oid = ObjectId(eval_id)
    except Exception:
        return None
    doc = await db[COL_FACTOR_EVALS].find_one({"_id": oid})
    if not doc:
        return None
    out = dict(doc)
    out["id"] = str(out.pop("_id"))
    return _jsonable(out)


async def list_factor_evals(limit: int = 30) -> List[Dict[str, Any]]:
    try:
        db = get_database()
    except Exception:
        return []
    cursor = db[COL_FACTOR_EVALS].find({}).sort("created_at", -1).limit(limit)
    rows: List[Dict[str, Any]] = []
    async for doc in cursor:
        preview = doc.get("rows") or []
        if isinstance(preview, list):
            preview = preview[:5]
        rows.append(
            _jsonable(
                {
                    "id": str(doc.get("_id")),
                    "job_id": doc.get("job_id"),
                    "start": doc.get("start"),
                    "end": doc.get("end"),
                    "universe_mode": doc.get("universe_mode"),
                    "period": doc.get("period"),
                    "layer": doc.get("layer"),
                    "field": doc.get("field"),
                    "status": doc.get("status") or "ok",
                    "progress": doc.get("progress") or "",
                    "done": doc.get("done"),
                    "total": doc.get("total"),
                    "row_count": doc.get("row_count")
                    or (len(doc.get("rows") or []) if isinstance(doc.get("rows"), list) else 0),
                    "created_at": doc.get("created_at"),
                    "updated_at": doc.get("updated_at"),
                    "preview": preview,
                }
            )
        )
    return rows
