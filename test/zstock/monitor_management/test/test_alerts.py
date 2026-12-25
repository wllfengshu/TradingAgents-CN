"""alerts：一次任务内的多条异常合并成一条企微消息，测试环境不真发。"""

from __future__ import annotations

import pytest

from zstock.monitor_management import alerts


@pytest.mark.asyncio
async def test_alert_session_buffers_then_flushes_one(monkeypatch):
    sent = []

    async def _fake_send(content):
        sent.append(content)
        return True

    monkeypatch.setattr(alerts, "_send", _fake_send)
    async with alerts.alert_session("9:25早盘任务 (morning)"):
        assert await alerts.send_alert_async("### 🚨 执行层异常\n- A") is False
        assert await alerts.send_alert_async("### 🚨 执行层异常\n- A") is False
        assert await alerts.send_alert_async("### 🚨 执行层异常\n- B") is False
        assert await alerts.flush_current() is True
    # 显式 flush 后 session 的兜底 flush 拿到空缓冲，不会再多发一条
    assert len(sent) == 1
    assert "任务异常汇总（2 条）" in sent[0]
    assert "9:25早盘任务 (morning)" in sent[0]
    assert sent[0].count("- A") == 1
    assert "- B" in sent[0]


@pytest.mark.asyncio
async def test_alert_session_auto_flush_without_explicit(monkeypatch):
    sent = []

    async def _fake_send(content):
        sent.append(content)
        return True

    monkeypatch.setattr(alerts, "_send", _fake_send)
    async with alerts.alert_session("盘后复盘 (postmarket)"):
        await alerts.send_alert_async("告警1")
        await alerts.send_alert_async("告警2")
    assert len(sent) == 1
    assert "任务异常汇总（2 条）" in sent[0]


@pytest.mark.asyncio
async def test_send_outside_session_sends_immediately(monkeypatch):
    sent = []

    async def _fake_send(content):
        sent.append(content)
        return True

    monkeypatch.setattr(alerts, "_send", _fake_send)
    assert await alerts.send_alert_async("独立告警") is True
    assert sent == ["独立告警"]


def test_merge_truncates_to_single_message():
    items = [f"告警内容{i} " * 300 for i in range(10)]
    text = alerts._merge("任务X", items)
    assert len(text.encode("utf-8")) <= alerts._MAX_MERGE_BYTES
    assert "另有" in text
    assert "已省略" in text


def test_merge_dedup_keeps_order():
    text = alerts._merge("任务X", ["B", "A", "B", "C"])
    assert "（3 条）" in text
    assert text.index("B") < text.index("A") < text.index("C")


@pytest.mark.asyncio
async def test_pytest_env_never_really_sends(monkeypatch):
    import zstock.monitor_management.wecom_sender as wecom_sender

    def _boom(content):
        raise AssertionError("测试环境不应真发企微")

    monkeypatch.setattr(wecom_sender, "send_markdown", _boom)
    assert await alerts._send("告警") is False
