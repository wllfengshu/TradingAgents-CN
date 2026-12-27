"""存储层统一错误体系。

所有驱动异常（psycopg）在 data_management 边界处翻译为本模块的域错误，
上层只需捕获这些异常，不接触驱动细节。见 docs/pg_migration_plan.md 3.4。
"""
from __future__ import annotations

from typing import Optional


class StorageError(Exception):
    """存储层错误基类。"""


class StorageUnavailableError(StorageError):
    """连接失败、超时、连接池耗尽等可用性问题（Web 层按现状转 503）。"""


class DuplicateRecordError(StorageError):
    """唯一约束冲突（唯一键已存在）。"""

    def __init__(self, message: str, *, constraint: Optional[str] = None, table: Optional[str] = None):
        super().__init__(message)
        self.constraint = constraint
        self.table = table


class RecordNotFoundError(StorageError):
    """要求存在却查不到记录。"""


class DataIntegrityError(StorageError):
    """违反 NOT NULL / CHECK / 外键等完整性约束。"""


def translate_error(exc: BaseException) -> StorageError:
    """把 psycopg 异常翻译为域错误；已是 StorageError 的原样返回。"""
    if isinstance(exc, StorageError):
        return exc
    try:
        import psycopg
        from psycopg import errors as pg_errors
    except Exception:  # pragma: no cover - 驱动缺失时原样包一层
        return StorageError(f"{type(exc).__name__}: {exc}")

    diag = getattr(exc, "diag", None)
    constraint = getattr(diag, "constraint_name", None) if diag is not None else None
    table = getattr(diag, "table_name", None) if diag is not None else None

    if isinstance(exc, pg_errors.UniqueViolation):
        return DuplicateRecordError(
            f"唯一约束冲突: {constraint or 'unknown'}", constraint=constraint, table=table
        )
    if isinstance(
        exc,
        (pg_errors.ForeignKeyViolation, pg_errors.NotNullViolation, pg_errors.CheckViolation),
    ):
        return DataIntegrityError(f"数据完整性约束失败: {exc}")
    if isinstance(
        exc,
        (
            pg_errors.OperationalError,
            pg_errors.InterfaceError,
            pg_errors.ConnectionException,
            psycopg.OperationalError,
        ),
    ):
        return StorageUnavailableError(f"数据库不可用: {exc}")
    return StorageError(f"{type(exc).__name__}: {exc}")
