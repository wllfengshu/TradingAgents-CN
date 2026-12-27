"""事务上下文：多个仓储写入需要原子提交时使用。"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

from zstock.data_management.db.connection import connection
from zstock.data_management.db.errors import translate_error


@contextmanager
def transaction() -> Iterator[Any]:
    """开启一个事务（连接 from 池；退出提交，异常回滚并翻译错误）。

    用法::
        with transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(...)
    """
    try:
        with connection() as conn:
            with conn.transaction():
                yield conn
    except Exception as e:  # noqa: BLE001
        raise translate_error(e) from e
