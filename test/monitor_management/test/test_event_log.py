"""监控事件日志：AI / 企微落盘、脱敏、按类型读取。"""

from __future__ import annotations

from zstock.monitor_management import event_log
from zstock.monitor_management.llm_client import LLMUnavailable, analyze


def test_record_and_list_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    event_log.record_event("ai", "ok", "none · 正常", source="premarket_review", detail={"model": "qwen"})
    event_log.record_event(
        "wecom",
        "skipped",
        "未配置",
        detail={"error": "webhook key=secret-value"},
    )
    rows = event_log.list_events(limit=10)
    assert [r["kind"] for r in rows] == ["wecom", "ai"]
    assert "secret-value" not in rows[0]["detail"]["error"]
    assert "***" in rows[0]["detail"]["error"]
    assert event_log.list_events(kind="ai")[0]["source"] == "premarket_review"


def test_analyze_without_key_records_skipped(tmp_path, monkeypatch):
    monkeypatch.setenv("MONITOR_EVENTS_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    try:
        analyze("盘前 prompt")
    except LLMUnavailable:
        pass
    else:
        raise AssertionError("未配置 key 应抛 LLMUnavailable")
    rows = event_log.list_events(kind="ai")
    assert rows[0]["status"] == "skipped"
    assert "DASHSCOPE_API_KEY" in rows[0]["summary"]
