"""监控层：AI 触发与企微消息。"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from web.backend.job_store import job_store
from zstock.monitor_management.event_log import list_events

router = APIRouter(prefix="/api/monitor", tags=["monitor"])
logger = logging.getLogger(__name__)

_SOURCE_LABEL = {
    "premarket_review": "盘前体检",
    "alert": "实时告警",
    "ai": "AI",
    "wecom": "企微",
}


def _load_env() -> None:
    try:
        from zstock.common.utils.db_utils import _load_project_env

        _load_project_env()
    except Exception as e:
        logger.debug("加载项目环境变量失败，继续按现有环境执行: %s", e)


def _local_day(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%Y-%m-%d")
    except Exception:
        return (ts or "")[:10]


def _counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    c: Counter[str] = Counter()
    for row in rows:
        c[f"{row.get('kind')}:{row.get('status')}"] += 1
    return {
        "ai_ok": c.get("ai:ok", 0),
        "ai_error": c.get("ai:error", 0),
        "ai_skipped": c.get("ai:skipped", 0),
        "wecom_ok": c.get("wecom:ok", 0),
        "wecom_error": c.get("wecom:error", 0),
        "wecom_skipped": c.get("wecom:skipped", 0),
    }


def _daily(rows: List[Dict[str, Any]], days: int = 14) -> List[Dict[str, Any]]:
    today = datetime.now(timezone(timedelta(hours=8))).date()
    buckets = {
        (today - timedelta(days=i)).isoformat(): {"date": (today - timedelta(days=i)).isoformat(), "ai": 0, "wecom": 0}
        for i in range(days - 1, -1, -1)
    }
    for row in rows:
        day = _local_day(str(row.get("created_at") or ""))
        slot = buckets.get(day)
        if not slot:
            continue
        kind = row.get("kind")
        if kind in ("ai", "wecom"):
            slot[kind] += 1
    return list(buckets.values())


def _scheduler_status() -> Dict[str, Any]:
    try:
        from web.backend.job_scripts import premarket_scheduler as scheduler

        info = scheduler.status()
        return {
            "enabled": info.get("enabled"),
            "schedule": info.get("schedule") or info.get("time"),
            "next_run": info.get("next_run"),
            "last_run": info.get("last_run"),
            "last_status": info.get("last_status"),
            "last_message": info.get("last_message"),
            "running": info.get("running"),
        }
    except Exception as e:
        return {"error": str(e)}


@router.get("/overview")
async def overview() -> Dict[str, Any]:
    _load_env()
    rows = list_events(limit=500)
    return {
        "llm_configured": bool(os.environ.get("DASHSCOPE_API_KEY", "").strip()),
        "wecom_configured": bool(os.environ.get("WECOM_WEBHOOK_URL", "").strip()),
        "llm_model": os.environ.get("DASHSCOPE_MODEL", "qwen-max").strip() or "qwen-max",
        "scheduler": _scheduler_status(),
        "counts": _counts(rows),
        "daily": _daily(rows),
        "latest_ai": next((r for r in rows if r.get("kind") == "ai"), None),
        "latest_wecom": next((r for r in rows if r.get("kind") == "wecom"), None),
        "source_labels": _SOURCE_LABEL,
    }


@router.get("/events")
async def events(kind: Optional[str] = None, limit: int = 200) -> Dict[str, Any]:
    if kind not in (None, "", "ai", "wecom"):
        kind = None
    rows = list_events(kind=kind or None, limit=limit)
    return {"items": rows, "source_labels": _SOURCE_LABEL}


class ScriptRun(BaseModel):
    script: str  # premarket_review | premarket_scheduler
    action: str  # run | no_push | no_llm | enable | disable


def review_flags(action: str) -> tuple[bool, bool, str]:
    """premarket_review 的三种试跑，对应脚本的默认 / --no-push / --no-llm。"""
    if action == "run":
        return True, True, "试跑 premarket_review（AI + 按阈值发企微）"
    if action == "no_push":
        return True, False, "试跑 premarket_review --no-push"
    if action == "no_llm":
        return False, False, "试跑 premarket_review --no-llm"
    raise ValueError(f"未知 premarket_review action: {action}")


@router.post("/run")
async def run_script(body: ScriptRun) -> Dict[str, Any]:
    """试跑 monitor_management/script 里的脚本。重任务进 job_store，不堵主循环。"""
    script = body.script.strip()
    action = body.action.strip()
    _load_env()

    if script == "premarket_scheduler" and action in ("enable", "disable"):
        from web.backend.job_scripts import premarket_scheduler as scheduler

        info = scheduler.set_enabled(action == "enable")
        return {"accepted": True, "message": "已启用" if action == "enable" else "已禁用", **info}

    if script == "premarket_scheduler" and action == "run":
        from web.backend.job_scripts import premarket_scheduler as scheduler

        # 与 routers/jobs.py 三条立即跑一致：提交前占位，覆盖 job_store 排队窗口
        if not scheduler.claim():
            return {**scheduler.status(), "accepted": False, "message": "盘前调度已在执行中"}

        async def _sched(job):
            job_store.log(job.id, "premarket_scheduler 开始")
            await scheduler._execute(claimed=True)
            job_store.log(job.id, f"结束 {scheduler.last_status} {scheduler.last_message}")
            if scheduler.last_status != "ok":
                raise RuntimeError(scheduler.last_message or "盘前调度失败")
            return {
                "last_status": scheduler.last_status,
                "last_message": scheduler.last_message,
                "log_file": scheduler.last_log_file,
            }

        try:
            job = await job_store.run(
                "monitor:premarket_scheduler",
                _sched,
                message="试跑 premarket_scheduler",
                isolated=True,
                params={"script": script, "action": action},
                on_finally=lambda _job: scheduler.release_claim(),
            )
        except Exception:
            scheduler.release_claim()
            raise
        return {"accepted": True, "job_id": job.id, "status": job.status, "message": "已提交调度试跑"}

    if script == "premarket_review":
        try:
            use_llm, push, message = review_flags(action)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e

        async def _review(job):
            from web.backend.action_log import action_log
            from zstock.common.job_context import StepFailures
            from zstock.monitor_management.script.premarket_review import run

            # 与执行体 premarket_review.py 的 setup_logging 同名，落到同一份
            # logs/premarket_review/<日期>.log；调度器脚本另用 premarket_0800/。
            # 走统一 action_log 设置 active script，避免串进其它任务日志文件。
            with action_log("premarket_review", "盘前体检试跑 premarket_review") as log_path:
                job_store.log(job.id, f"日志文件: {log_path}")
                job_store.log(job.id, message)
                result = await asyncio.to_thread(run, use_llm=use_llm, push=push)
                analysis = result.get("analysis") or {}
                failed_steps = result.get("failed_steps") or []
                status = str(result.get("status") or "").strip().lower()
                out = {
                    "risk_level": analysis.get("risk_level"),
                    "pushed": result.get("pushed"),
                    "llm_skipped": result.get("llm_skipped"),
                    "push_skip_reason": result.get("push_skip_reason"),
                    "log_file": str(log_path),
                }
                # premarket_review 已有统一失败收口：任一步失败都返回 status=error +
                # failed_steps。这里必须原样透传，否则 job_store 会因为缺 status 字段
                # 把失败的试跑记成 ok（与四个定时任务的收口原则不一致）。
                if result.get("ok") is False or status in ("error", "failed", "unresolved") or failed_steps:
                    detail = StepFailures.format_detail(failed_steps) or str(
                        result.get("error") or result.get("message") or "盘前体检失败"
                    )
                    job_store.log(job.id, f"结束失败：{detail}")
                    logger.error("盘前体检试跑失败：%s", detail)
                    out.update({"status": "error", "error": detail[:400], "failed_steps": failed_steps})
                    return out
                job_store.log(
                    job.id,
                    f"结束 risk_level={analysis.get('risk_level')} pushed={result.get('pushed')} "
                    f"llm_skipped={result.get('llm_skipped')}",
                )
                return out

        job = await job_store.run(
            "monitor:premarket_review",
            _review,
            message=message,
            isolated=True,
            params={"script": script, "action": action, "use_llm": use_llm, "push": push},
        )
        return {"accepted": True, "job_id": job.id, "status": job.status, "message": "已提交体检试跑"}

    raise HTTPException(400, f"未知脚本: {script}")
