"""Web API 访问鉴权。

两层，可同时存在：

1. 登录会话（配置了 ``WEB_ADMIN_PASSWORD``）：浏览器先 ``POST /api/auth/login``，
   成功后服务端写入 HttpOnly Cookie ``zstock_session``。之后除免登录路径外，
   请求必须带有效会话。配置密码后，本机回环也不再自动放行。
2. 脚本令牌（配置了 ``WEB_API_TOKEN``）：请求头 ``X-API-Token`` 与配置值一致则放行，
   供 curl / 脚本使用，不走登录页。

都未配置时，保持原来的本机开发模式：只接受回环来源，其它来源 403。

免登录：``OPTIONS``、``/api/health``、``/api/auth/status``、``/api/auth/login``。
用会话 Cookie 发起的写请求还要核对 Origin / Referer，避免跨站带着 Cookie 下单。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlparse

from fastapi import Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

API_TOKEN_ENV = "WEB_API_TOKEN"
API_TOKEN_HEADER = "X-API-Token"
ADMIN_PASSWORD_ENV = "WEB_ADMIN_PASSWORD"
SESSION_SECRET_ENV = "WEB_SESSION_SECRET"
SESSION_HOURS_ENV = "WEB_SESSION_HOURS"
SESSION_COOKIE = "zstock_session"
PUBLIC_PATHS = frozenset(
    {
        "/api/health",
        "/api/auth/status",
        "/api/auth/login",
        "/api/auth/logout",
    }
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_LOGIN_WINDOW_SEC = 15 * 60
_LOGIN_MAX_FAILURES = 8
_login_failures: dict[str, list[float]] = {}
_revocation_lock = threading.Lock()
_revoked_sessions: Dict[str, int] = {}
_revocations_loaded = False


def _read_dotenv_value(name: str) -> str:
    """从项目根 ``.env`` 读取一个键（不改写 os.environ）。"""
    env_path = _PROJECT_ROOT / ".env"
    if not env_path.is_file():
        return ""
    try:
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == name:
                return value.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def _read_dotenv_token() -> str:
    """兼容旧测试：读取 ``WEB_API_TOKEN``。"""
    return _read_dotenv_value(API_TOKEN_ENV)


def _configured(name: str) -> str:
    value = (os.environ.get(name) or "").strip()
    if value:
        return value
    return _read_dotenv_value(name).strip()


def configured_token() -> str:
    """当前生效的 API token；空串表示未配置。"""
    token = (os.environ.get(API_TOKEN_ENV) or "").strip()
    if token:
        return token
    return _read_dotenv_token().strip()


def configured_password() -> str:
    """当前生效的管理员密码；空串表示未启用登录。"""
    return _configured(ADMIN_PASSWORD_ENV)


def login_required() -> bool:
    return bool(configured_password())


def session_ttl_seconds() -> int:
    raw = _configured(SESSION_HOURS_ENV) or "12"
    try:
        hours = float(raw)
    except ValueError:
        hours = 12.0
    hours = min(max(hours, 0.25), 24 * 14)
    return int(hours * 3600)


def session_secret() -> str:
    """会话签名密钥。未单独配置时，由管理员密码派生，避免再多一个必填项。"""
    explicit = _configured(SESSION_SECRET_ENV)
    if explicit:
        return explicit
    password = configured_password()
    if not password:
        return ""
    return hmac.new(
        b"zstock-session-v1",
        password.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _header(headers: Optional[Mapping[str, Any]], name: str) -> str:
    target = name.lower()
    for key, value in (headers or {}).items():
        if str(key).lower() == target:
            return str(value or "")
    return ""


def _is_loopback(host: Optional[str]) -> bool:
    raw = str(host or "").strip().lower()
    if raw.startswith("::ffff:"):
        raw = raw[len("::ffff:") :]
    return raw in _LOOPBACK_HOSTS


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()


def password_matches(provided: str, expected: str) -> bool:
    if not expected:
        return False
    return hmac.compare_digest(_digest(provided or ""), _digest(expected))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def revocation_path() -> Path:
    """已退出会话的落盘位置。进程重启后旧 Cookie 仍应失效。"""
    override = _configured("WEB_SESSION_REVOCATION_FILE")
    if override:
        return Path(override)
    return _PROJECT_ROOT / "output" / "auth" / "revoked_sessions.json"


def reset_session_revocations() -> None:
    """清空内存中的作废名单，供测试隔离。"""
    global _revocations_loaded
    with _revocation_lock:
        _revoked_sessions.clear()
        _revocations_loaded = False


def _prune_revoked(now: int) -> None:
    expired = [nonce for nonce, exp in _revoked_sessions.items() if exp <= now]
    for nonce in expired:
        _revoked_sessions.pop(nonce, None)


def _load_revocations(now: int) -> None:
    global _revocations_loaded
    if _revocations_loaded:
        _prune_revoked(now)
        return
    path = revocation_path()
    loaded: Dict[str, int] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, dict):
            for nonce, exp in raw.items():
                try:
                    exp_i = int(exp)
                except (TypeError, ValueError):
                    continue
                if nonce and exp_i > now:
                    loaded[str(nonce)] = exp_i
    _revoked_sessions.clear()
    _revoked_sessions.update(loaded)
    _revocations_loaded = True


def _save_revocations() -> None:
    path = revocation_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(_revoked_sessions, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        tmp.replace(path)
    except OSError:
        logger.exception("写入已退出会话名单失败：%s", path)


def _session_parts(token: str) -> Optional[tuple[str, int, str]]:
    """校验签名，返回 (nonce, 过期时间, 原文)。签名不对返回 None。"""
    secret = session_secret()
    if not secret or not token:
        return None
    parts = token.split(".")
    if len(parts) != 4 or parts[0] != "v1":
        return None
    _, exp_text, nonce, sig_text = parts
    if not nonce or not exp_text.isdigit():
        return None
    payload = f"v1.{exp_text}.{nonce}"
    expected = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).digest()
    try:
        given = _unb64(sig_text)
    except (ValueError, TypeError):
        return None
    if not hmac.compare_digest(given, expected):
        return None
    return nonce, int(exp_text), payload


def revoke_session(token: str, now: Optional[float] = None) -> bool:
    """把一枚仍有效的会话记入作废名单。无效或已过期的令牌忽略。"""
    parsed = _session_parts(token)
    if not parsed:
        return False
    nonce, exp, _payload = parsed
    current = int(now if now is not None else time.time())
    if current >= exp:
        return False
    with _revocation_lock:
        _load_revocations(current)
        _revoked_sessions[nonce] = exp
        _save_revocations()
    return True


def issue_session(now: Optional[float] = None) -> str:
    secret = session_secret()
    if not secret:
        raise RuntimeError("未配置会话密钥")
    issued = int(now if now is not None else time.time())
    expires = issued + session_ttl_seconds()
    nonce = secrets.token_urlsafe(16)
    payload = f"v1.{expires}.{nonce}"
    sig = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).digest()
    return f"{payload}.{_b64(sig)}"


def session_valid(token: str, now: Optional[float] = None) -> bool:
    parsed = _session_parts(token)
    if not parsed:
        return False
    nonce, exp, _payload = parsed
    current = int(now if now is not None else time.time())
    if current >= exp:
        return False
    with _revocation_lock:
        _load_revocations(current)
        revoked_until = _revoked_sessions.get(nonce)
    return not (revoked_until is not None and current < revoked_until)


def cookie_session(headers: Optional[Mapping[str, Any]]) -> str:
    raw = _header(headers, "cookie")
    if not raw:
        return ""
    for part in raw.split(";"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        if key.strip() == SESSION_COOKIE:
            return value.strip()
    return ""


def token_matches(headers: Optional[Mapping[str, Any]]) -> bool:
    expected = configured_token()
    if not expected:
        return False
    provided = _header(headers, API_TOKEN_HEADER)
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


def session_matches(headers: Optional[Mapping[str, Any]]) -> bool:
    if not login_required():
        return False
    return session_valid(cookie_session(headers))


def _deny(status: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": detail})


def authorize(
    method: str = "GET",
    path: str = "/",
    headers: Optional[Mapping[str, Any]] = None,
    client_host: Optional[str] = None,
) -> Optional[JSONResponse]:
    """返回 None 表示放行；否则返回 401/403 的 JSONResponse。"""
    if str(method or "").upper() == "OPTIONS":
        return None
    clean_path = str(path or "").split("?", 1)[0]
    if clean_path in PUBLIC_PATHS:
        return None

    if token_matches(headers):
        return None

    if login_required():
        if session_matches(headers):
            return None
        return _deny(401, "未登录或登录已过期，请重新登录")

    token = configured_token()
    if token:
        return _deny(
            401,
            "未授权：缺少或错误的 X-API-Token（服务已配置 WEB_API_TOKEN，"
            "请在请求头携带同值；前端构建需设置 VITE_API_TOKEN）",
        )

    host = client_host if client_host is not None else ""
    if not _is_loopback(host):
        logger.warning("拒绝来自 %s 的未鉴权请求 %s %s", host or "unknown", method, clean_path)
        return _deny(
            403,
            f"拒绝访问：服务未配置 {API_TOKEN_ENV} 或 {ADMIN_PASSWORD_ENV}，"
            f"仅允许本机回环访问（当前来源 {host or 'unknown'}）",
        )
    return None


def _origin_host(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    parsed = urlparse(text if "://" in text else f"//{text}")
    return (parsed.hostname or "").lower()


def csrf_ok(request: Request) -> bool:
    """会话写请求必须来自本站页面。脚本令牌不走这项检查。"""
    if request.method.upper() in _SAFE_METHODS:
        return True
    if token_matches(request.headers):
        return True
    if not session_matches(request.headers):
        return True
    origin = request.headers.get("origin") or ""
    referer = request.headers.get("referer") or ""
    source_host = _origin_host(origin) or _origin_host(referer)
    if not source_host:
        return False
    request_host = (request.url.hostname or "").lower()
    if source_host == request_host:
        return True
    return _is_loopback(source_host) and _is_loopback(request_host or "127.0.0.1")


def login_blocked(client_host: str) -> bool:
    now = time.time()
    key = client_host or "unknown"
    recent = [ts for ts in _login_failures.get(key, []) if now - ts < _LOGIN_WINDOW_SEC]
    _login_failures[key] = recent
    return len(recent) >= _LOGIN_MAX_FAILURES


def record_login_failure(client_host: str) -> None:
    key = client_host or "unknown"
    _login_failures.setdefault(key, []).append(time.time())


def clear_login_failures(client_host: str) -> None:
    _login_failures.pop(client_host or "unknown", None)


async def api_auth_middleware(request: Request, call_next):
    client_host = request.client.host if request.client else ""
    denied = authorize(
        request.method,
        request.url.path,
        request.headers,
        client_host,
    )
    if denied is not None:
        return denied
    if not csrf_ok(request):
        return _deny(403, "拒绝访问：跨站请求未通过来源校验")
    return await call_next(request)
