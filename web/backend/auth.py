"""Web API 访问鉴权（P1-4）。

背景：``web/backend/main.py`` 的路由（下单 ``/api/orders/manual-quote``、触发任务
``/api/data/trigger``、任务/调度控制、数据库浏览 ``/api/db/*`` 等）此前没有任何
鉴权，任何能连到端口的一方（本机其它进程、局域网其它机器、被诱导访问的浏览器）
都能直接调用。CORS 只约束浏览器跨站读取，挡不住脚本/curl/局域网直连。

鉴权规则（``authorize`` 是纯函数，便于单测；``api_auth_middleware`` 是挂到
FastAPI 上的 HTTP 中间件）：

1. ``OPTIONS`` 预检与 ``/api/health`` 免鉴权（浏览器预检、探活）。
2. 配置了 ``WEB_API_TOKEN``（进程环境变量优先，其次项目根 ``.env``）：
   请求必须带 ``X-API-Token: <token>``，用 ``hmac.compare_digest`` 常量时间比较；
   缺失或不匹配返回 401。
3. 未配置 token（默认本机开发模式）：只接受本机回环来源
   （``127.0.0.1`` / ``::1`` / ``localhost`` / ``testclient``），非回环来源返回 403
   并提示配置 ``WEB_API_TOKEN``。这样本机开发零配置可用，又不会把写接口裸奔到
   局域网；远程/局域网/多用户访问请配置 ``WEB_API_TOKEN``（前端构建时设置
   ``VITE_API_TOKEN`` 同值，见 ``web/frontend/src/api.ts``）。

前端 dev server（Vite）也会把 ``server.host`` 收窄到 ``127.0.0.1``，不监听 0.0.0.0；
注意浏览器直连 Vite 的请求走代理到 127.0.0.1:18081，后端看到的来源仍是回环。
"""
from __future__ import annotations

import hmac
import logging
import os
from pathlib import Path
from typing import Any, Mapping, Optional

from fastapi import Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

API_TOKEN_ENV = "WEB_API_TOKEN"
API_TOKEN_HEADER = "X-API-Token"
PUBLIC_PATHS = frozenset({"/api/health"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "testclient"})


def _read_dotenv_token() -> str:
    """从项目根 ``.env`` 读取 ``WEB_API_TOKEN``（不覆盖/不改写 os.environ）。"""
    env_path = _PROJECT_ROOT / ".env"
    if not env_path.is_file():
        return ""
    try:
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == API_TOKEN_ENV:
                return value.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


def configured_token() -> str:
    """当前生效的 API token（环境变量优先，其次 .env）；空串表示未配置。"""
    token = (os.environ.get(API_TOKEN_ENV) or "").strip()
    if token:
        return token
    return _read_dotenv_token().strip()


def _header(headers: Optional[Mapping[str, Any]], name: str) -> str:
    target = name.lower()
    for key, value in (headers or {}).items():
        if str(key).lower() == target:
            return str(value or "")
    return ""


def _is_loopback(host: Optional[str]) -> bool:
    raw = str(host or "").strip().lower()
    if raw.startswith("::ffff:"):  # IPv4-mapped IPv6
        raw = raw[len("::ffff:"):]
    return raw in _LOOPBACK_HOSTS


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

    token = configured_token()
    if token:
        provided = _header(headers, API_TOKEN_HEADER)
        if not provided or not hmac.compare_digest(provided, token):
            return JSONResponse(
                status_code=401,
                content={
                    "detail": (
                        "未授权：缺少或错误的 X-API-Token（服务已配置 WEB_API_TOKEN，"
                        "请在请求头携带同值；前端构建需设置 VITE_API_TOKEN）"
                    )
                },
            )
        return None

    host = client_host if client_host is not None else ""
    if not _is_loopback(host):
        logger.warning("拒绝来自 %s 的未鉴权请求 %s %s", host or "unknown", method, clean_path)
        return JSONResponse(
            status_code=403,
            content={
                "detail": (
                    f"拒绝访问：服务未配置 {API_TOKEN_ENV}，仅允许本机回环访问"
                    f"（当前来源 {host or 'unknown'}）；"
                    f"如需远程/局域网访问请配置 {API_TOKEN_ENV} 并在请求头携带 {API_TOKEN_HEADER}"
                )
            },
        )
    return None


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
    return await call_next(request)
