"""logging_setup：按天分文件夹落盘、同名同天去重不产生重复 handler。

2026-12-11：sync_ohlcv.py 之前在自己的 CLI main() 里用 stamped=False（整个
脚本一份连续日志），和 web/backend/routers/data.py 包装器统一改成默认
stamped=True 后计算出的路径不一致——如果两边路径不同，attach_file_log 的
去重判断（按完整路径匹配）就不会命中，会在同一个 job 里叠出两个
FileHandler，同一条日志被写两份。这里直接验证"同名同天调用两次 attach_
file_log，只产生一个 FileHandler"这个关键不变量，防止以后又有脚本悄悄加回
stamped=False 而破坏这个假设。
"""

from __future__ import annotations

import logging

import pytest

from zstock.common.logging_setup import (
    attach_file_log,
    default_log_path,
    reset_active_log_day,
    reset_active_log_script,
    set_active_log_day,
    set_active_log_script,
    setup_logging,
)


@pytest.fixture(autouse=True)
def _isolate_logs_dir(tmp_path, monkeypatch):
    """重定向 project_root，不碰真实项目 logs/ 目录；每个测试用例结束后
    恢复 root logger 的 handler 列表，避免互相污染。"""
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "project_root", lambda: tmp_path)
    root = logging.getLogger()
    saved = list(root.handlers)
    saved_level = root.level
    for h in list(root.handlers):
        root.removeHandler(h)
    yield tmp_path
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in saved:
        root.addHandler(h)
    root.setLevel(saved_level)


def test_default_log_path_stamped_is_per_day_folder(_isolate_logs_dir):
    path = default_log_path("demo_script")
    assert path.parent.name == "demo_script"
    assert path.name.count("-") == 2  # YYYY-MM-DD.log
    flat = default_log_path("demo_script", stamped=False)
    assert flat.name == "demo_script.log"
    assert flat.parent != path.parent


def test_attach_file_log_same_name_same_day_dedups_to_one_handler(_isolate_logs_dir):
    """2026-12-11 新增：这是防 sync_ohlcv.py 那类 bug 复发的回归测试——
    同一个脚本名、同一天，不管调用 attach_file_log 多少次，root logger 上
    只应该有一个对应的 FileHandler，不能每次调用都叠加一个。"""
    p1 = attach_file_log("demo_script")
    n1 = sum(1 for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler))
    p2 = attach_file_log("demo_script")
    n2 = sum(1 for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler))
    assert str(p1) == str(p2)
    assert n1 == 1
    assert n2 == 1


def test_setup_logging_without_stamped_false_matches_attach_file_log_path(_isolate_logs_dir):
    """模拟 web/backend/routers/data.py 的包装器先 attach_file_log("sync_
    ohlcv")，再由 sync_ohlcv.main() 自己的 setup_logging("sync_ohlcv", ...)
    （去掉 stamped=False 之后）接棒——两边必须算出完全相同的路径，且
    只产生一个 FileHandler，否则同一条日志会被写两份。"""
    from zstock.common import job_context

    token = job_context.set_current_job_id("fake-job-id")
    try:
        job_context.ensure_job_log_handler()
        p1 = attach_file_log("sync_ohlcv")
        n1 = sum(1 for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler))
        # 不传 stamped（默认 True），和 sync_ohlcv.py 修复后的调用方式一致。
        p2 = setup_logging(
            "sync_ohlcv",
            file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
            console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        )
        n2 = sum(1 for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler))
        assert str(p1) == str(p2)
        assert n1 == n2
    finally:
        job_context.reset_current_job_id(token)


def test_write_run_banner_appends_without_duplicating_on_second_attach(_isolate_logs_dir):
    """同一天反复调用 attach_file_log 不应该每次都重复写一条启动横线——
    第二次调用因为去重命中直接 return，不会走到 _write_run_banner。"""
    path = attach_file_log("demo_script")
    text1 = path.read_text(encoding="utf-8")
    assert "demo_script 启动" in text1
    attach_file_log("demo_script")
    text2 = path.read_text(encoding="utf-8")
    assert text1 == text2


def test_logs_do_not_cross_tasks_when_active_script_set(_isolate_logs_dir):
    """并发多任务时，每个任务文件只收自己的日志，不串台。

    根因场景：盘后复盘日志被盘中每分钟的 QMT 报错刷屏——所有任务的
    FileHandler 都挂在 root 上，任何 logger 的记录都会写进每个文件。
    """
    morning = attach_file_log("morning_task")
    postmarket = attach_file_log("postmarket_task")

    root = logging.getLogger()
    token = set_active_log_script("morning_task")
    try:
        root.info("MORNING_ONLY_LINE")
    finally:
        reset_active_log_script(token)

    token2 = set_active_log_script("postmarket_task")
    try:
        root.info("POSTMARKET_ONLY_LINE")
    finally:
        reset_active_log_script(token2)

    morning_text = morning.read_text(encoding="utf-8")
    postmarket_text = postmarket.read_text(encoding="utf-8")
    assert "MORNING_ONLY_LINE" in morning_text
    assert "MORNING_ONLY_LINE" not in postmarket_text
    assert "POSTMARKET_ONLY_LINE" in postmarket_text
    assert "POSTMARKET_ONLY_LINE" not in morning_text


def test_logs_flow_to_all_when_no_active_script(_isolate_logs_dir):
    """未标记当前任务时（CLI 单任务）放行全部，保持单进程兼容。"""
    a = attach_file_log("script_a")
    b = attach_file_log("script_b")
    logging.getLogger().info("SHARED_LINE")
    assert "SHARED_LINE" in a.read_text(encoding="utf-8")
    assert "SHARED_LINE" in b.read_text(encoding="utf-8")


def test_untagged_thread_logs_do_not_leak_into_active_task_file(_isolate_logs_dir):
    """Web 进程里某任务执行期间，主循环/其它线程（未设置归属标记）的日志
    不能漏进正在写入的任务日志文件。"""
    import threading

    a = attach_file_log("script_a")
    b = attach_file_log("script_b")
    token = set_active_log_script("script_a")
    try:
        logging.getLogger().info("OWN_TASK_LINE")
        t = threading.Thread(
            target=lambda: logging.getLogger().info("OTHER_THREAD_LINE")
        )
        t.start()
        t.join()
    finally:
        reset_active_log_script(token)

    a_text = a.read_text(encoding="utf-8")
    b_text = b.read_text(encoding="utf-8")
    assert "OWN_TASK_LINE" in a_text
    assert "OTHER_THREAD_LINE" not in a_text
    assert "OTHER_THREAD_LINE" not in b_text


def test_active_log_day_names_file_by_trade_date(_isolate_logs_dir):
    """补跑历史交易日时，日志文件名按交易日而非运行当天，且 reset 后恢复。"""
    today_path = default_log_path("trading_intraday")
    token = set_active_log_day("2026-12-18")
    try:
        historical = default_log_path("trading_intraday")
        attached = attach_file_log("trading_intraday")
        assert historical.parent.name == "trading_intraday"
        assert historical.name == "2026-12-18.log"
        assert str(attached) == str(historical)
        # 内层 CLI 自己再调 setup_logging 时也算到同一天、去重命中同一个 handler。
        # 必须在 job 上下文里，否则 setup_logging 会拆掉 root 上已有 handler。
        from zstock.common import job_context

        jt = job_context.set_current_job_id("fake-job-id")
        try:
            n1 = sum(1 for h in logging.getLogger().handlers
                     if isinstance(h, logging.FileHandler))
            setup_logging("trading_intraday", stamped=True)
            n2 = sum(1 for h in logging.getLogger().handlers
                     if isinstance(h, logging.FileHandler))
            assert n1 == n2
        finally:
            job_context.reset_current_job_id(jt)
    finally:
        reset_active_log_day(token)
    assert default_log_path("trading_intraday") == today_path


def test_no_warning_level_only_info_and_error(_isolate_logs_dir):
    """系统不要 WARNING 级别：第三方库或遗留代码的 warning 一律升级为 ERROR。"""
    path = attach_file_log("no_warning_policy")
    log = logging.getLogger("third_party_demo")
    log.info("NORMAL_LINE")
    log.warning("UPGRADED_LINE")
    log.log(logging.WARN, "UPGRADED_LOG_LINE")
    for h in logging.getLogger().handlers:
        h.flush()
    text = path.read_text(encoding="utf-8")
    assert "INFO     third_party_demo: NORMAL_LINE" in text
    assert "ERROR    third_party_demo: UPGRADED_LINE" in text
    assert "ERROR    third_party_demo: UPGRADED_LOG_LINE" in text
    assert "WARNING" not in text


def test_output_dir_under_isolated_project_root(_isolate_logs_dir):
    """所有层的产物目录都从 output_dir() 派生，随 project_root 一起隔离。"""
    from zstock.common.logging_setup import output_dir

    assert output_dir() == _isolate_logs_dir / "output"
    assert output_dir("premarket") == _isolate_logs_dir / "output" / "premarket"
    assert (output_dir("premarket") / "scheduler_state.json").parent.is_dir()


def test_day_rolling_handler_switches_when_active_day_changes(_isolate_logs_dir):
    """常驻 Web 进程跨午夜必须切到新日期文件，而不是继续写昨天的文件。"""
    p1 = setup_logging("web_backend", console=False)
    assert p1.parent.name == "web_backend" and p1.name.endswith(".log")
    handlers = [h for h in logging.getLogger().handlers
                if isinstance(h, logging.FileHandler)]
    assert len(handlers) == 1
    assert hasattr(handlers[0], "_current_day")

    logging.getLogger("web_backend_day_roll").info("DAY_ONE")
    handlers[0].flush()

    token = set_active_log_day("2020-01-02")
    try:
        logging.getLogger("web_backend_day_roll").info("DAY_TWO")
        handlers[0].flush()
    finally:
        reset_active_log_day(token)

    p2 = logging.getLogger().handlers[0].baseFilename
    from pathlib import Path
    assert Path(p2).name == "2020-01-02.log"
    assert "DAY_ONE" in p1.read_text(encoding="utf-8")
    assert "DAY_TWO" not in p1.read_text(encoding="utf-8")
    assert "DAY_TWO" in Path(p2).read_text(encoding="utf-8")
