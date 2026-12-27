"""系统元数据 / 数据浏览 仓储（PostgreSQL）。

给两个调用方用：
- ``/api/workbench/summary``、``/api/data/stats``：各表行数 + 最新 trade_date（表健康卡）；
- ``/api/db/*``：连通性、表清单、表元信息、只读分页浏览。

约束：
- 只读。表名必须真实存在于 ``public`` 且不是分区子表（``relispartition=false``），
  列名必须来自 ``information_schema.columns``；SQL 一律用 ``psycopg.sql.Identifier``
  拼标识符，值一律走参数占位符——没有任何字符串插值用户输入。
- 大表（ohlcv/capital_flow）不做无索引条件的精确 count：优先用
  ``pg_class.reltuples`` 估计；带条件计数与最新日期查询都套 ``statement_timeout``，
  超时返回估计值/None，不拖垮 API。
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, time as _dtime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple
from datetime import timezone

from psycopg import sql as pgsql

from zstock.data_management.db.config import pg_settings
from zstock.data_management.db.connection import connection, fetch_all, fetch_one, run_sync

# 深分页上限：浏览接口的护栏，避免任意 OFFSET 扫全表
MAX_SKIP = 10_000

# 允许出现在 filter JSON 里的比较运算符（与历史 filter 语法同名，降级为 SQL）
_FILTER_OPS = {"$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$nin"}

# 大表「最新 trade_date」的专用快速查询：
#   ohlcv 无 (trade_date) 前导索引，但有 (period, trade_date) —— 固定 period='D' 后
#   可反向索引扫描取 1 行；capital_flow 有 (trade_date, period)。
_LATEST_SQL: Dict[str, str] = {
    "ohlcv": "SELECT trade_date FROM ohlcv WHERE period = 'D' ORDER BY trade_date DESC LIMIT 1",
    "capital_flow": "SELECT trade_date FROM capital_flow ORDER BY trade_date DESC LIMIT 1",
}


# --------------------------------------------------------------------------- #
# 基础类型转换
# --------------------------------------------------------------------------- #
def _clean_value(v: Any) -> Any:
    """把 PG 返回值转成可 JSON 序列化的形态（对齐旧浏览器接口口径）。

    - date/datetime → ISO 字符串（datetime 带时区的保留偏移）
    - Decimal → float
    - NaN/Inf → None（Starlette 的 JSONResponse 不允许非有限浮点）
    - jsonb 已是 Python 对象 → 递归清洗
    """
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, Decimal):
        f = float(v)
        return f if math.isfinite(f) else None
    if isinstance(v, datetime):
        # 对齐旧文档口径：不显式带时区（统一换算到 UTC），零点只留日期
        if v.tzinfo is not None:
            v = v.astimezone(timezone.utc).replace(tzinfo=None)
        if v.time() == _dtime(0, 0):
            return v.strftime("%Y-%m-%d")
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, dict):
        return {str(k): _clean_value(val) for k, val in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean_value(x) for x in v]
    return v


def _clean_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {str(k): _clean_value(v) for k, v in row.items()}


def _merge_payload(row: Dict[str, Any]) -> Dict[str, Any]:
    """payload 是输出真源的业务表（orders/jobs/对账/影子账/因子评估）：
    浏览时把 payload 的键摊平回顶层，还原旧文档形态，不暴露空的派生列与原文 payload。
    """
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return row
    base = {k: v for k, v in row.items() if k != "payload"}
    for k, v in payload.items():
        base.setdefault(str(k), _clean_value(v))
    # payload 内已有同名字段时以 payload 为准（顶层列只是可被派生的过滤/排序副本）
    for k, v in payload.items():
        base[str(k)] = _clean_value(v)
    return base


# --------------------------------------------------------------------------- #
# 连通性 / 目录
# --------------------------------------------------------------------------- #
def ping_sync() -> Dict[str, Any]:
    """``SELECT 1`` 探活；返回连接参数与服务器版本，失败不抛异常。"""
    cfg = pg_settings()
    base = {
        "host": cfg["host"],
        "port": cfg["port"],
        "database": cfg["dbname"],
    }
    try:
        row = fetch_one(
            "SELECT current_database() AS database, current_setting('server_version') AS version, "
            "now() AS server_time"
        ) or {}
        ok = fetch_one("SELECT 1 AS ok")
        return {
            "ok": bool(ok),
            **base,
            "database": row.get("database") or cfg["dbname"],
            "version": row.get("version"),
            "server_time": _clean_value(row.get("server_time")),
            "message": "select 1 ok",
        }
    except Exception as e:  # noqa: BLE001 —— 探活失败要原样回给页面
        return {**base, "ok": False, "message": str(e)[:240]}


def table_names_sync() -> List[str]:
    """``public`` 下的真实表（含分区父表、排除分区子表与系统表），按名排序。"""
    rows = fetch_all(
        "SELECT c.relname AS name FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') "
        "AND NOT c.relispartition AND c.relname <> 'schema_migrations' ORDER BY c.relname"
    )
    return [str(r["name"]) for r in rows]


def table_columns_sync(table: str) -> List[str]:
    """表的列名（按 ddl 顺序）；表不存在返回空列表。"""
    rows = fetch_all(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position",
        (table,),
    )
    return [str(r["column_name"]) for r in rows]


def table_exists_sync(table: str) -> bool:
    return bool(
        fetch_one(
            "SELECT 1 AS ok FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relname = %s AND c.relkind IN ('r', 'p') "
            "AND NOT c.relispartition",
            (table,),
        )
    )


def _row_estimate_sync(table: str) -> Optional[int]:
    """行数估计：``pg_class.reltuples``（分区表 = 所有分区的估计之和）。

    分区父表自身的 reltuples 往往是 -1（不维护统计），但子分区各有估计，
    用 ``pg_partition_tree`` 把整棵树加起来即可，无需对 2000 万行做 count(*)。
    全部未知（未 ANALYZE）返回 None，由调用方决定是否精确计数。
    """
    try:
        row = fetch_one(
            "SELECT COALESCE(SUM(GREATEST(c.reltuples, 0)), 0)::bigint AS n, "
            "       COUNT(*) FILTER (WHERE c.reltuples >= 0) AS known "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' "
            "  AND c.oid IN (SELECT relid FROM pg_partition_tree(%s::regclass))",
            (table,),
        )
    except Exception:  # noqa: BLE001 —— 表不存在等
        return None
    if not row:
        return None
    n = int(row.get("n") or 0)
    known = int(row.get("known") or 0)
    if known <= 0 or n <= 0:
        return None
    return n


def _timed_scalar(sql_text: str, params: Sequence[Any], timeout_ms: int) -> Any:
    """在带 ``statement_timeout`` 的事务里取第一列；超时/出错返回 None。"""
    try:
        with connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('statement_timeout', %s, true)", (str(int(timeout_ms)),))
                    cur.execute(sql_text, params)
                    row = cur.fetchone()
                    if not row:
                        return None
                    return row[0] if not isinstance(row, dict) else next(iter(row.values()))
    except Exception:  # noqa: BLE001 —— 超时/取消都按「拿不到」降级
        return None


def _exact_count_sync(table: str, where_sql: Optional[pgsql.Composable], params: Sequence[Any], timeout_ms: int = 2000) -> Optional[int]:
    ident = pgsql.Identifier(table)
    query = pgsql.SQL("SELECT count(*) AS n FROM {}").format(ident)
    if where_sql is not None:
        query = pgsql.SQL("{} WHERE {}").format(query, where_sql)
    # psycopg 的 Composable 不能直接拿到纯文本做 timed 查询，统一用 cursor 执行
    try:
        with connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('statement_timeout', %s, true)", (str(int(timeout_ms)),))
                    cur.execute(query, params)
                    row = cur.fetchone()
                    if not row:
                        return None
                    return int(row[0] if not isinstance(row, dict) else next(iter(row.values())))
    except Exception:  # noqa: BLE001
        return None


def table_count_sync(table: str, *, exact: bool = False) -> int:
    """表行数：默认取估计值（拿不到再精确 count），exact=True 强制精确。"""
    if not exact:
        est = _row_estimate_sync(table)
        # 估计值 0 多因未 ANALYZE；回退精确计数以免把「有数据的表」显示成 0
        if est:
            return int(est)
    n = _exact_count_sync(table, None, (), timeout_ms=3000)
    if n is not None:
        return n
    return int(_row_estimate_sync(table) or 0)


def table_latest_trade_date_sync(table: str, *, timeout_ms: int = 1500) -> Optional[str]:
    """最新 trade_date（无该列返回 None）。大表走预置的索引友好 SQL。"""
    cols = table_columns_sync(table)
    if "trade_date" not in cols:
        return None
    sql_text = _LATEST_SQL.get(
        table, f"SELECT trade_date FROM {_safe_table_for_literal(table)} ORDER BY trade_date DESC LIMIT 1"
    )
    v = _timed_scalar(sql_text, (), timeout_ms)
    if v is None:
        return None
    if isinstance(v, (datetime, date)):
        return v.isoformat()[:10]
    return str(v)[:10]


def _safe_table_for_literal(table: str) -> str:
    """``_LATEST_SQL`` 之外的表名只允许合规标识符（字母/下划线开头，随后仍经存在性校验）。"""
    if not isinstance(table, str) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", table):
        raise ValueError(f"非法表名: {table!r}")
    return table


def table_stats_sync(names: Sequence[str]) -> List[Dict[str, Any]]:
    """表健康列表：[{collection, count, latest_trade_date}]（collection 键名沿用旧接口）。"""
    out: List[Dict[str, Any]] = []
    existing = set(table_names_sync())
    for name in names:
        if name not in existing:
            out.append({"collection": name, "count": 0, "latest_trade_date": None})
            continue
        out.append(
            {
                "collection": name,
                "count": table_count_sync(name),
                "latest_trade_date": table_latest_trade_date_sync(name),
            }
        )
    return out


def table_meta_sync(table: str) -> Optional[Dict[str, Any]]:
    """单表元信息：表名 + 行数 + 最新 trade_date；表不存在返回 None。"""
    if not table_exists_sync(table):
        return None
    count = table_count_sync(table)
    latest = table_latest_trade_date_sync(table) if count and count < 2_000_000 else None
    return {"name": table, "count": int(count or 0), "latest_trade_date": latest}


# --------------------------------------------------------------------------- #
# 只读分页浏览
# --------------------------------------------------------------------------- #
def _compile_filter(table: str, columns: Sequence[str], filter_obj: Optional[Dict[str, Any]]) -> Tuple[Optional[pgsql.Composable], List[Any]]:
    """把 filter JSON（等值 + 少量比较运算符）翻译成参数化 WHERE。

    没有有效条件时返回 (None, [])，调用方按「无 WHERE」处理。
    """
    if not isinstance(filter_obj, dict):
        raise ValueError("filter 须为 JSON 对象")
    colset = set(columns)
    clauses: List[pgsql.Composable] = []
    params: List[Any] = []
    for key, cond in filter_obj.items():
        name = str(key)
        if name not in colset:
            raise ValueError(f"表 {table} 没有列 {name!r}")
        ident = pgsql.Identifier(name)
        if isinstance(cond, dict):
            if not cond:
                raise ValueError(f"列 {name} 的条件为空")
            for op, val in cond.items():
                if op not in _FILTER_OPS:
                    raise ValueError(f"不支持的运算符 {op!r}（支持 {'/'.join(sorted(_FILTER_OPS))}）")
                if op in ("$in", "$nin"):
                    if not isinstance(val, (list, tuple)):
                        raise ValueError(f"{op} 需要数组")
                    if not val:
                        clauses.append(pgsql.SQL("FALSE" if op == "$in" else "TRUE"))
                        continue
                    clauses.append(
                        pgsql.SQL("{} {} ANY(%s)").format(
                            ident, pgsql.SQL("=") if op == "$in" else pgsql.SQL("<>")
                        )
                    )
                    params.append(list(val))
                else:
                    sql_op = {
                        "$eq": "=",
                        "$ne": "<>",
                        "$gt": ">",
                        "$gte": ">=",
                        "$lt": "<",
                        "$lte": "<=",
                    }[op]
                    clauses.append(pgsql.SQL("{} " + sql_op + " %s").format(ident))
                    params.append(val)
        else:
            if cond is None:
                clauses.append(pgsql.SQL("{} IS NULL").format(ident))
            else:
                clauses.append(pgsql.SQL("{} = %s").format(ident))
                params.append(cond)
    if not clauses:
        return None, params
    return pgsql.SQL(" AND ").join(clauses), params


def query_table_sync(
    table: str,
    *,
    code: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    filter_obj: Optional[Dict[str, Any]] = None,
    page: int = 1,
    page_size: int = 10,
) -> Dict[str, Any]:
    """只读分页浏览一张表。

    参数沿用旧浏览接口（code / start / end / filter / page / page_size）：
    - code 等值匹配 ``code`` 列（表无该列时忽略）；
    - start/end 闭区间匹配 ``trade_date`` 列（表无该列时忽略）；
    - filter 为 JSON 对象，列名必须是真实列，支持等值与 $eq/$ne/$gt/$gte/$lt/$lte/$in/$nin。
    表不存在抛 ``KeyError``；参数非法抛 ``ValueError``。
    """
    if page < 1:
        raise ValueError("page 必须 >= 1")
    if page_size < 1 or page_size > 200:
        raise ValueError("page_size 取值范围 1~200")
    skip = (page - 1) * page_size
    if skip > MAX_SKIP:
        raise ValueError(f"深分页上限 {MAX_SKIP} 条，请收窄 filter 后重试")

    columns = table_columns_sync(table)
    if not columns:
        raise KeyError(table)
    colset = set(columns)

    clauses: List[pgsql.Composable] = []
    params: List[Any] = []
    if code and "code" in colset:
        clauses.append(pgsql.SQL("code = %s"))
        params.append(code.strip())
    if (start or end) and "trade_date" in colset:
        if start:
            clauses.append(pgsql.SQL("trade_date >= %s::date"))
            params.append(start)
        if end:
            # 半开区间上界：兼容 date（= end 当天）与 timestamp（含 end 当天 23:59）
            clauses.append(pgsql.SQL("trade_date < (%s::date + 1)"))
            params.append(end)
    if filter_obj:
        f_sql, f_params = _compile_filter(table, columns, filter_obj)
        if f_sql is not None:
            clauses.append(pgsql.SQL("(") + f_sql + pgsql.SQL(")"))
            params.extend(f_params)

    where_sql: Optional[pgsql.Composable] = None
    if clauses:
        where_sql = pgsql.SQL(" AND ").join(clauses)

    if "trade_date" in colset:
        order_cols = ["trade_date"]
    elif "id" in colset:
        order_cols = ["id"]
    elif "created_at" in colset:
        order_cols = ["created_at"]
    else:
        order_cols = [columns[0]]
    order_parts = []
    for oc in order_cols:
        order_parts.append(pgsql.SQL("{} DESC").format(pgsql.Identifier(oc)))
    # 同值稳定排序：追加首列
    if columns[0] not in order_cols:
        order_parts.append(pgsql.SQL("{} DESC").format(pgsql.Identifier(columns[0])))
    order_sql = pgsql.SQL(", ").join(order_parts)

    base = pgsql.SQL("SELECT * FROM {}").format(pgsql.Identifier(table))
    if where_sql is not None:
        base = pgsql.SQL("{} WHERE {}").format(base, where_sql)

    # 行数：无条件用估计值；有条件带超时做精确 count，失败退回估计值
    if where_sql is None:
        total = int(table_count_sync(table))
    else:
        est = _row_estimate_sync(table)
        exact = _exact_count_sync(table, where_sql, params, timeout_ms=2000)
        total = int(exact if exact is not None else (est or 0))

    select_sql = pgsql.SQL("{} ORDER BY {} LIMIT %s OFFSET %s").format(base, order_sql)
    rows: List[Dict[str, Any]] = []
    try:
        with connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SELECT set_config('statement_timeout', %s, true)", ("5000",))
                    cur.execute(select_sql, [*params, int(page_size), int(skip)])
                    names = [d.name for d in (cur.description or [])]
                    for raw in cur.fetchall():
                        values = raw.values() if isinstance(raw, dict) else raw
                        rows.append(_merge_payload({n: _clean_value(v) for n, v in zip(names, values)}))
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"查询表 {table} 失败: {str(e)[:200]}") from e

    fields: List[str] = []
    seen = set()
    for row in rows:
        for k in row.keys():
            if k not in seen:
                seen.add(k)
                fields.append(k)

    return {
        "items": rows,
        "page": page,
        "page_size": page_size,
        "total_estimate": int(total),
        "fields": fields,
    }


# --------------------------------------------------------------------------- #
# async 包装（丢到工作线程，避免阻塞事件循环）
# --------------------------------------------------------------------------- #
async def ping() -> Dict[str, Any]:
    return await run_sync(ping_sync)


async def table_names() -> List[str]:
    return await run_sync(table_names_sync)


async def table_columns(table: str) -> List[str]:
    return await run_sync(table_columns_sync, table)


async def table_exists(table: str) -> bool:
    return await run_sync(table_exists_sync, table)


async def table_count(table: str, *, exact: bool = False) -> int:
    return await run_sync(table_count_sync, table, exact=exact)


async def table_stats(names: Sequence[str]) -> List[Dict[str, Any]]:
    return await run_sync(table_stats_sync, names)


async def table_meta(table: str) -> Optional[Dict[str, Any]]:
    return await run_sync(table_meta_sync, table)


async def query_table(table: str, **kwargs: Any) -> Dict[str, Any]:
    return await run_sync(query_table_sync, table, **kwargs)
