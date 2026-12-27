"""Web API 鉴权（web/backend/auth.py）UT：token 校验 / 回环兜底 / 免鉴权路径。"""
from __future__ import annotations

import asyncio

import pytest

from web.backend import auth


@pytest.fixture
def no_token(monkeypatch):
    """隔离开发机真实环境：强制「未配置 token」+ 不读 .env。"""
    monkeypatch.delenv(auth.API_TOKEN_ENV, raising=False)
    monkeypatch.setattr(auth, "_read_dotenv_token", lambda: "")
    return auth


@pytest.fixture
def with_token(monkeypatch):
    monkeypatch.setenv(auth.API_TOKEN_ENV, "s3cret-token")
    monkeypatch.setattr(auth, "_read_dotenv_token", lambda: "")
    return "s3cret-token"


def test_health_and_options_are_public_even_from_remote(no_token):
    assert auth.authorize("GET", "/api/health", {}, "192.168.1.50") is None
    assert auth.authorize("GET", "/api/health", {}, None) is None
    assert auth.authorize("OPTIONS", "/api/orders/manual-quote", {}, "10.0.0.9") is None
    # 带查询串的 health 同样放行
    assert auth.authorize("GET", "/api/health?probe=1", {}, "10.0.0.9") is None


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "testclient", "::ffff:127.0.0.1"])
def test_no_token_allows_loopback_only(no_token, host):
    assert auth.authorize("POST", "/api/orders/manual-quote", {}, host) is None


@pytest.mark.parametrize("host", ["192.168.1.50", "10.0.0.8", "8.8.8.8", "", None, "127.0.0.2"])
def test_no_token_rejects_remote_with_403(no_token, host):
    resp = auth.authorize("GET", "/api/db/tables", {}, host)
    assert resp is not None and resp.status_code == 403
    body = resp.body.decode("utf-8")
    assert "WEB_API_TOKEN" in body and "X-API-Token" in body


def test_token_configured_requires_matching_header(with_token):
    # 缺少 / 错误 token → 401（即使来自回环）
    for headers in ({}, {"X-API-Token": "wrong"}, {"X-API-Token": ""}):
        resp = auth.authorize("GET", "/api/jobs", headers, "127.0.0.1")
        assert resp is not None and resp.status_code == 401
        assert "X-API-Token" in resp.body.decode("utf-8")
    # 正确 token（大小写不敏感的头名）→ 放行，回环与否都放行
    assert auth.authorize("GET", "/api/jobs", {"X-API-Token": with_token}, "127.0.0.1") is None
    assert auth.authorize("POST", "/api/data/trigger", {"x-api-token": with_token}, "192.168.1.50") is None
    # health 仍然免鉴权
    assert auth.authorize("GET", "/api/health", {}, "192.168.1.50") is None


def test_token_read_from_dotenv_when_env_missing(monkeypatch):
    monkeypatch.delenv(auth.API_TOKEN_ENV, raising=False)
    monkeypatch.setattr(auth, "_read_dotenv_token", lambda: "from-dotenv")
    assert auth.configured_token() == "from-dotenv"
    assert auth.authorize("GET", "/api/jobs", {"X-API-Token": "from-dotenv"}, "127.0.0.1") is None
    # 环境变量优先于 .env
    monkeypatch.setenv(auth.API_TOKEN_ENV, "from-env")
    assert auth.configured_token() == "from-env"


def test_dotenv_reader_parses_token_line(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        '# comment\nPG_HOST=127.0.0.1\nWEB_API_TOKEN="abc 123"\nOTHER=x\n', encoding="utf-8"
    )
    monkeypatch.setattr(auth, "_PROJECT_ROOT", tmp_path)
    assert auth._read_dotenv_token() == "abc 123"
    env_file.write_text("PG_HOST=127.0.0.1\n", encoding="utf-8")
    assert auth._read_dotenv_token() == ""
    env_file.unlink()
    assert auth._read_dotenv_token() == ""


def test_middleware_passes_through_when_allowed_and_blocks_otherwise(no_token):
    class _Req:
        method = "GET"
        url = type("U", (), {"path": "/api/orders"})()
        headers = {"X-API-Token": "x"}
        client = type("C", (), {"host": "127.0.0.1"})()

    class _RemoteReq(_Req):
        client = type("C", (), {"host": "10.1.2.3"})()

    async def call_next(_req):
        return "ok-response"

    assert asyncio.run(auth.api_auth_middleware(_Req(), call_next)) == "ok-response"
    blocked = asyncio.run(auth.api_auth_middleware(_RemoteReq(), call_next))
    assert blocked.status_code == 403


def test_main_registers_auth_middleware():
    """main.py 必须真的把鉴权中间件挂到 app 上（不是只定义了模块）。"""
    import importlib
    import sys

    mod = sys.modules.get("web.backend.main") or importlib.import_module("web.backend.main")
    stacks = [getattr(m, "kwargs", {}) or {} for m in mod.app.user_middleware]
    assert any((kw.get("dispatch") is auth.api_auth_middleware) for kw in stacks), (
        "web.backend.main 未注册 api_auth_middleware"
    )
