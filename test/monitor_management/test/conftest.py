"""监控单测不要把假的 AI / 企微事件写进 logs/monitor_events.jsonl。"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_monitor_events(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_EVENTS_PATH", str(tmp_path / "monitor_events.jsonl"))
    # 93000 熔断标记也要隔离，别把假的 webhook 失效状态写进生产目录
    monkeypatch.setenv("WECOM_STATE_DIR", str(tmp_path / "wecom_state"))
