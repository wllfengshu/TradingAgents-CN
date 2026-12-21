"""web.backend.job_result 统一收口语义。"""
from web.backend.job_result import (
    interpret_job_result,
    manual_task_ok,
    scheduler_execution_ok,
)


def test_interpret_job_result_fail_status():
    st, msg = interpret_job_result({"status": "error", "error": "boom"})
    assert st == "error" and "boom" in msg


def test_interpret_job_result_partial_ok_with_message():
    st, msg = interpret_job_result({"status": "partial", "error": "待重挂 2 笔"})
    assert st == "ok" and "待重挂" in msg


def test_scheduler_execution_ok_treats_partial_as_success():
    assert scheduler_execution_ok({"status": "partial", "error": "待重挂"}) is True
    assert scheduler_execution_ok({"status": "error", "error": "x"}) is False


def test_manual_task_ok_aligns_with_fail_status():
    assert manual_task_ok({"status": "failed"}) is False
    assert manual_task_ok({"status": "ok"}) is True
    assert manual_task_ok({"status": "partial", "error": "x"}) is True

