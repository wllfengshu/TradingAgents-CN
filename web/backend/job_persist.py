"""任务与因子测评结果持久化（PostgreSQL，经 ``stores.job_store`` 存取）。"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from zstock.data_management.db.errors import StorageError
from zstock.data_management.stores import job_store

logger = logging.getLogger(__name__)

# 任务日志在库里 / 接口返回里保留的最大条数（统一口径：落库与 API 响应一致）。
# 完整日志始终在 logs/<脚本>/<日期>.log，这里只是让 UI/历史任务尽量接近全量。
JOB_LOGS_MAX = 2000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _jsonable(obj: Any) -> Any:
    """把 numpy/pandas 标量及 NaN/Inf 转成 JSON 安全类型。"""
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
    """索引已在 ``db/schema/002_indexes.sql`` 建好（jobs/factor_evals），保留空实现兼容旧调用。"""
    return None


async def upsert_job(job: Any) -> None:
    """把内存 Job 写入库（主键 = job.id）。"""
    doc = {
        "id": str(job.id),
        "kind": job.kind,
        "status": job.status,
        "message": job.message,
        "created_at": job.created_at,
        "started_at": getattr(job, "started_at", None),
        "finished_at": job.finished_at,
        "logs": list(job.logs or [])[-JOB_LOGS_MAX:],
        "result": _jsonable(job.result),
        "params": _jsonable(getattr(job, "params", None) or {}),
        "updated_at": _now(),
    }
    try:
        await job_store.upsert_job(doc)
    except (StorageError, Exception) as e:  # noqa: BLE001
        logger.error("upsert_job 失败 %s: %s", job.id, e)


async def prune_scheduled_jobs(kind: str, keep: int, *, scan_limit: int = 500) -> List[str]:
    """同一 kind 的定时执行记录只保留最近 ``keep`` 条，返回被删除的 job id。

    盘中任务 09:15~14:59 每分钟一拍，一天 200+ 条；若不裁剪，页面「异步任务」
    列表（默认取最近 N 条）会被心跳淹没，8:00/9:15 这种定点任务的记录反而
    看不见——正是「任务怎么没运行」错觉的成因。只裁 ``params.trigger ==
    "scheduled"`` 的记录，「立即跑」和其他异步任务不受影响。
    """
    return await job_store.prune_scheduled_jobs(kind, keep, scan_limit=scan_limit)


async def list_jobs(limit: int = 50) -> List[Dict[str, Any]]:
    try:
        rows = await job_store.list_jobs(limit)
    except Exception as e:  # noqa: BLE001
        logger.debug("list_jobs 读取失败: %s", e)
        return []
    return [_jsonable(r) for r in rows]


async def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    try:
        doc = await job_store.get_job(str(job_id))
    except Exception as e:  # noqa: BLE001
        logger.debug("读取任务 %s 时数据库未就绪: %s", job_id, e)
        return None
    return _jsonable(doc) if doc else None


async def reap_orphan_jobs(
    *,
    keep_ids: Optional[set] = None,
    message: str = "服务重启或进程退出，任务已中断",
) -> Dict[str, Any]:
    """把库里仍标为 queued/running、但不在本进程内存中的任务收成 error。

    隔离线程任务一旦进程被杀掉，不会走到 job_store 的 finally，容易永久 running。
    """
    now = _now()
    try:
        updated = await job_store.reap_orphan_jobs(keep_ids or set(), message, now)
        return {"ok": True, "updated": int(updated or 0)}
    except Exception as e:  # noqa: BLE001
        logger.error("reap_orphan_jobs 失败: %s", e)
        return {"ok": False, "updated": 0, "error": str(e)}


async def mark_job_error(
    job_id: str,
    *,
    message: str = "已手动终止",
) -> Optional[Dict[str, Any]]:
    try:
        doc = await job_store.mark_job_error(str(job_id), message, _now())
    except Exception as e:  # noqa: BLE001
        logger.debug("标记任务 %s 失败: %s", job_id, e)
        return None
    return _jsonable(doc) if doc else None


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
    now = _now()
    doc = {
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
        "created_at": now,
        "updated_at": now,
    }
    return await job_store.insert_factor_eval(doc)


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
    await job_store.update_factor_eval(eval_id, patch)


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

    now = _now()
    count = len(clean_rows) if isinstance(clean_rows, list) else 0
    doc = {
        "job_id": job_id,
        "start": start,
        "end": end,
        "universe_mode": universe_mode,
        "period": period,
        "layer": layer,
        "field": field,
        "status": status,
        "progress": "完成",
        "done": count,
        "total": count,
        "rows": clean_rows,
        "row_count": count,
        "created_at": now,
        "updated_at": now,
    }
    return await job_store.insert_factor_eval(doc)


async def get_factor_eval(eval_id: str) -> Optional[Dict[str, Any]]:
    try:
        doc = await job_store.get_factor_eval(eval_id)
    except Exception as e:  # noqa: BLE001
        logger.debug("读取因子评估 %s 失败: %s", eval_id, e)
        return None
    return _jsonable(doc) if doc else None


async def list_factor_evals(limit: int = 30) -> List[Dict[str, Any]]:
    try:
        docs = await job_store.list_factor_evals(limit)
    except Exception as e:  # noqa: BLE001
        logger.debug("list_factor_evals 读取失败: %s", e)
        return []
    rows: List[Dict[str, Any]] = []
    for doc in docs:
        preview = doc.get("rows") or []
        if isinstance(preview, list):
            preview = preview[:5]
        rows.append(
            _jsonable(
                {
                    "id": doc.get("id"),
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
