"""wecom_sender：没配 URL / HTTP 失败 / errcode!=0 都要抛 WeComUnavailable；
长内容要按字节数分片，不能把一个多字节中文字符切断。"""

from __future__ import annotations

import types

import pytest

from zstock.monitor_management import wecom_sender


def _fake_response(status_code=200, errcode=0):
    resp = types.SimpleNamespace()
    resp.status_code = status_code
    resp.text = "err"
    resp.json = lambda: {"errcode": errcode, "errmsg": "ok" if errcode == 0 else "bad"}
    return resp


def test_send_markdown_raises_without_url(monkeypatch):
    monkeypatch.delenv("WECOM_WEBHOOK_URL", raising=False)
    with pytest.raises(wecom_sender.WeComUnavailable):
        wecom_sender.send_markdown("内容")


def test_send_markdown_raises_on_http_error(monkeypatch):
    monkeypatch.setenv("WECOM_WEBHOOK_URL", "https://example.com/webhook")
    import requests

    monkeypatch.setattr(requests, "post", lambda *a, **k: _fake_response(status_code=500))
    with pytest.raises(wecom_sender.WeComUnavailable, match="HTTP 500"):
        wecom_sender.send_markdown("内容")


def test_send_markdown_raises_on_wecom_errcode(monkeypatch):
    monkeypatch.setenv("WECOM_WEBHOOK_URL", "https://example.com/webhook")
    import requests

    monkeypatch.setattr(requests, "post", lambda *a, **k: _fake_response(errcode=93000))
    with pytest.raises(wecom_sender.WeComUnavailable, match="企微返回错误"):
        wecom_sender.send_markdown("内容")


def test_send_markdown_happy_path(monkeypatch):
    monkeypatch.setenv("WECOM_WEBHOOK_URL", "https://example.com/webhook")
    import requests

    captured = []

    def _post(url, json=None, timeout=None):
        captured.append((url, json))
        return _fake_response()

    monkeypatch.setattr(requests, "post", _post)
    wecom_sender.send_markdown("一段简短内容")
    assert len(captured) == 1
    url, payload = captured[0]
    assert url == "https://example.com/webhook"
    assert payload == {"msgtype": "markdown", "markdown": {"content": "一段简短内容"}}


def test_send_markdown_chunks_long_content(monkeypatch):
    monkeypatch.setenv("WECOM_WEBHOOK_URL", "https://example.com/webhook")
    import requests

    # 每行约 30 字节（中文 3 字节/字符），凑够超过 4000 字节触发分片。
    long_content = "\n".join(f"第{i}行内容测试分片逻辑是否正确工作" for i in range(300))
    captured = []

    def _post(url, json=None, timeout=None):
        captured.append(json["markdown"]["content"])
        return _fake_response()

    monkeypatch.setattr(requests, "post", _post)
    wecom_sender.send_markdown(long_content)
    assert len(captured) > 1
    for chunk in captured:
        assert len(chunk.encode("utf-8")) <= wecom_sender._MAX_BYTES


def test_split_by_bytes_does_not_cut_multibyte_char():
    text = "中" * 2000  # 每个字 3 字节，总共 6000 字节，必然要切
    chunks = wecom_sender._split_by_bytes(text, 100)
    rebuilt = "".join(chunks)
    # 重新拼起来应该和原文一致（允许分片间插入的换行，这里按行切不会丢字符）
    assert rebuilt.replace("\n", "") == text.replace("\n", "")
    for chunk in chunks:
        chunk.encode("utf-8")  # 不应该抛 UnicodeEncodeError（说明没有切断字符）


def test_day_dir_cleans_expired_date_dirs(tmp_path, monkeypatch):
    from datetime import date, timedelta

    monkeypatch.setenv("WECOM_STATE_DIR", str(tmp_path))
    today = date.today()
    old = tmp_path / (today - timedelta(days=10)).isoformat()
    old.mkdir()
    stale_file = old / "invalid.old"
    stale_file.write_text("2026-01-01", encoding="utf-8")
    keep = tmp_path / today.isoformat()
    keep.mkdir()
    # 清理过程中单个文件删除失败也不能影响当天目录返回
    path_cls = type(stale_file)
    real_unlink = path_cls.unlink
    block = {"on": True}

    def maybe_fail_unlink(self, *a, **kw):
        if block["on"] and self == stale_file:
            raise OSError("locked")
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(path_cls, "unlink", maybe_fail_unlink)
    assert wecom_sender._day_dir() == keep
    assert stale_file.exists()
    block["on"] = False
    assert wecom_sender._day_dir() == keep
    assert not old.exists()


def test_day_dir_iterdir_error_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("WECOM_STATE_DIR", str(tmp_path))
    root_iterdir = type(tmp_path).iterdir

    def broken_iterdir(self):
        if self == tmp_path:
            raise OSError("permission denied")
        return root_iterdir(self)

    monkeypatch.setattr(type(tmp_path), "iterdir", broken_iterdir)
    assert wecom_sender._day_dir().is_dir()


def test_circuit_open_and_trip_oserror_are_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("WECOM_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(wecom_sender, "_circuit_path", lambda url: (_ for _ in ()).throw(OSError("no path")))
    assert wecom_sender._circuit_open("https://example.com") is False
    wecom_sender._trip_circuit("https://example.com")  # 写失败只记 debug，不抛错


def test_send_markdown_open_circuit_skips(monkeypatch, tmp_path):
    monkeypatch.setenv("WECOM_STATE_DIR", str(tmp_path))
    url = "https://example.com/webhook"
    monkeypatch.setenv("WECOM_WEBHOOK_URL", url)
    wecom_sender._trip_circuit(url)
    with pytest.raises(wecom_sender.WeComUnavailable, match="当日熔断"):
        wecom_sender.send_markdown("内容")


def test_send_markdown_requests_import_error(monkeypatch):
    import builtins
    import sys

    monkeypatch.setenv("WECOM_WEBHOOK_URL", "https://example.com/webhook")
    real_import = builtins.__import__

    def fake_import(name, *a, **kw):
        if name == "requests":
            raise ImportError("no requests")
        return real_import(name, *a, **kw)

    monkeypatch.setitem(sys.modules, "requests", None)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(wecom_sender.WeComUnavailable, match="requests 未安装"):
        wecom_sender.send_markdown("内容")


def test_send_markdown_post_exception_redacts_key(monkeypatch):
    monkeypatch.setenv("WECOM_WEBHOOK_URL", "https://example.com/webhook?key=secret123")
    import requests

    def fail_post(*a, **kw):
        raise RuntimeError("timeout https://example.com/webhook?key=secret123")

    monkeypatch.setattr(requests, "post", fail_post)
    with pytest.raises(wecom_sender.WeComUnavailable, match="key=\\*\\*\\*") as ei:
        wecom_sender.send_markdown("内容")
    assert "secret123" not in str(ei.value)


def test_send_markdown_non_json_response(monkeypatch):
    monkeypatch.setenv("WECOM_WEBHOOK_URL", "https://example.com/webhook")
    import requests

    resp = types.SimpleNamespace(status_code=200, text="not json")
    resp.json = lambda: (_ for _ in ()).throw(ValueError("bad json"))
    monkeypatch.setattr(requests, "post", lambda *a, **kw: resp)
    with pytest.raises(wecom_sender.WeComUnavailable, match="响应不是 JSON"):
        wecom_sender.send_markdown("内容")


def test_record_wecom_event_error_is_ignored(monkeypatch):
    monkeypatch.setattr(
        "zstock.monitor_management.event_log.record_event",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("db down")),
    )
    wecom_sender._record_wecom(
        status="ok", summary="s", content="c", error="", chunks=1
    )
