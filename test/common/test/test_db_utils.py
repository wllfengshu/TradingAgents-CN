"""db_utils：环境解析与 ContextVar 隔离，不连真实 Mongo。"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from zstock.common.utils import db_utils


def test_mongo_settings_with_auth(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "# comment",
                "MONGODB_HOST=mongo.test",
                "MONGODB_PORT=27018",
                "MONGODB_USERNAME=u1",
                "MONGODB_PASSWORD=p1",
                "MONGODB_DATABASE=zstock_ut",
                "ALREADY=fromfile",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ALREADY", "keep")
    for key in (
        "MONGODB_HOST",
        "MONGODB_PORT",
        "MONGODB_USERNAME",
        "MONGODB_PASSWORD",
        "MONGODB_DATABASE",
    ):
        monkeypatch.delenv(key, raising=False)

    def _load():
        # 模拟 _load_project_env 的真实语义（已存在的 env var 不覆盖），但必须
        # 经 monkeypatch.setenv 写入，不能直接 os.environ.setdefault：后者不会
        # 被 monkeypatch 追踪，这几个变量（尤其 MONGODB_HOST=mongo.test 这种
        # 假主机名）会在本测试结束后一直留在 os.environ 里，污染同一 pytest
        # 进程里之后所有真连 Mongo 的测试（之前就是这样把 nightly_pipeline
        # 相关测试搞挂的：它们会在 test_db_utils.py 跑完之后尝试连一个解析
        # 不出来的假主机名）。
        for raw in env_file.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key not in os.environ:
                monkeypatch.setenv(key, value.strip().strip('"').strip("'"))

    monkeypatch.setattr(db_utils, "_load_project_env", _load)
    cfg = db_utils._mongo_settings()
    assert cfg["database"] == "zstock_ut"
    assert "u1:p1@" in str(cfg["uri"])
    assert "mongo.test" in str(cfg["uri"])
    assert __import__("os").environ["ALREADY"] == "keep"
    assert db_utils._env_int("MISSING_INT", 7) == 7
    monkeypatch.setenv("MISSING_INT", "9")
    assert db_utils._env_int("MISSING_INT", 7) == 9
    monkeypatch.setenv("MISSING_INT", "  ")
    assert db_utils._env_int("MISSING_INT", 7) == 7


def test_mongo_settings_without_auth(monkeypatch):
    monkeypatch.setattr(db_utils, "_load_project_env", lambda: None)
    monkeypatch.delenv("MONGODB_USERNAME", raising=False)
    monkeypatch.delenv("MONGODB_PASSWORD", raising=False)
    monkeypatch.setenv("MONGODB_HOST", "localhost")
    monkeypatch.setenv("MONGODB_PORT", "27017")
    monkeypatch.setenv("MONGODB_DATABASE", "tradingagents")
    cfg = db_utils._mongo_settings()
    assert "@" not in str(cfg["uri"]).split("//")[1].split("/")[0]


def test_get_database_requires_init(monkeypatch):
    token = db_utils._db_override.set(None)
    try:
        # 强制走无 override 分支
        db_utils._db_override.reset(token)
        token = db_utils._db_override.set(None)
        old_client = db_utils.db_manager.mongo_client
        old_db = db_utils.db_manager.mongo_db
        db_utils.db_manager.mongo_client = None
        db_utils.db_manager.mongo_db = None
        try:
            with pytest.raises(RuntimeError, match="未初始化"):
                db_utils.get_database()
        finally:
            db_utils.db_manager.mongo_client = old_client
            db_utils.db_manager.mongo_db = old_db
    finally:
        db_utils._db_override.reset(token)


@pytest.mark.asyncio
async def test_isolated_mongo_session_injects_override(monkeypatch):
    fake_db = object()
    fake_client = MagicMock()
    fake_client.__getitem__.return_value = fake_db
    fake_client.admin = SimpleNamespace(command=AsyncMock(return_value={"ok": 1}))
    fake_client.close = MagicMock()

    monkeypatch.setattr(db_utils, "AsyncIOMotorClient", lambda *a, **k: fake_client)
    monkeypatch.setattr(
        db_utils,
        "_mongo_settings",
        lambda: {
            "uri": "mongodb://localhost:27017/t",
            "database": "t",
            "max_pool": 8,
            "min_pool": 1,
            "connect_timeout_ms": 1000,
            "socket_timeout_ms": 1000,
            "server_selection_timeout_ms": 1000,
        },
    )
    old_client = db_utils.db_manager.mongo_client
    old_db = db_utils.db_manager.mongo_db
    db_utils.db_manager.mongo_client = None
    db_utils.db_manager.mongo_db = None
    try:
        async with db_utils.isolated_mongo_session(max_pool=4, min_pool=1) as db:
            assert db is fake_db
            assert db_utils.get_database() is fake_db
        fake_client.close.assert_called()
        with pytest.raises(RuntimeError, match="未初始化"):
            db_utils.get_database()
    finally:
        db_utils.db_manager.mongo_client = old_client
        db_utils.db_manager.mongo_db = old_db


@pytest.mark.asyncio
async def test_init_mongodb_reuses_on_ping_and_force(monkeypatch):
    conn = db_utils.MongoConnection()
    ping = AsyncMock(return_value={"ok": 1})
    client = MagicMock()
    client.admin = SimpleNamespace(command=ping)
    conn.mongo_client = client
    conn.mongo_db = object()
    await conn.init_mongodb(force=False)
    ping.assert_awaited()

    created = []

    def _factory(*a, **k):
        c = MagicMock()
        c.admin = SimpleNamespace(command=AsyncMock(return_value={"ok": 1}))
        c.__getitem__.return_value = object()
        c.close = MagicMock()
        created.append(c)
        return c

    monkeypatch.setattr(db_utils, "AsyncIOMotorClient", _factory)
    monkeypatch.setattr(
        db_utils,
        "_mongo_settings",
        lambda: {
            "uri": "mongodb://localhost:27017/t",
            "database": "t",
            "max_pool": 8,
            "min_pool": 1,
            "connect_timeout_ms": 1000,
            "socket_timeout_ms": 1000,
            "server_selection_timeout_ms": 1000,
        },
    )
    await conn.init_mongodb(force=True, max_pool=4, min_pool=2)
    assert created
    await conn.close_connections()
    assert conn.mongo_client is None


@pytest.mark.asyncio
async def test_init_skips_when_override_set(monkeypatch):
    conn = db_utils.MongoConnection()
    token = db_utils._db_override.set(object())
    try:
        called = []

        def _boom(*a, **k):
            called.append(1)
            raise AssertionError("should not connect")

        monkeypatch.setattr(db_utils, "AsyncIOMotorClient", _boom)
        await conn.init_mongodb(force=False)
        assert called == []
    finally:
        db_utils._db_override.reset(token)


@pytest.mark.asyncio
async def test_close_connections_skips_global_client_when_override_set():
    """隔离会话期间调用 close_connections() 不能关掉全局 db_manager 的连接
    ——否则 Web 后端"触发同步"/"立即跑夜跑"这类 isolated=True 任务跑完后，
    主循环自己的路由会因为全局连接被关掉而全部报 MongoDB 客户端未初始化，
    直到进程重启（这是 2026-12-09 确认过的真实 bug，和 init_mongodb() 早就
    有的 override 检查不对称）。"""
    conn = db_utils.MongoConnection()
    fake_client = MagicMock()
    fake_client.close = MagicMock()
    conn.mongo_client = fake_client
    conn.mongo_db = object()

    token = db_utils._db_override.set(object())
    try:
        await conn.close_connections()
        fake_client.close.assert_not_called()
        assert conn.mongo_client is fake_client
        assert conn.mongo_db is not None
    finally:
        db_utils._db_override.reset(token)


@pytest.mark.asyncio
async def test_close_connections_closes_global_client_without_override():
    conn = db_utils.MongoConnection()
    fake_client = MagicMock()
    fake_client.close = MagicMock()
    conn.mongo_client = fake_client
    conn.mongo_db = object()

    assert db_utils._db_override.get() is None
    await conn.close_connections()
    fake_client.close.assert_called_once()
    assert conn.mongo_client is None
    assert conn.mongo_db is None
