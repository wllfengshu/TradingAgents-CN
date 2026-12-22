"""后台任务业务结果 → Job 状态的统一收口（job_store / manual_task 共用）。"""
from __future__ import annotations

from typing import Any, Optional, Tuple

# 业务层显式失败
FAIL_STATUSES = frozenset({"error", "failed", "unresolved"})
# 未完成但可重试（message 带原因，调度/UI 可见黄标文案）
PARTIAL_STATUSES = frozenset({"partial"})
# 执行体「可接受」的 status 白名单：拼错或新增未知状态一律按异常失败处理，
# 不能再像黑名单那样把结构异常的结果静默记成成功。
OK_STATUSES = frozenset({"ok", "no_orders", "partial", "skipped", "success"})


def _status_of(result: dict) -> str:
    return str(result.get("status") or "").strip().lower()


def is_ok_status(status: Any) -> bool:
    """status 是否属于白名单里的成功/可接受状态（空/未知均 False）。"""
    return str(status or "").strip().lower() in OK_STATUSES


def interpret_job_result(result: Any) -> Tuple[str, str]:
    """返回 (job_status, message)，job_status 为 ok | error。

    - dict 且 ok is False → error
    - dict 且 status 在 FAIL_STATUSES → error
    - dict 且 status in PARTIAL_STATUSES → ok（message 取 error/message，表示未完全落地）
    - 其它通用任务结果（无 status，或非任务脚本的任意 payload）→ ok
    """
    if not isinstance(result, dict):
        return "ok", "完成"
    if result.get("ok") is False:
        msg = str(
            result.get("error") or result.get("message") or "任务执行失败"
        )
        return "error", msg[:240]
    st = _status_of(result)
    if st in FAIL_STATUSES:
        msg = str(
            result.get("error") or result.get("message") or f"任务执行失败 status={st}"
        )
        return "error", msg[:240]
    if st in PARTIAL_STATUSES:
        msg = str(
            result.get("error") or result.get("message") or "部分完成，下一拍将继续"
        )
        return "ok", msg[:240]
    return "ok", str(result.get("message") or "完成")[:240]


def scheduler_execution_ok(result: Any) -> bool:
    """调度器收口（白名单）：只有在 OK_STATUSES 里的执行体结果才算成功。

    partial 仍算成功（盘中任务下一拍继续），但 14:55 最后一拍的 partial 由
    intraday_0930 在汇总阶段先抬成 error，不会走到这里被当成成功。
    """
    if not isinstance(result, dict):
        return False
    if result.get("ok") is False:
        return False
    st = _status_of(result)
    return bool(st) and st in OK_STATUSES


def manual_task_ok(detail: dict) -> bool:
    """手动任务是否记为成功（与 scheduler_execution_ok 白名单口径对齐）。"""
    if not isinstance(detail, dict):
        return False
    if detail.get("ok") is False:
        return False
    st = _status_of(detail)
    if st:
        return st in OK_STATUSES
    # 夜跑等执行体用 {"ok": True, "start": ...} 收口，没有 status 字段。
    return detail.get("ok") is True

