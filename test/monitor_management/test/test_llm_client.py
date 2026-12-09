"""llm_client：没 key、HTTP 失败、返回不是合法 JSON，都应该抛 LLMUnavailable
而不是让调用方崩溃；正常路径应该解析出固定结构。"""

from __future__ import annotations

import json
import types

import pytest

from zstock.monitor_management import llm_client


def _fake_response(status_code=200, content="", json_error=False):
    resp = types.SimpleNamespace()
    resp.status_code = status_code
    resp.text = content

    def _json():
        if json_error:
            raise ValueError("not json")
        return json.loads(content) if content else {}

    resp.json = _json
    return resp


def _chat_completion_payload(content: str) -> str:
    return json.dumps({"choices": [{"message": {"content": content}}]}, ensure_ascii=False)


def test_analyze_raises_without_api_key(monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    with pytest.raises(llm_client.LLMUnavailable):
        llm_client.analyze("随便一段 prompt")


def test_analyze_raises_on_http_error(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    import requests

    monkeypatch.setattr(
        requests, "post", lambda *a, **k: _fake_response(status_code=500, content="boom")
    )
    with pytest.raises(llm_client.LLMUnavailable, match="HTTP 500"):
        llm_client.analyze("prompt")


def test_analyze_raises_on_network_error(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    import requests

    def _raise(*a, **k):
        raise ConnectionError("no network")

    monkeypatch.setattr(requests, "post", _raise)
    with pytest.raises(llm_client.LLMUnavailable, match="调用 LLM 失败"):
        llm_client.analyze("prompt")


def test_analyze_raises_on_malformed_json(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    import requests

    body = _chat_completion_payload("这不是 JSON，模型没听话")
    monkeypatch.setattr(requests, "post", lambda *a, **k: _fake_response(content=body))
    with pytest.raises(llm_client.LLMUnavailable, match="没有返回合法 JSON"):
        llm_client.analyze("prompt")


def test_analyze_raises_on_invalid_risk_level(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    import requests

    inner = json.dumps({"risk_level": "catastrophic", "summary": "x"}, ensure_ascii=False)
    body = _chat_completion_payload(inner)
    monkeypatch.setattr(requests, "post", lambda *a, **k: _fake_response(content=body))
    with pytest.raises(llm_client.LLMUnavailable, match="risk_level 不合法"):
        llm_client.analyze("prompt")


def test_analyze_happy_path(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    import requests

    inner = json.dumps(
        {
            "risk_level": "medium",
            "summary": "调仓目标是5天前的旧数据",
            "issues": ["影子账过期"],
            "recommendation": "先确认夜跑是否正常再开盘",
        },
        ensure_ascii=False,
    )
    body = _chat_completion_payload(inner)
    captured = {}

    def _post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = json
        return _fake_response(content=body)

    monkeypatch.setattr(requests, "post", _post)
    result = llm_client.analyze("prompt text")
    assert result["risk_level"] == "medium"
    assert result["issues"] == ["影子账过期"]
    assert captured["url"].endswith("/chat/completions")
    assert captured["body"]["messages"][1]["content"] == "prompt text"
    # 2026-12-09 实测过 max_tokens=1500 在真实输入下会把模型输出截断成非法
    # JSON（issues 数组写到一半被切掉），调大过一次，这里锁住别再调小回去。
    assert captured["body"]["max_tokens"] >= 4000


def test_analyze_handles_json_wrapped_in_code_fence(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    import requests

    inner = '```json\n{"risk_level": "none", "summary": "一切正常"}\n```'
    body = _chat_completion_payload(inner)
    monkeypatch.setattr(requests, "post", lambda *a, **k: _fake_response(content=body))
    result = llm_client.analyze("prompt")
    assert result["risk_level"] == "none"
    assert result["summary"] == "一切正常"


def test_dashscope_config_reads_base_url_and_model(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-key")
    monkeypatch.setenv("DASHSCOPE_URL", "https://example.com/v1/")
    monkeypatch.setenv("DASHSCOPE_MODEL", "my-model")
    cfg = llm_client._dashscope_config()
    assert cfg["base_url"] == "https://example.com/v1"
    assert cfg["model"] == "my-model"
