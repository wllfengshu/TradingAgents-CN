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
    web = log_dir / "web_backend.log"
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
