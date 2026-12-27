"""PostgreSQL 连接池（同步池 + async 包装 + 隔离会话）。

设计要点：
- 只维护一套同步连接池（psycopg_pool.ConnectionPool，线程安全、自带连接池）；
  异步接口通过 asyncio.to_thread 调用同步 SQL 函数，避免维护两套 SQL/两套错误映射，
  也彻底避免“跨事件循环复用连接报 attached to a different loop”的问题。
- 隔离会话（ContextVar 覆盖当前连接池）：
  独立线程/事件循环里跑任务时开一个只属于当前调用链的小连接池，用完关闭，
  不触碰进程级全局池。
- 进程级连接池懒初始化；测试可注入 override。
"""
from __future__ import annotations

import asyncio
import atexit
import functools
import logging
import os
import threading
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator, Callable, Dict, Iterator, List, Optional, Sequence

from zstock.data_management.db.config import pg_settings
from zstock.data_management.db.errors import StorageUnavailableError, translate_error

logger = logging.getLogger(__name__)

_pool_override: ContextVar[Any] = ContextVar("zstock_pg_pool_override", default=None)
_global_pool: Any = None
_global_pool_lock = threading.Lock()


def _pool_params() -> Dict[str, Any]:
    cfg = pg_settings()
    # 防呆护栏：pytest 进程（如从子目录起 pytest、根 test/conftest.py 没被加载）
    # 若仍指向生产库 zstock，直接拒绝连库——2026-12-27 12:28 曾因测试未隔离，
    # 订单层夹具把 3 笔 2024-01-02 的测试订单写进生产 orders 表并显示在订单页。
    if os.environ.get("PYTEST_CURRENT_TEST") and str(cfg.get("dbname") or "") == "zstock":
        raise RuntimeError(
            "测试进程禁止连接生产库 zstock：请通过仓库根目录运行 pytest，"
            "让根 test/conftest.py 把 PG_DATABASE 固定为测试库（默认 zstock_ut）"
        )
    password = cfg.get("password")
    if not password:
        raise StorageUnavailableError("缺少 PG_PASSWORD（环境变量或 .env 的 PG_PASSWORD）")
    params = {
        "host": cfg["host"],
        "port": cfg["port"],
        "dbname": cfg["dbname"],
        "user": cfg["user"],
        "password": password,
        "connect_timeout": cfg["connect_timeout"],
    }
    # 数据重建/验证用：先在独立 schema 里读写，缺的表回落到 public
    schema = (os.environ.get("PG_SCHEMA") or "").strip()
    if schema:
        if not schema.replace("_", "").isalnum():
            raise ValueError(f"非法 PG_SCHEMA: {schema!r}")
        params["options"] = f"-c search_path={schema},public"
    return params


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _new_pool(min_size: int, max_size: int) -> Any:
    from psycopg_pool import ConnectionPool

    params = _pool_params()
    timeout = float(os.environ.get("PG_POOL_TIMEOUT", "10"))
    pool = ConnectionPool(
        conninfo="",
        kwargs=params,
        min_size=max(0, min_size),
        max_size=max(1, max_size),
        timeout=timeout,
        open=True,
        name="zstock-pg",
    )
    return pool


def get_pool() -> Any:
    """返回当前上下文可用的连接池（隔离会话优先，否则进程级单例）。"""
    override = _pool_override.get()
    if override is not None:
        return override
    global _global_pool
    if _global_pool is None:
        with _global_pool_lock:
            if _global_pool is None:
                min_size = _env_int("PG_POOL_MIN", 1)
                max_size = _env_int("PG_POOL_MAX", 16)
                _global_pool = _new_pool(min_size, max_size)
                logger.info("PostgreSQL 连接池已初始化 (size %s-%s)", min_size, max_size)
    return _global_pool


def init_storage() -> None:
    """初始化进程级连接池并探活。重复调用安全。"""
    pool = get_pool()
    try:
        with pool.connection() as conn:
            conn.execute("SELECT 1")
    except StorageUnavailableError:
        raise
    except Exception as e:  # noqa: BLE001
        raise StorageUnavailableError(f"PostgreSQL 连接失败: {e}") from e


def close_storage() -> None:
    """关闭进程级连接池（隔离会话内不触碰全局池）。"""
    global _global_pool
    if _pool_override.get() is not None:
        return
    with _global_pool_lock:
        pool, _global_pool = _global_pool, None
    if pool is not None:
        try:
            pool.close()
            logger.info("PostgreSQL 连接池已关闭")
        except Exception as e:  # noqa: BLE001
            logger.error("关闭 PostgreSQL 连接池出错: %s", e)


def reset_pool_for_tests(pool: Any = None) -> None:
    """测试辅助：替换/清空进程级连接池。"""
    global _global_pool
    if _global_pool is not None and _global_pool is not pool:
        try:
            _global_pool.close()
        except Exception:  # noqa: BLE001
            pass
    _global_pool = pool


@contextmanager
def connection() -> Iterator[Any]:
    """从当前池取一个连接（with 退出自动 commit / 异常 rollback 并归还）。

    psycopg_pool 的 connection() 上下文在正常退出时提交事务、异常时回滚。
    """
    pool = get_pool()
    try:
        with pool.connection() as conn:
            yield conn
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e


def fetch_all(sql: str, params: Optional[Sequence[Any]] = None) -> List[Dict[str, Any]]:
    """查询多行，返回 dict 列表。"""
    from psycopg.rows import dict_row

    try:
        with connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(sql, params or None)
                return list(cur.fetchall())
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e


def fetch_one(sql: str, params: Optional[Sequence[Any]] = None) -> Optional[Dict[str, Any]]:
    """查询单行，返回 dict 或 None。"""
    from psycopg.rows import dict_row

    try:
        with connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(sql, params or None)
                row = cur.fetchone()
                return dict(row) if row is not None else None
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e


def fetch_scalar(sql: str, params: Optional[Sequence[Any]] = None) -> Any:
    """查询单个标量值。"""
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params or None)
                row = cur.fetchone()
                return row[0] if row is not None else None
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e


def execute(sql: str, params: Optional[Sequence[Any]] = None) -> int:
    """执行单条写语句，返回影响行数。"""
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params or None)
                return int(cur.rowcount or 0)
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e


def execute_returning(sql: str, params: Optional[Sequence[Any]] = None) -> Optional[Dict[str, Any]]:
    """执行单条 RETURNING 语句，返回 dict 或 None。"""
    from psycopg.rows import dict_row

    try:
        with connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(sql, params or None)
                row = cur.fetchone()
                return dict(row) if row is not None else None
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e


def execute_many(sql: str, rows: Sequence[Sequence[Any]]) -> int:
    """批量执行（executemany 管道模式），返回总影响行数。"""
    if not rows:
        return 0
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(sql, rows)
                return int(cur.rowcount or 0)
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e


async def run_sync(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """在后台线程执行同步存储函数（供 async 调用方使用，不阻塞事件循环）。"""
    call = functools.partial(fn, *args, **kwargs)
    return await asyncio.to_thread(call)


@asynccontextmanager
async def isolated_storage_session(*, max_size: int = 8) -> AsyncIterator[Any]:
    """隔离会话：开一个独立的临时连接池，仅在当前调用链（ContextVar）生效。

    用于 Web 后端线程池里 asyncio.run 跑任务的场景：池只在当前调用链生效。
    退出时先重置 ContextVar 再关闭临时池；不触碰进程级全局池。
    """
    pool = _new_pool(min_size=0, max_size=max(1, int(max_size)))
    token = _pool_override.set(pool)
    try:
        yield pool
    finally:
        _pool_override.reset(token)
        try:
            pool.close()
        except Exception:  # noqa: BLE001
            pass


def _close_global_pool_at_exit() -> None:
    """进程退出时先关池，避免 psycopg_pool 的 __del__ 在解释器收尾阶段 join 线程失败。"""
    global _global_pool
    pool, _global_pool = _global_pool, None
    if pool is not None:
        try:
            pool.close()
        except Exception:  # noqa: BLE001
            pass


atexit.register(_close_global_pool_at_exit)
