"""极简 schema 迁移执行器：按文件名顺序执行 schema/*.sql，并记录到 schema_migrations。"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import List, Optional

from zstock.data_management.db.connection import connection

logger = logging.getLogger(__name__)

SCHEMA_DIR = Path(__file__).resolve().parent / "schema"

_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""


def schema_files() -> List[Path]:
    return sorted(p for p in SCHEMA_DIR.glob("*.sql"))


def applied_versions() -> List[str]:
    """返回已应用的 schema 版本（升序）。

    ``schema_migrations`` 不存在时由 ``CREATE TABLE IF NOT EXISTS`` 建空表并返回 []；
    连接失败/权限不足等异常照常向上抛（translate_error 成 StorageError），
    不能吞成 [] 让调用方误判「所有迁移都未应用」。
    """
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_MIGRATIONS_DDL)
            cur.execute("SELECT version FROM schema_migrations ORDER BY version")
            return [r[0] for r in cur.fetchall()]


def apply_schema(*, force: bool = False) -> List[str]:
    """执行所有未应用的 SQL 文件（幂等 DDL），返回本次应用的版本列表。"""
    applied_now: List[str] = []
    files = schema_files()
    if not files:
        return applied_now
    with connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_MIGRATIONS_DDL)
            cur.execute("SELECT version FROM schema_migrations")
            applied = {r[0] for r in cur.fetchall()}
        conn.commit()
        for path in files:
            version = path.name
            if version in applied and not force:
                continue
            sql = path.read_text(encoding="utf-8")
            with conn.cursor() as cur:
                cur.execute(sql)
                cur.execute(
                    "INSERT INTO schema_migrations(version) VALUES (%s) "
                    "ON CONFLICT (version) DO NOTHING",
                    (version,),
                )
            conn.commit()
            applied_now.append(version)
            logger.info("schema 已应用: %s", version)
    return applied_now


def schema_status() -> List[dict]:
    """返回所有 schema 文件的版本与是否已应用（供健康检查/启动日志）。"""
    applied = set(applied_versions())
    return [
        {"version": p.name, "applied": p.name in applied}
        for p in schema_files()
    ]
