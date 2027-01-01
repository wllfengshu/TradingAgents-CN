"""Web API 鉴权 UT：token、回环兜底、登录会话、CSRF 与登录接口。"""
from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException, Response

from web.backend import auth
from web.backend.routers import auth as auth_router


@pytest.fixture(autouse=True)
def _keep_auth_logs_out_of_live_file():
    """导入 main 后 root 会挂上真实日志文件；UT 里的登录记录不要写进去。"""
    logger = auth_router.logger
    previous = logger.propagate
    logger.propagate = False
    yield
    logger.propagate = previous


@pytest.fixture
def no_token(monkeypatch):
    """隔离开发机真实环境：强制「未配置 token」+ 不读 .env。"""
    monkeypatch.delenv(auth.API_TOKEN_ENV, raising=False)
    monkeypatch.delenv(auth.ADMIN_PASSWORD_ENV, raising=False)
    monkeypatch.delenv(auth.SESSION_SECRET_ENV, raising=False)
    monkeypatch.setattr(auth, "_read_dotenv_token", lambda: "")
    monkeypatch.setattr(auth, "_read_dotenv_value", lambda _name: "")
    return auth


@pytest.fixture
def with_token(monkeypatch):
    monkeypatch.setenv(auth.API_TOKEN_ENV, "s3cret-token")
    monkeypatch.delenv(auth.ADMIN_PASSWORD_ENV, raising=False)
    monkeypatch.setattr(auth, "_read_dotenv_token", lambda: "")
    monkeypatch.setattr(auth, "_read_dotenv_value", lambda _name: "")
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
    assert "WEB_API_TOKEN" in body and "WEB_ADMIN_PASSWORD" in body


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
    monkeypatch.delenv(auth.ADMIN_PASSWORD_ENV, raising=False)
    monkeypatch.setattr(auth, "_read_dotenv_value", lambda _name: "")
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


def test_password_mode_requires_session_even_on_loopback(monkeypatch):
    monkeypatch.delenv(auth.API_TOKEN_ENV, raising=False)
    monkeypatch.setenv(auth.ADMIN_PASSWORD_ENV, "desk-pass")
    monkeypatch.setenv(auth.SESSION_SECRET_ENV, "session-secret")
    monkeypatch.setattr(auth, "_read_dotenv_token", lambda: "")
    monkeypatch.setattr(auth, "_read_dotenv_value", lambda _name: "")

    denied = auth.authorize("POST", "/api/orders/manual-quote", {}, "127.0.0.1")
    assert denied is not None and denied.status_code == 401
    assert auth.authorize("GET", "/api/auth/status", {}, "127.0.0.1") is None
    assert auth.authorize("POST", "/api/auth/login", {}, "10.0.0.8") is None

    cookie = auth.issue_session()
    headers = {"cookie": f"{auth.SESSION_COOKIE}={cookie}"}
    assert auth.authorize("GET", "/api/jobs", headers, "127.0.0.1") is None
    assert auth.authorize("GET", "/api/jobs", headers, "192.168.1.9") is None


def test_expired_or_tampered_session_is_rejected(monkeypatch):
    monkeypatch.setenv(auth.ADMIN_PASSWORD_ENV, "desk-pass")
    monkeypatch.setenv(auth.SESSION_SECRET_ENV, "session-secret")
    monkeypatch.delenv(auth.API_TOKEN_ENV, raising=False)
    monkeypatch.setattr(auth, "_read_dotenv_value", lambda _name: "")
    monkeypatch.setattr(auth, "_read_dotenv_token", lambda: "")

    fresh = auth.issue_session(now=1_000)
    assert auth.session_valid(fresh, now=1_000)
    assert not auth.session_valid(fresh, now=1_000 + auth.session_ttl_seconds() + 1)
    assert not auth.session_valid(fresh[:-2] + "xx", now=1_000)
    assert auth.password_matches("desk-pass", "desk-pass")
    assert not auth.password_matches("wrong", "desk-pass")


def test_api_token_still_works_when_password_configured(monkeypatch):
    monkeypatch.setenv(auth.ADMIN_PASSWORD_ENV, "desk-pass")
    monkeypatch.setenv(auth.SESSION_SECRET_ENV, "session-secret")
    monkeypatch.setenv(auth.API_TOKEN_ENV, "script-token")
    monkeypatch.setattr(auth, "_read_dotenv_value", lambda _name: "")
    monkeypatch.setattr(auth, "_read_dotenv_token", lambda: "")
    assert (
        auth.authorize("GET", "/api/jobs", {"X-API-Token": "script-token"}, "10.0.0.2")
        is None
    )
    denied = auth.authorize("GET", "/api/jobs", {"X-API-Token": "nope"}, "10.0.0.2")
    assert denied is not None and denied.status_code == 401


def _isolate_login(monkeypatch, password="desk-pass", secret="session-secret", tmp_path=None):
    monkeypatch.delenv(auth.API_TOKEN_ENV, raising=False)
    monkeypatch.setenv(auth.ADMIN_PASSWORD_ENV, password)
    if secret is None:
        monkeypatch.delenv(auth.SESSION_SECRET_ENV, raising=False)
    else:
        monkeypatch.setenv(auth.SESSION_SECRET_ENV, secret)
    monkeypatch.delenv(auth.SESSION_HOURS_ENV, raising=False)
    monkeypatch.setattr(auth, "_read_dotenv_token", lambda: "")
    monkeypatch.setattr(auth, "_read_dotenv_value", lambda _name: "")
    auth._login_failures.clear()
    if tmp_path is not None:
        monkeypatch.setattr(auth, "revocation_path", lambda: tmp_path / "revoked_sessions.json")
    auth.reset_session_revocations()


class _Req:
    def __init__(self, host="127.0.0.1", headers=None, scheme="http", path="/api/auth/login"):
        self.method = "POST"
        self.headers = headers or {}
        self.client = type("C", (), {"host": host})() if host is not None else None
        self.url = type("U", (), {"scheme": scheme, "hostname": "127.0.0.1", "path": path})()


def test_dotenv_reader_handles_missing_file_and_read_error(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "_PROJECT_ROOT", tmp_path)
    assert auth._read_dotenv_value("WEB_ADMIN_PASSWORD") == ""
    env_file = tmp_path / ".env"
    env_file.write_text("WEB_ADMIN_PASSWORD=from-file\n", encoding="utf-8")

    def _boom(*_args, **_kwargs):
        raise OSError("denied")

    monkeypatch.setattr(type(env_file), "read_text", _boom)
    assert auth._read_dotenv_value("WEB_ADMIN_PASSWORD") == ""


def test_session_ttl_and_derived_secret(monkeypatch):
    _isolate_login(monkeypatch, secret=None)
    monkeypatch.setenv(auth.SESSION_HOURS_ENV, "bad")
    assert auth.session_ttl_seconds() == 12 * 3600
    monkeypatch.setenv(auth.SESSION_HOURS_ENV, "0.01")
    assert auth.session_ttl_seconds() == int(0.25 * 3600)
    monkeypatch.setenv(auth.SESSION_HOURS_ENV, "1000")
    assert auth.session_ttl_seconds() == 24 * 14 * 3600
    derived = auth.session_secret()
    assert derived and derived != "desk-pass"
    token = auth.issue_session(now=2_000)
    assert auth.session_valid(token, now=2_000)

    monkeypatch.delenv(auth.ADMIN_PASSWORD_ENV, raising=False)
    monkeypatch.setattr(auth, "_read_dotenv_value", lambda _name: "")
    assert auth.session_secret() == ""
    with pytest.raises(RuntimeError):
        auth.issue_session()
    assert auth.password_matches("anything", "") is False


def test_malformed_session_and_cookie_parsing(monkeypatch):
    _isolate_login(monkeypatch)
    assert auth.session_valid("") is False
    assert auth.session_valid("v2.1.n.sig") is False
    assert auth.session_valid("v1.notdigit.nonce.sig") is False
    assert auth.session_valid("v1.9999999999..sig") is False
    assert auth.session_valid("v1.9999999999.nonce.!!!") is False
    assert auth.session_valid("v1.9999999999.nonce.a") is False
    assert auth.cookie_session({}) == ""
    assert auth.cookie_session({"cookie": "other=1"}) == ""
    assert auth.cookie_session({"cookie": "other=1; zstock_session=abc; x=2"}) == "abc"
    assert auth.cookie_session({"Cookie": "novalue; zstock_session=xyz"}) == "xyz"
    assert auth.session_matches({"cookie": "zstock_session=abc"}) is False
    monkeypatch.delenv(auth.ADMIN_PASSWORD_ENV, raising=False)
    assert auth.session_matches({"cookie": "zstock_session=abc"}) is False


def test_csrf_checks_origin_for_session_writes(monkeypatch):
    _isolate_login(monkeypatch)
    cookie = auth.issue_session()
    headers = {"cookie": f"{auth.SESSION_COOKIE}={cookie}"}

    get_req = _Req(headers=headers)
    get_req.method = "GET"
    assert auth.csrf_ok(get_req) is True

    token_req = _Req(headers={"X-API-Token": "script"})
    monkeypatch.setenv(auth.API_TOKEN_ENV, "script")
    assert auth.csrf_ok(token_req) is True
    monkeypatch.delenv(auth.API_TOKEN_ENV, raising=False)

    no_session = _Req(headers={})
    assert auth.csrf_ok(no_session) is True

    missing_origin = _Req(headers=headers)
    assert auth.csrf_ok(missing_origin) is False

    same_origin = _Req(headers={**headers, "origin": "http://127.0.0.1:5173"})
    assert auth.csrf_ok(same_origin) is True

    referer = _Req(headers={**headers, "referer": "http://localhost:5173/trade/orders"})
    assert auth.csrf_ok(referer) is True

    foreign = _Req(headers={**headers, "origin": "http://evil.example"})
    assert auth.csrf_ok(foreign) is False
    assert auth._origin_host("") == ""
    assert auth._origin_host("127.0.0.1:5173") == "127.0.0.1"


def test_middleware_rejects_cross_site_session_write(monkeypatch):
    _isolate_login(monkeypatch)
    cookie = auth.issue_session()
    req = _Req(
        headers={
            "cookie": f"{auth.SESSION_COOKIE}={cookie}",
            "origin": "http://evil.example",
        },
        path="/api/orders/manual-quote",
    )

    async def call_next(_req):
        return "should-not-run"

    blocked = asyncio.run(auth.api_auth_middleware(req, call_next))
    assert blocked.status_code == 403
    assert "跨站" in blocked.body.decode("utf-8")


def test_login_rate_limit_window(monkeypatch):
    _isolate_login(monkeypatch)
    host = "127.0.0.1"
    assert auth.login_blocked(host) is False
    for _ in range(8):
        auth.record_login_failure(host)
    assert auth.login_blocked(host) is True
    auth.clear_login_failures(host)
    assert auth.login_blocked("") is False
    auth.record_login_failure("")
    auth.clear_login_failures("")


def test_auth_router_login_status_and_logout(monkeypatch, tmp_path):
    _isolate_login(monkeypatch, tmp_path=tmp_path)
    request = _Req()

    status = asyncio.run(auth_router.auth_status(request))
    assert status == {"login_required": True, "authenticated": False}

    with pytest.raises(HTTPException) as wrong:
        asyncio.run(
            auth_router.login(auth_router.LoginBody(password="bad"), request, Response())
        )
    assert wrong.value.status_code == 401

    response = Response()
    body = asyncio.run(
        auth_router.login(
            auth_router.LoginBody(password="desk-pass"), request, response
        )
    )
    assert body == {"ok": True, "authenticated": True}
    cookie = response.headers.get("set-cookie", "")
    assert "zstock_session=" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" not in cookie

    https_response = Response()
    asyncio.run(
        auth_router.login(
            auth_router.LoginBody(password="desk-pass"),
            _Req(scheme="https"),
            https_response,
        )
    )
    assert "Secure" in https_response.headers.get("set-cookie", "")

    session = cookie.split(";", 1)[0]
    logged_in = asyncio.run(auth_router.auth_status(_Req(headers={"cookie": session})))
    assert logged_in["authenticated"] is True

    logout_response = Response()
    logout_request = _Req(path="/api/auth/logout", headers={"cookie": session})
    assert asyncio.run(auth_router.logout(logout_request, logout_response)) == {"ok": True}
    assert "zstock_session=" in logout_response.headers.get("set-cookie", "")
    # 退出后旧 Cookie 即使还没过期也不能再用
    assert auth.session_valid(session.split("=", 1)[1]) is False
    stale = asyncio.run(auth_router.auth_status(_Req(headers={"cookie": session})))
    assert stale["authenticated"] is False
    # 重新登录拿到的是新会话，不受上一枚作废影响
    again = Response()
    asyncio.run(auth_router.login(auth_router.LoginBody(password="desk-pass"), request, again))
    fresh = again.headers.get("set-cookie", "").split(";", 1)[0]
    assert asyncio.run(auth_router.auth_status(_Req(headers={"cookie": fresh})))["authenticated"] is True


def test_auth_router_rejects_login_when_not_configured_or_blocked(monkeypatch):
    _isolate_login(monkeypatch)
    request = _Req(host=None)
    for _ in range(8):
        with pytest.raises(HTTPException) as wrong:
            asyncio.run(
                auth_router.login(
                    auth_router.LoginBody(password="bad"), request, Response()
                )
            )
        assert wrong.value.status_code == 401
    with pytest.raises(HTTPException) as blocked:
        asyncio.run(
            auth_router.login(
                auth_router.LoginBody(password="desk-pass"), request, Response()
            )
        )
    assert blocked.value.status_code == 429

    monkeypatch.delenv(auth.ADMIN_PASSWORD_ENV, raising=False)
    monkeypatch.setattr(auth, "_read_dotenv_value", lambda _name: "")
    status = asyncio.run(auth_router.auth_status(_Req()))
    assert status == {"login_required": False, "authenticated": True}
    with pytest.raises(HTTPException) as unused:
        asyncio.run(
            auth_router.login(
                auth_router.LoginBody(password="desk-pass"), _Req(), Response()
            )
        )
    assert unused.value.status_code == 400


def test_login_events_are_logged_without_password(monkeypatch, caplog):
    _isolate_login(monkeypatch)
    caplog.set_level("INFO", logger="web.backend.routers.auth")
    request = _Req()

    with pytest.raises(HTTPException):
        asyncio.run(
            auth_router.login(auth_router.LoginBody(password="bad-secret"), request, Response())
        )
    asyncio.run(
        auth_router.login(
            auth_router.LoginBody(password="desk-pass"), request, Response()
        )
    )
    asyncio.run(auth_router.logout(request, Response()))

    text = caplog.text
    assert "登录失败：密码错误 host=127.0.0.1" in text
    assert "登录成功 host=127.0.0.1" in text
    assert "退出登录 host=127.0.0.1" in text
    assert "bad-secret" not in text
    assert "desk-pass" not in text
