"""登录、退出与登录状态。"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from web.backend import auth

router = APIRouter(prefix="/api/auth", tags=["auth"])
logger = logging.getLogger(__name__)


class LoginBody(BaseModel):
    password: str = Field(min_length=1, max_length=256)


def _client_host(request: Request) -> str:
    return request.client.host if request.client else ""


def _host_text(request: Request) -> str:
    return _client_host(request) or "unknown"


def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        key=auth.SESSION_COOKIE,
        value=token,
        max_age=auth.session_ttl_seconds(),
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path="/",
    )


@router.get("/status")
async def auth_status(request: Request):
    required = auth.login_required()
    authenticated = (not required) or auth.session_matches(request.headers) or auth.token_matches(
        request.headers
    )
    return {
        "login_required": required,
        "authenticated": authenticated,
    }


@router.post("/login")
async def login(body: LoginBody, request: Request, response: Response):
    host = _host_text(request)
    if not auth.login_required():
        logger.warning("登录被拒绝：未配置 WEB_ADMIN_PASSWORD host=%s", host)
        raise HTTPException(400, "未配置 WEB_ADMIN_PASSWORD，当前不需要登录")
    if auth.login_blocked(_client_host(request)):
        logger.warning("登录被拒绝：失败次数过多 host=%s", host)
        raise HTTPException(429, "登录失败次数过多，请稍后再试")
    if not auth.password_matches(body.password, auth.configured_password()):
        auth.record_login_failure(_client_host(request))
        logger.warning("登录失败：密码错误 host=%s", host)
        raise HTTPException(401, "密码错误")
    auth.clear_login_failures(_client_host(request))
    token = auth.issue_session()
    _set_session_cookie(response, request, token)
    logger.info("登录成功 host=%s", host)
    return {"ok": True, "authenticated": True}


@router.post("/logout")
async def logout(request: Request, response: Response):
    token = auth.cookie_session(request.headers)
    if token:
        auth.revoke_session(token)
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    logger.info("退出登录 host=%s", _host_text(request))
    return {"ok": True}
