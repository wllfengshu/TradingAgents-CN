"""调度日志预览：按 mtime 取最新，不把旧 traceback 顶在末尾。"""

from __future__ import annotations

from pathlib import Path

from web.backend.routers import jobs as jobs_router


def test_tail_logs_prefers_pipeline_over_fresher_web_backend(tmp_path, monkeypatch):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    old = log_dir / "nightly_scheduler.log"
    # 2026-12-10 起 nightly_pipeline 日志按天分文件夹存放
    # （见 zstock/common/logging_setup.py::default_log_path）。
    nightly_subdir = log_dir / "nightly_pipeline"
    nightly_subdir.mkdir()
    new = nightly_subdir / "2026-12-09.log"
    web_dir = log_dir / "web_backend"
    web_dir.mkdir()
    web = web_dir / "2026-12-09.log"
    old.write_text("OLD line 1\nmongo.test boom\nOLD end\n", encoding="utf-8")
    new.write_text("NEW start\n每晚流水线开始\nNEW end\n", encoding="utf-8")
    web.write_text(
        "2026-12-09 15:54:03 ERROR capital_flow 批量落库失败: different loop\n",
        encoding="utf-8",
    )
    import os
    import time

    now = time.time()
    os.utime(old, (now - 200, now - 200))
    os.utime(new, (now - 50, now - 50))
    # web_backend 被任意请求刷 mtime，但仍应让位给 nightly_pipeline_*
    os.utime(web, (now, now))

    monkeypatch.setattr(jobs_router, "NIGHTLY_LOG_DIRS", [log_dir, Path("/nope")])
    lines = jobs_router._tail_logs(40)
    text = "\n".join(lines)
    # 2026-12-11 修复：按天分文件夹后，文件名本身就是日期（比如
    # "2026-12-09.log"），不再带 "nightly_pipeline_" 前缀——这里之前断言的
    # 还是旧的平铺文件名前缀，这条测试从写完就没真的跑过验证过
    # （test/web 下的测试需要 fastapi，只在 .venv 里才能跑），直到现在才
    # 发现断言本身已经和 2026-12-10 的改动不匹配。
    assert lines[0].startswith("── 2026-12-09.log")
    assert "NEW start" in text
    assert "different loop" not in text


def test_trading_log_tail_only_shows_last_run(tmp_path, monkeypatch):
    """同一天多次运行追加进同一文件，预览只显示最近一次，不混入旧错误。

    真实场景：14:00 桥没开刷了 WinError 10061，17:04 重跑桥连上了、任务
    成功。页面若直接 tail n 行，会把 14:00 的旧错误一起显示，让人误以为
    刚跑的任务也失败了。
    """
    log_dir = tmp_path / "logs"
    (log_dir / "trading_noon").mkdir(parents=True)
    log = log_dir / "trading_noon" / "2026-12-16.log"
    log.write_text(
        "==================== trading_noon 启动 2026-12-16 14:00:02 pid=100 ====================\n"
        "2026-12-16 14:00:02 ERROR QMT 桥连接失败 WinError 10061\n"
        "Traceback (most recent call last):\n"
        "QMTConnectionError: QMT 桥不可用\n"
        "==================== trading_noon 启动 2026-12-16 17:04:06 pid=200 ====================\n"
        "2026-12-16 17:04:06 INFO 已连接 QMT 桥\n"
        "2026-12-16 17:04:06 INFO 午盘任务执行结束 status=ok\n",
        encoding="utf-8",
    )
    # _tail_trading_logs 内部是 from zstock.common.logging_setup import logs_dir
    import zstock.common.logging_setup as logging_setup

    monkeypatch.setattr(logging_setup, "logs_dir", lambda: log_dir)
    lines = jobs_router._tail_trading_logs("trading_noon", 100)
    text = "\n".join(lines)
    assert "17:04:06" in text
    assert "已连接 QMT 桥" in text
    assert "WinError 10061" not in text
    assert "QMTConnectionError" not in text
    # 只有最后一条启动分隔线
    assert sum(jobs_router._is_run_banner(l) for l in lines) == 1
