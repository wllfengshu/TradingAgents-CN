"""zstock.common.job_context：任务上下文 hook 与四个定时任务共用失败收口。"""
from __future__ import annotations

import logging

import pytest

from zstock.common import job_context as jc


@pytest.fixture
def clean_hooks(monkeypatch):
    """隔离注入的全局回调，避免污染同进程其它用例。"""
    monkeypatch.setattr(jc, "_log_sink", None)
    monkeypatch.setattr(jc, "_abort_checker", None)
    monkeypatch.setattr(jc, "_log_handler_installer", None)
    return jc


def test_job_id_contextvar_roundtrip(clean_hooks):
    assert clean_hooks.get_current_job_id() is None
    token = clean_hooks.set_current_job_id("job-1")
    assert clean_hooks.get_current_job_id() == "job-1"
    clean_hooks.reset_current_job_id(token)
    assert clean_hooks.get_current_job_id() is None


def test_bind_job_hooks_and_ensure_log_handler(clean_hooks):
    lines = []
    installed = []
    clean_hooks.bind_job_hooks(
        log_sink=lambda jid, line: lines.append((jid, line)),
        abort_checker=lambda: True,
        log_handler_installer=lambda: installed.append(1),
    )
    clean_hooks.ensure_job_log_handler()
    assert installed == [1]
    assert clean_hooks.is_aborted() is True
    with pytest.raises(RuntimeError, match="已手动终止"):
        clean_hooks.check_job_aborted()

    token = clean_hooks.set_current_job_id("job-2")
    try:
        handler = clean_hooks.JobLogHandler()
        handler.emit(logging.LogRecord("x", logging.INFO, __file__, 1, "hello", (), None))
        assert lines == [("job-2", "hello")]
    finally:
        clean_hooks.reset_current_job_id(token)

    # 无当前任务 / sink 抛异常时静默
    lines.clear()
    clean_hooks.JobLogHandler().emit(
        logging.LogRecord("x", logging.INFO, __file__, 1, "ignored", (), None)
    )
    assert lines == []

    def _boom(jid, line):
        raise OSError("sink down")

    clean_hooks.bind_job_hooks(
        log_sink=_boom, abort_checker=lambda: (_ for _ in ()).throw(OSError("check down")),
        log_handler_installer=lambda: None,
    )
    token = clean_hooks.set_current_job_id("job-3")
    try:
        clean_hooks.JobLogHandler().emit(
            logging.LogRecord("x", logging.INFO, __file__, 1, "safe", (), None)
        )
    finally:
        clean_hooks.reset_current_job_id(token)
    assert clean_hooks.is_aborted() is False
    clean_hooks.check_job_aborted()


def test_ensure_job_log_handler_noop_without_web(clean_hooks):
    clean_hooks.ensure_job_log_handler()
    assert clean_hooks.is_aborted() is False
    clean_hooks.check_job_aborted()


def test_job_step_error_carries_step_and_name():
    err = jc.JobStepError("第一步", "收集数据", "快照缺失")
    assert isinstance(err, RuntimeError)
    assert str(err) == "快照缺失"
    assert (err.step, err.name) == ("第一步", "收集数据")


def test_step_failures_add_extend_and_finalize():
    f = jc.StepFailures()
    assert f.has_failures is False
    assert f.detail() == "" and f.summary() == ""
    assert f.report_lines([]) == []
    assert f.format_detail(None) == ""
    assert f.report_lines(None) == []

    log = logging.getLogger("ut.step_failures")
    f.add("第一步", "采集", " 桥\n不可用 ", logger_obj=log)
    f.add("第三步", "AI 分析", None, log=False)
    f.extend([
        {"step": "第四步", "name": "推送", "reason": 403},
        "not-a-dict",
        {"step": "", "name": "", "reason": "裸原因"},
    ])
    assert f.has_failures is True
    assert len(f.items) == 4
    assert f.items[0]["reason"] == "桥 不可用"
    assert "第一步 采集：桥 不可用" in f.detail()
    assert f.summary() == f.detail().split("：", 1)[1]
    lines = f.report_lines(f.items)
    assert lines[0] == "" and lines[1] == "## 失败步骤（4 步）"
    assert "- 第一步 采集：桥 不可用" in lines
    assert "- 裸原因" in lines

    result = f.finalize({"status": "ok", "message": "报告已生成"})
    assert result["status"] == "error"
    assert result["error"] == f.detail()
    assert result["message"] == f"报告已生成；{f.detail()}"
    assert result["failed_steps"] == f.items
    assert result["failed_steps"] is not f.items


def test_step_failures_finalize_without_failures():
    f = jc.StepFailures()
    result = f.finalize({"message": "完成"})
    assert result == {"failed_steps": [], "status": "ok", "message": "完成"}


def test_step_failures_from_strings_and_long_reason():
    f = jc.StepFailures()
    f.from_strings("执行", ["ohlcv: 批次 3 失败", "纯文本原因", "   ", "x" * 400])
    assert f.items[0] == {"step": "执行", "name": "ohlcv", "reason": "批次 3 失败"}
    assert f.items[1] == {"step": "", "name": "执行", "reason": "纯文本原因"}
    assert len(f.items[2]["reason"]) == 300
    assert len(f.items) == 3

    g = jc.StepFailures()
    g.from_strings("", ["裸异常"])
    assert g.items == [{"step": "", "name": "执行失败", "reason": "裸异常"}]


def test_cn_step_and_step_log_convention(caplog):
    """四个定时任务共用的中文步号与「开始/结束」日志规范。"""
    import logging

    assert [jc.cn_step(i) for i in range(1, 13)] == [
        "第一步", "第二步", "第三步", "第四步", "第五步", "第六步",
        "第七步", "第八步", "第九步", "第十步", "第十一步", "第十二步",
    ]
    assert jc.cn_step("第三步") == "第三步"

    with caplog.at_level(logging.INFO):
        jc.log_step(1, "启动 stockdb 本地服务", {"ok": True})
        jc.step_start(2, "更新 stockdb 本地行情")
        jc.step_end(2, payload={"ok": True, "skipped": True})

    text = caplog.text
    assert "----- 第一步开始：启动 stockdb 本地服务" in text
    assert '"ok": true' in text
    assert "----- 第一步结束：" in text
    assert "----- 第二步开始：更新 stockdb 本地行情" in text
    assert "----- 第二步结束：" in text
    assert text.index("第一步开始") < text.index("第一步结束") < text.index("第二步开始")
