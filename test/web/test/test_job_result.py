"""web.backend.job_result 统一收口语义。"""
from web.backend.job_result import (
    interpret_job_result,
    is_ok_status,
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


def test_scheduler_execution_ok_is_whitelist_not_blacklist():
    """白名单口径：status 缺失/拼错/未知一律不算成功（旧黑名单会误记成功）。"""
    assert scheduler_execution_ok({"status": "ok"}) is True
    assert scheduler_execution_ok({"status": "no_orders"}) is True
    assert scheduler_execution_ok({"status": "skipped"}) is True
    assert scheduler_execution_ok({"status": "success"}) is True
    assert scheduler_execution_ok({"status": "OK"}) is True
    for bad in (
        {},
        {"status": ""},
        {"status": "unknow"},
        {"status": "okay"},
        {"status": "running"},
        {"status": "unresolved"},
        {"ok": False, "status": "ok"},
        None,
        "ok",
        [],
    ):
        assert scheduler_execution_ok(bad) is False, bad


def test_manual_task_ok_aligns_with_fail_status():
    assert manual_task_ok({"status": "failed"}) is False
    assert manual_task_ok({"status": "ok"}) is True
    assert manual_task_ok({"status": "partial", "error": "x"}) is True


def test_manual_task_ok_unknown_status_and_ok_flag():
    assert manual_task_ok({"status": "bogus"}) is False
    assert manual_task_ok({"ok": True, "start": "2026-12-20"}) is True
    assert manual_task_ok({"ok": False}) is False
    assert manual_task_ok({"ok": False, "status": "ok"}) is False
    assert manual_task_ok({"status": ""}) is False
    assert manual_task_ok({}) is False
    assert manual_task_ok("not-a-dict") is False


def test_is_ok_status_whitelist():
    assert is_ok_status("ok") and is_ok_status("NO_ORDERS") and is_ok_status(" partial ")
    assert not is_ok_status("") and not is_ok_status(None) and not is_ok_status("error")

