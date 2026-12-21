"""后台任务业务结果 → Job 状态的统一收口（job_store / manual_task 共用）。"""
from __future__ import annotations

from typing import Any, Optional, Tuple

# 业务层显式失败
FAIL_STATUSES = frozenset({"error", "failed", "unresolved"})
# 未完成但可重试：Job 记 ok，message 带原因，便于调度/UI 看见黄标文案
PARTIAL_STATUSES = frozenset({"partial"})


def interpret_job_result(result: Any) -> Tuple[str, str]:
    """返回 (job_status, message)，job_status 为 ok | error。

    - dict 且 ok is False → error
    - dict 且 status 在 FAIL_STATUSES → error
    - dict 且 status 在 PARTIAL_STATUSES → ok（message 取 error/message，表示未完全落地）
    - 其它 → ok
    """
    if not isinstance(result, dict):
        return "ok", "完成"
    if result.get("ok") is False:
        msg = str(
            result.get("error") or result.get("message") or "任务执行失败"
        )
        return "error", msg[:240]
    st = str(result.get("status") or "").strip().lower()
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
    """调度器收口：除显式失败外都算成功（含 partial=等下一拍）。"""
    if not isinstance(result, dict):
        return True
    if result.get("ok") is False:
        return False
    st = str(result.get("status") or "").strip().lower()
    return st not in FAIL_STATUSES


def manual_task_ok(detail: dict) -> bool:
    """手动任务是否记为成功（与 interpret_job_result 语义对齐）。"""
    if detail.get("ok") is False:
        return False
    st = str(detail.get("status") or "").strip().lower()
    if st in FAIL_STATUSES:
        return False
    return True

