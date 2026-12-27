"""批量写入助手：INSERT ... ON CONFLICT DO UPDATE / COPY。"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

from psycopg import sql as pgsql

from zstock.data_management.db.connection import connection
from zstock.data_management.db.errors import translate_error

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _ident(name: str) -> pgsql.Identifier:
    """表名/列名统一走 Identifier；非合规标识符直接拒绝（不把调用方输入拼进 SQL）。"""
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise ValueError(f"非法 SQL 标识符: {name!r}")
    return pgsql.Identifier(name)


def _jsonb(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=str)


def upsert_rows(
    table: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    conflict_columns: Sequence[str],
    update_columns: Optional[Sequence[str]] = None,
    batch_size: int = 2000,
) -> int:
    """按主键/唯一键批量 upsert（executemany 管道模式）。

    - columns: 全部插入列（第一个参数是 SQL 列名列表）
    - conflict_columns: 冲突判定列
    - update_columns: 冲突时覆盖的列，默认除冲突列外的全部列
    返回写入行数。
    """
    rows = list(rows)
    if not rows:
        return 0
    cols = list(columns)
    conflict = list(conflict_columns)
    if update_columns is None:
        update_cols = [c for c in cols if c not in conflict]
    else:
        update_cols = list(update_columns)
    stmt = pgsql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        _ident(table),
        pgsql.SQL(", ").join(_ident(c) for c in cols),
        pgsql.SQL(", ").join(pgsql.Placeholder() for _ in cols),
    )
    conflict_sql = pgsql.SQL("ON CONFLICT ({})").format(
        pgsql.SQL(", ").join(_ident(c) for c in conflict)
    )
    if update_cols:
        set_sql = pgsql.SQL("DO UPDATE SET {}").format(
            pgsql.SQL(", ").join(
                pgsql.SQL("{} = EXCLUDED.{}").format(_ident(c), _ident(c)) for c in update_cols
            )
        )
    else:
        set_sql = pgsql.SQL("DO NOTHING")
    sql = pgsql.SQL("{} {} {}").format(stmt, conflict_sql, set_sql)
    total = 0
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                for i in range(0, len(rows), max(1, batch_size)):
                    cur.executemany(sql, rows[i : i + batch_size])
                    total += len(rows[i : i + batch_size])
        return total
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e


def insert_rows(
    table: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    batch_size: int = 2000,
) -> int:
    """普通批量插入（不处理冲突；冲突会抛 DuplicateRecordError）。"""
    rows = list(rows)
    if not rows:
        return 0
    cols = list(columns)
    sql = pgsql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        _ident(table),
        pgsql.SQL(", ").join(_ident(c) for c in cols),
        pgsql.SQL(", ").join(pgsql.Placeholder() for _ in cols),
    )
    total = 0
    try:
        with connection() as conn:
            with conn.cursor() as cur:
                for i in range(0, len(rows), max(1, batch_size)):
                    cur.executemany(sql, rows[i : i + batch_size])
                    total += len(rows[i : i + batch_size])
        return total
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e


def copy_rows(
    table: str,
    columns: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    conn: Any = None,
) -> int:
    """COPY FROM STDIN 批量写入（历史导入/大批量场景）。"""
    copy_sql = pgsql.SQL("COPY {} ({}) FROM STDIN").format(
        _ident(table), pgsql.SQL(", ").join(_ident(c) for c in columns)
    )
    n = 0
    try:
        if conn is not None:
            with conn.cursor() as cur:
                with cur.copy(copy_sql) as cp:
                    for r in rows:
                        cp.write_row(r)
                        n += 1
            return n
        with connection() as c:
            with c.cursor() as cur:
                with cur.copy(copy_sql) as cp:
                    for r in rows:
                        cp.write_row(r)
                        n += 1
            return n
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e


def encode_jsonb_fields(row: Dict[str, Any], fields: Sequence[str]) -> Dict[str, Any]:
    """把指定字段的 Python 值序列化为 jsonb 文本（psycopg 也可以直接传 Jsonb，这里显式统一）。"""
    out = dict(row)
    for f in fields:
        if f in out:
            out[f] = _jsonb(out[f])
    return out
