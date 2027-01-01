"""委托单台账仓储（PostgreSQL ``orders`` 表）。

口径：
- ``payload`` 是整份订单文档（历史文档去掉 ``_id`` 后的全部字段、时间都是
  ISO 字符串），读写都以 payload 为真源；顶层列（status/stock_code/trade_date/
  created_at/updated_at/commissions/fills）是冗余列，写入时由 SQL 从合并后的
  payload 派生（带格式正则护栏，避免脏值把 BOOLEAN/时间转换打崩）。
- 并发语义保留旧实现的两个原子动作：
  * ``claim_order_sync``：对应 ``update_one(filter={order_id, status:{$nin:已占用}},
    {$set}, upsert=True)``——文档不存在则插入并视为抢占成功；已存在且状态不在
    ``claimed_statuses`` 里则覆盖并视为成功；已在已占用状态里则失败（旧实现靠
    唯一索引 DuplicateKey 报错达成同样效果）。
  * ``insert_order_if_absent_sync``：对应 ``$setOnInsert`` upsert，已存在时不覆盖。
- 日期口径 ``orders_on_day_sync`` 对齐旧 ``order_date_clause``：trade_date 命中、
  或 order_id 以 YYYYMMDD 前缀命中、或 created_at（+08 本地串/历史 UTC 串均按
  timestamptz 解析）落在该上海自然日 [00:00+08, 次日 00:00+08) 内。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from zstock.common.entity.order_entity import resolve_trade_date
from zstock.data_management.db.connection import (
    connection,
    execute,
    fetch_all,
    fetch_one,
    fetch_scalar,
    run_sync,
)

logger = logging.getLogger(__name__)

# 写入 SQL（写完后在同一事务里刷新冗余列，见 _refresh_columns）
_UPSERT_SQL = """
INSERT INTO orders (order_id, payload) VALUES (%s, %s::jsonb)
ON CONFLICT (order_id) DO UPDATE SET payload = orders.payload || EXCLUDED.payload
RETURNING payload
"""
_INSERT_IF_ABSENT_SQL = """
INSERT INTO orders (order_id, payload) VALUES (%s, %s::jsonb)
ON CONFLICT (order_id) DO NOTHING
RETURNING order_id, payload
"""
_CLAIM_SQL = """
INSERT INTO orders (order_id, payload) VALUES (%s, %s::jsonb)
ON CONFLICT (order_id) DO UPDATE SET payload = orders.payload || EXCLUDED.payload
WHERE NOT (COALESCE(orders.payload->>'status', '') = ANY(%s::text[]))
RETURNING order_id, payload
"""
_UPSERT_EXISTING_SQL = """
UPDATE orders SET payload = payload || %s::jsonb WHERE order_id = %s RETURNING payload
"""
_UPDATE_IF_STATUS_SQL = """
UPDATE orders SET payload = payload || %s::jsonb
WHERE order_id = %s AND payload->>'status' = %s RETURNING payload
"""
_UPDATE_MATCHING_SQL = """
UPDATE orders SET payload = payload || %s::jsonb
WHERE order_id = ANY(%s) AND payload->>'status' = %s RETURNING order_id, payload
"""
_REFRESH_SQL = """
UPDATE orders SET status = %s, stock_code = %s, trade_date = %s,
    created_at = %s, updated_at = %s, commissions = %s::jsonb, fills = %s::jsonb
WHERE order_id = %s
"""


def _parse_date(value: Any) -> Any:
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_ts(value: Any) -> Any:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or len(value) < 10:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _loads(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _with_trade_date(order_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """缺 trade_date（交易日）时补上，避免冗余列一直为空。"""
    body = dict(payload or {})
    body.setdefault("order_id", str(order_id))
    day = resolve_trade_date(str(order_id), body)
    if day:
        body["trade_date"] = day
    return body


def _finalize_order(cur: Any, order_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """补齐交易日后刷新冗余列；payload 被补写时同步回表。"""
    stamped = _with_trade_date(order_id, payload)
    if stamped.get("trade_date") and stamped.get("trade_date") != (payload or {}).get("trade_date"):
        cur.execute(_WRITE_PAYLOAD_SQL, (_jsonb(stamped), str(order_id)))
    _refresh_columns(cur, order_id, stamped)
    return stamped


def _refresh_columns(cur: Any, order_id: str, payload: Dict[str, Any]) -> None:
    """把 payload 里的关键字段同步到顶层冗余列（值非法时写 NULL）。"""
    cur.execute(
        _REFRESH_SQL,
        (
            payload.get("status"),
            payload.get("stock_code"),
            _parse_date(payload.get("trade_date")),
            _parse_ts(payload.get("created_at")),
            _parse_ts(payload.get("updated_at")),
            _jsonb(payload.get("commissions")) if payload.get("commissions") is not None else None,
            _jsonb(payload.get("fills")) if payload.get("fills") is not None else None,
            str(order_id),
        ),
    )


def _jsonb(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _day_cond(day: str) -> Tuple[str, List[Any]]:
    """按上海自然日筛订单的 SQL 条件（对齐旧 order_date_clause）。

    trade_date 命中、order_id 以 YYYYMMDD 前缀命中，或 created_at 落在
    该上海自然日对应的时间戳区间 [当日 00:00+08, 次日 00:00+08)。
    created_at 在 payload 里是 JSON 字符串（可能是 +08:00 本地串或历史 UTC
    串），必须转 timestamptz 比较——直接按文本和 UTC 边界比会把 16:00 之后
    创建的 +08 订单同时算进次日。非日期开头的脏值先由正则挡掉，避免 cast 报错。
    """
    text = (day or "").strip()[:10]
    start = datetime.strptime(text, "%Y-%m-%d")  # 非法日期抛 ValueError，由调用方转 400
    end = start + timedelta(days=1)
    compact = text.replace("-", "")
    cn = timezone(timedelta(hours=8))
    start_ts = start.replace(tzinfo=cn).isoformat()
    end_ts = end.replace(tzinfo=cn).isoformat()
    created_ts = (
        "(CASE WHEN payload->>'created_at' ~ "
        "'^[0-9]{4}-[0-9]{2}-[0-9]{2}([T ][0-9]{2}:[0-9]{2}:[0-9]{2}(\\.[0-9]+)?(Z|[+-][0-9]{2}:?[0-9]{2})?)?$' "
        "THEN (payload->>'created_at')::timestamptz END)"
    )
    sql = (
        "(payload->>'trade_date' = %s OR order_id LIKE %s "
        f"OR ({created_ts} >= %s::timestamptz AND {created_ts} < %s::timestamptz))"
    )
    return sql, [text, compact + "%", start_ts, end_ts]


def _row_payload(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    body = row.get("payload")
    if isinstance(body, str):
        body = json.loads(body)
    return dict(body) if body is not None else None


def get_order_sync(order_id: str) -> Optional[Dict[str, Any]]:
    return _row_payload(
        fetch_one("SELECT payload FROM orders WHERE order_id = %s", (str(order_id),))
    )


def list_orders_sync(
    *,
    status: Optional[str] = None,
    code: Optional[str] = None,
    env: Optional[str] = None,
    trade_date: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """按订单页筛选条件列订单（新→旧）。code 匹配 stock_code/code/broker_code 前缀。"""
    where = ["TRUE"]
    params: List[Any] = []
    if status:
        # 走顶层冗余列 status（由 _refresh_columns 与 payload 同事务维护，
        # 有 002_indexes.sql 的 orders_status 索引）；表达式 payload->>'status'
        # 用不上该索引，只能全表扫。
        where.append("status = %s")
        params.append(str(status))
    if code:
        code6 = str(code).zfill(6)
        where.append(
            "(payload->>'stock_code' = %s OR payload->>'code' = %s "
            "OR payload->>'broker_code' LIKE %s)"
        )
        params.extend([code6, code6, code6 + "%"])
    if env:
        where.append(
            "(payload->>'env' = %s OR payload->>'account_type' = %s OR payload->>'mode' = %s)"
        )
        params.extend([env, env, env])
    if trade_date and str(trade_date).strip():
        cond, cond_params = _day_cond(str(trade_date))
        where.append(cond)
        params.extend(cond_params)
    params.append(max(1, int(limit)))
    sql = (
        "SELECT payload FROM orders WHERE "
        + " AND ".join(where)
        + " ORDER BY COALESCE(payload->>'created_at', '') DESC, order_id DESC LIMIT %s"
    )
    return [p for p in (_row_payload(r) for r in fetch_all(sql, tuple(params))) if p]


def orders_on_day_sync(day: str) -> List[Dict[str, Any]]:
    cond, params = _day_cond(day)
    rows = fetch_all(
        f"SELECT payload FROM orders WHERE {cond} "
        "ORDER BY COALESCE(payload->>'created_at', ''), order_id",
        tuple(params),
    )
    return [p for p in (_row_payload(r) for r in rows) if p]


def count_orders_on_day_sync(day: str) -> int:
    cond, params = _day_cond(day)
    return int(fetch_scalar(f"SELECT count(*) FROM orders WHERE {cond}", tuple(params)) or 0)


def delete_orders_on_day_sync(day: str) -> int:
    cond, params = _day_cond(day)
    return int(execute(f"DELETE FROM orders WHERE {cond}", tuple(params)))


def all_orders_sync(limit: Optional[int] = None) -> List[Dict[str, Any]]:
    """全量订单（收益曲线合成用；按创建时间升序）；limit 用于扫描上限护栏。"""
    sql = "SELECT payload FROM orders ORDER BY COALESCE(payload->>'created_at', ''), order_id"
    params: Optional[tuple] = None
    if limit is not None:
        sql += " LIMIT %s"
        params = (int(limit),)
    rows = fetch_all(sql, params)
    return [p for p in (_row_payload(r) for r in rows) if p]


def count_all_orders_sync() -> int:
    return int(fetch_scalar("SELECT count(*) FROM orders") or 0)


_PAGE_ORDERS_SQL = """
SELECT payload FROM orders
WHERE (COALESCE(payload->>'created_at', ''), order_id) > (%s, %s)
ORDER BY COALESCE(payload->>'created_at', ''), order_id
LIMIT %s
"""


def page_orders_sync(
    after_created: str = "",
    after_id: str = "",
    limit: int = 500,
) -> List[Dict[str, Any]]:
    """键集分页（按 ``(created_at, order_id)`` 升序）取游标之后的一批订单。

    收益曲线/盘后自检需要遍历全量订单但又不该把整表读进内存：首页传
    ``("", "")``，之后用上一批最后一条的 ``(created_at, order_id)`` 作游标。
    游标比较用行值 ``(a, b) > (c, d)``，复用主键 ``order_id`` 保证全序唯一
    （同 created_at 不会跨页重复或漏读）。
    """
    rows = fetch_all(
        _PAGE_ORDERS_SQL,
        (str(after_created or ""), str(after_id or ""), max(1, int(limit))),
    )
    return [p for p in (_row_payload(r) for r in rows) if p]


def find_by_xt_sync(xt_order_id: int) -> Optional[Dict[str, Any]]:
    """按券商委托号找父订单：先查 commissions 台账，再退回顶层 xt_order_id。"""
    row = fetch_one(
        "SELECT payload FROM orders WHERE EXISTS ("
        "  SELECT 1 FROM jsonb_array_elements(COALESCE(payload->'commissions', '[]'::jsonb)) c "
        "  WHERE c->>'xt_order_id' = %s) LIMIT 1",
        (str(xt_order_id),),
    )
    doc = _row_payload(row)
    if doc:
        return doc
    return _row_payload(
        fetch_one(
            "SELECT payload FROM orders WHERE payload->>'xt_order_id' = %s LIMIT 1",
            (str(xt_order_id),),
        )
    )


def find_by_xts_sync(xt_ids: Iterable[int]) -> List[Dict[str, Any]]:
    """批量按券商委托号（顶层或任一 commissions）取订单。"""
    ids = [str(i) for i in xt_ids if i not in (None, "", 0)]
    if not ids:
        return []
    rows = fetch_all(
        "SELECT payload FROM orders WHERE payload->>'xt_order_id' = ANY(%s) "
        "   OR EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(payload->'commissions', '[]'::jsonb)) c "
        "              WHERE c->>'xt_order_id' = ANY(%s))",
        (ids, ids),
    )
    return [p for p in (_row_payload(r) for r in rows) if p]


def claim_order_sync(
    order_id: str, fields: Dict[str, Any], claimed_statuses: Iterable[str]
) -> bool:
    """原子抢占：不存在则新建并成功；存在且状态未占用则合并覆盖并成功；否则失败。"""
    from psycopg.rows import dict_row

    body = dict(fields)
    body.setdefault("order_id", str(order_id))
    other = sorted(str(s) for s in claimed_statuses if s is not None) or [""]
    with connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_CLAIM_SQL, (str(order_id), _jsonb(body), other))
            row = cur.fetchone()
            if not row:
                return False
            payload = _loads(row["payload"]) or {}
            _finalize_order(cur, order_id, payload)
            return True


def insert_order_if_absent_sync(order_id: str, doc: Dict[str, Any]) -> bool:
    """仅当不存在时插入（旧 $setOnInsert 语义）；已存在返回 False。"""
    from psycopg.rows import dict_row

    body = dict(doc)
    body.setdefault("order_id", str(order_id))
    with connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_INSERT_IF_ABSENT_SQL, (str(order_id), _jsonb(body)))
            row = cur.fetchone()
            if not row:
                return False
            payload = _loads(row["payload"]) or {}
            _finalize_order(cur, order_id, payload)
            return True


def upsert_order_sync(order_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """合并写入（不存在则新建），返回合并后的完整订单文档。"""
    from psycopg.rows import dict_row

    body = dict(fields)
    body.setdefault("order_id", str(order_id))
    with connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_UPSERT_SQL, (str(order_id), _jsonb(body)))
            row = cur.fetchone()
            if not row:
                return None
            payload = _loads(row["payload"]) or {}
            return _finalize_order(cur, order_id, payload)


def update_order_sync(order_id: str, fields: Dict[str, Any]) -> int:
    """仅当订单存在时合并字段；返回受影响行数。"""
    from psycopg.rows import dict_row

    if not fields:
        return 0
    with connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_UPSERT_EXISTING_SQL, (_jsonb(fields), str(order_id)))
            row = cur.fetchone()
            if not row:
                return 0
            payload = _loads(row["payload"]) or {}
            _finalize_order(cur, order_id, payload)
            return 1


_BULK_UPDATE_SQL = """
UPDATE orders o SET payload = o.payload || (u.item->'patch')
FROM jsonb_array_elements(%s::jsonb) AS u(item)
WHERE o.order_id = u.item->>'order_id'
RETURNING o.order_id, o.payload
"""


def update_orders_sync(items: Iterable[Tuple[str, Dict[str, Any]]]) -> int:
    """批量合并写入多笔订单（同一事务、单条 UPDATE）。

    items 为 ``(order_id, fields)`` 序列；等价于逐笔 ``update_order_sync``，
    但只取一次连接、一次往返，供 18:00 对账这类整日批量回写使用。
    返回实际命中的订单数（不存在的 order_id 忽略）。
    """
    from psycopg.rows import dict_row

    by_id: Dict[str, Dict[str, Any]] = {}
    for order_id, fields in items or []:
        oid = str(order_id or "").strip()
        if oid and fields:
            by_id.setdefault(oid, {}).update(fields)
    if not by_id:
        return 0
    payload = _jsonb(
        [{"order_id": oid, "patch": fields} for oid, fields in by_id.items()]
    )
    with connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_BULK_UPDATE_SQL, (payload,))
            rows = cur.fetchall() or []
            for row in rows:
                merged = _loads(row["payload"]) or {}
                _finalize_order(cur, str(row["order_id"]), merged)
            return len(rows)


def update_order_if_status_sync(order_id: str, expected_status: str, fields: Dict[str, Any]) -> int:
    """仅当当前状态等于 expected_status 时合并字段（CAS）。"""
    from psycopg.rows import dict_row

    if not fields:
        return 0
    with connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_UPDATE_IF_STATUS_SQL, (_jsonb(fields), str(order_id), str(expected_status)))
            row = cur.fetchone()
            if not row:
                return 0
            payload = _loads(row["payload"]) or {}
            _finalize_order(cur, order_id, payload)
            return 1


def update_orders_matching_status_sync(
    order_ids: Iterable[str], expected_status: str, fields: Dict[str, Any]
) -> int:
    """批量：order_id 在集合内且状态为 expected_status 的订单合并字段。"""
    from psycopg.rows import dict_row

    ids = [str(i) for i in order_ids]
    if not ids or not fields:
        return 0
    with connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_UPDATE_MATCHING_SQL, (_jsonb(fields), ids, str(expected_status)))
            rows = cur.fetchall() or []
            for row in rows:
                payload = _loads(row["payload"]) or {}
                _finalize_order(cur, str(payload.get("order_id") or row["order_id"]), payload)
            return len(rows)


_LOCK_ORDER_SQL = "SELECT payload FROM orders WHERE order_id = %s FOR UPDATE"
_WRITE_PAYLOAD_SQL = "UPDATE orders SET payload = %s::jsonb WHERE order_id = %s"


def merge_submission_sync(
    order_id: str,
    commission_id: str,
    commission_patch: Optional[Dict[str, Any]] = None,
    new_commission: Optional[Dict[str, Any]] = None,
    top_fields: Optional[Dict[str, Any]] = None,
    promote_from: Optional[str] = None,
    promote_to: Optional[str] = None,
    remove_commission: bool = False,
) -> Optional[Dict[str, Any]]:
    """在行锁内把「一次委托提交」的字段增量合并进订单文档（2026-12-27，修 P0-1）。

    为什么不能再用 ``upsert_order``：``ON CONFLICT DO UPDATE SET payload =
    payload || excluded`` 是整包浅合并，而 ``submit_order`` 手里的
    commissions/fills/filled_volume 都是**发单前**读的快照；桥受理到落库之间
    若回报轮询（on_trade）已回填成交，整包回写会把真实成交覆盖回旧值。
    这里改为单事务 ``SELECT ... FOR UPDATE`` 后基于**当前**文档做增量合并：
    只动本次 ``commission_id`` 对应的那条委托和受理相关顶层字段，其余
    （fills / filled_volume / 其它委托的既成事实）原样保留。

    参数：
    - ``commission_patch``：合并进该条委托的字段；``remove_commission=True``
      时改为按 ``commission_id`` 删除该条（桥明确拒收时撤回预登记）。
    - ``new_commission``：该条不在台账里时用于追加的初始文档（正常不会走到，
      防御历史脏数据）。
    - ``top_fields``：合并进顶层文档的字段（忽略其中的 ``status``，状态推进只
      走 ``promote_from``→``promote_to``；``created_at`` 只在文档缺失时写入，
      不覆盖已有值）。
    - 返回合并后的完整 payload；订单不存在返回 None。
    """
    from psycopg.rows import dict_row

    cid = str(commission_id or "")
    top = dict(top_fields or {})
    top.pop("status", None)
    with connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(_LOCK_ORDER_SQL, (str(order_id),))
            row = cur.fetchone()
            if not row:
                return None
            payload = _loads(row["payload"]) or {}

            # 状态推进（只从 promote_from 推进，且不覆盖并发写下的其它状态）
            if promote_from is not None and promote_to is not None:
                if str(payload.get("status") or "") != str(promote_from):
                    logger.warning(
                        "merge_submission: 订单 %s 状态已是 %r（期望 %r），保留现状不推进",
                        order_id, payload.get("status"), promote_from,
                    )
                else:
                    payload["status"] = promote_to

            for key, value in top.items():
                if key == "created_at" and payload.get("created_at"):
                    continue
                payload[key] = value

            commissions = [
                dict(c) for c in (payload.get("commissions") or []) if isinstance(c, dict)
            ]
            idx = next(
                (i for i, c in enumerate(commissions) if str(c.get("commission_id") or "") == cid),
                None,
            )
            if remove_commission:
                if idx is not None:
                    commissions.pop(idx)
            else:
                if idx is None:
                    entry = dict(new_commission or {})
                    entry["commission_id"] = cid
                    commissions.append(entry)
                else:
                    entry = commissions[idx]
                if commission_patch:
                    entry.update(commission_patch)
                if idx is None:
                    commissions[-1] = entry
            if commissions or payload.get("commissions") is not None:
                payload["commissions"] = commissions

            cur.execute(_WRITE_PAYLOAD_SQL, (_jsonb(payload), str(order_id)))
            return _finalize_order(cur, order_id, payload)


# ---------------------------------------------------------------- async 包装
async def get_order(order_id: str) -> Optional[Dict[str, Any]]:
    return await run_sync(get_order_sync, order_id)


async def list_orders(
    *,
    status: Optional[str] = None,
    code: Optional[str] = None,
    env: Optional[str] = None,
    trade_date: Optional[str] = None,
    limit: int = 100,
) -> List[Dict[str, Any]]:
    return await run_sync(
        list_orders_sync,
        status=status,
        code=code,
        env=env,
        trade_date=trade_date,
        limit=limit,
    )


async def orders_on_day(day: str) -> List[Dict[str, Any]]:
    return await run_sync(orders_on_day_sync, day)


async def count_orders_on_day(day: str) -> int:
    return await run_sync(count_orders_on_day_sync, day)


async def delete_orders_on_day(day: str) -> int:
    return await run_sync(delete_orders_on_day_sync, day)


async def all_orders(limit: Optional[int] = None) -> List[Dict[str, Any]]:
    return await run_sync(all_orders_sync, limit)


async def count_all_orders() -> int:
    return await run_sync(count_all_orders_sync)


async def page_orders(
    after_created: str = "",
    after_id: str = "",
    limit: int = 500,
) -> List[Dict[str, Any]]:
    return await run_sync(page_orders_sync, after_created, after_id, limit)


async def find_by_xt(xt_order_id: int) -> Optional[Dict[str, Any]]:
    return await run_sync(find_by_xt_sync, xt_order_id)


async def find_by_xts(xt_ids: Iterable[int]) -> List[Dict[str, Any]]:
    return await run_sync(find_by_xts_sync, xt_ids)


async def claim_order(
    order_id: str, fields: Dict[str, Any], claimed_statuses: Iterable[str]
) -> bool:
    return await run_sync(claim_order_sync, order_id, fields, claimed_statuses)


async def insert_order_if_absent(order_id: str, doc: Dict[str, Any]) -> bool:
    return await run_sync(insert_order_if_absent_sync, order_id, doc)


async def upsert_order(order_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    return await run_sync(upsert_order_sync, order_id, fields)


async def update_order(order_id: str, fields: Dict[str, Any]) -> int:
    return await run_sync(update_order_sync, order_id, fields)


async def update_orders(items: Iterable[Tuple[str, Dict[str, Any]]]) -> int:
    """async 包装：批量合并写入多笔订单，见 ``update_orders_sync``。"""
    return await run_sync(update_orders_sync, list(items or []))


async def update_order_if_status(order_id: str, expected_status: str, fields: Dict[str, Any]) -> int:
    return await run_sync(update_order_if_status_sync, order_id, expected_status, fields)


async def update_orders_matching_status(
    order_ids: Iterable[str], expected_status: str, fields: Dict[str, Any]
) -> int:
    return await run_sync(update_orders_matching_status_sync, order_ids, expected_status, fields)


async def merge_submission(
    order_id: str,
    commission_id: str,
    commission_patch: Optional[Dict[str, Any]] = None,
    new_commission: Optional[Dict[str, Any]] = None,
    top_fields: Optional[Dict[str, Any]] = None,
    promote_from: Optional[str] = None,
    promote_to: Optional[str] = None,
    remove_commission: bool = False,
) -> Optional[Dict[str, Any]]:
    """async 包装：见 ``merge_submission_sync``。"""
    return await run_sync(
        merge_submission_sync,
        order_id,
        commission_id,
        commission_patch,
        new_commission,
        top_fields,
        promote_from,
        promote_to,
        remove_commission,
    )
