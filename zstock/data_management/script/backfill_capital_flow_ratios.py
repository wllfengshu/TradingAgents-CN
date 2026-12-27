"""回填 capital_flow 四个派生占比列（一次性数据修复脚本，可重复执行）。

背景：旧库迁移时 001 初版 DDL 漏了 main_net_ratio / main_net_pct /
xl_net_ratio / xl_net_pct 四列，迁移写入时被丢弃；004 补列后新增 historical
行仍为 NULL。这里直接用同表已有的 main_net / xl_net / turnover 按
sync_capital_flow._frames_to_df 的同一口径就地计算回填：

    main_net / xl_net 落库单位是万元，乘 10000 换元；
    turnover 是当日 OHLCV amount（元）；
    turnover <= 0 时占比算不出来，保持 NULL（与同步脚本 NaN→NULL 一致）。

按 capital_flow 的月分区逐个 UPDATE + 提交，避免一次性大事务长时间锁表/涨 WAL。
幂等：只更新四列仍有 NULL 且 turnover > 0 的行，重复执行不会再改已回填的行。

用法：
  python -m zstock.data_management.script.backfill_capital_flow_ratios --dry-run
  python -m zstock.data_management.script.backfill_capital_flow_ratios
  python -m zstock.data_management.script.backfill_capital_flow_ratios --verify-only
  python -m zstock.data_management.script.backfill_capital_flow_ratios --start 2024-01-01 --end 2024-12-31
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from zstock.data_management.db import connection as db_conn

logger = logging.getLogger(__name__)

WAN_TO_YUAN = 10000.0

# 能从 trading_date 等现有列重算的行：
#  - turnover > 0：有分母；
#  - main_net / xl_net 非 NULL：有分子；
#  - 四列至少有一列 NULL：已回填过的行不重复写。
_PENDING_PREDICATE = (
    "turnover > 0 AND main_net IS NOT NULL AND xl_net IS NOT NULL "
    "AND (main_net_ratio IS NULL OR main_net_pct IS NULL "
    "OR xl_net_ratio IS NULL OR xl_net_pct IS NULL)"
)

_UPDATE_TEMPLATE = """
UPDATE {partition}
SET main_net_ratio = main_net * %s / turnover,
    main_net_pct   = main_net * %s / turnover * 100.0,
    xl_net_ratio   = xl_net * %s / turnover,
    xl_net_pct     = xl_net * %s / turnover * 100.0
WHERE turnover > 0
  AND main_net IS NOT NULL
  AND xl_net IS NOT NULL
  AND (main_net_ratio IS NULL OR main_net_pct IS NULL
       OR xl_net_ratio IS NULL OR xl_net_pct IS NULL)
{date_filter}
"""

_COUNT_TEMPLATE = """
SELECT count(*) AS n FROM {partition}
WHERE {pending}
{date_filter}
"""

_VERIFY_SQL = """
SELECT count(*) AS total,
       count(*) FILTER (WHERE main_net_ratio IS NOT NULL
                          AND main_net_pct IS NOT NULL
                          AND xl_net_ratio IS NOT NULL
                          AND xl_net_pct IS NOT NULL) AS filled,
       count(*) FILTER (WHERE turnover > 0 AND main_net IS NOT NULL AND xl_net IS NOT NULL
                          AND (main_net_ratio IS NULL OR main_net_pct IS NULL
                               OR xl_net_ratio IS NULL OR xl_net_pct IS NULL)) AS pending,
       count(*) FILTER (WHERE main_net_ratio IS NULL AND main_net_pct IS NULL
                          AND xl_net_ratio IS NULL AND xl_net_pct IS NULL) AS all_null,
       count(*) FILTER (WHERE turnover <= 0) AS zero_turnover
FROM capital_flow
"""

_PARTITION_RE = re.compile(r"^capital_flow(_\d{6}|_default)$")


def _validate_partition(name: str) -> str:
    if not isinstance(name, str) or not _PARTITION_RE.match(name):
        raise ValueError(f"非法分区表名: {name!r}")
    return name


def _date_clause(
    start: Optional[str], end: Optional[str]
) -> Tuple[str, Tuple[Any, ...]]:
    """按 trade_date 生成区间过滤（闭区间）；start/end 以 YYYY-MM-DD 传入。"""
    conds: List[str] = []
    params: List[Any] = []
    if start:
        conds.append("trade_date >= %s::date")
        params.append(str(start)[:10])
    if end:
        conds.append("trade_date <= %s::date")
        params.append(str(end)[:10])
    return ((" AND " + " AND ".join(conds)) if conds else "", tuple(params))


def list_partitions(conn: Any = None) -> List[str]:
    """列出 capital_flow 的所有分区（含 default 兜底分区），按名称排序。

    ``conn`` 不为 None 时用传入连接的游标查询（便于在同一批次上下文里复用）；
    否则走 ``db_conn.fetch_all``（便于单测 monkeypatch）。
    """
    sql = (
        "SELECT c.relname AS name "
        "FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
        "WHERE i.inhparent = 'capital_flow'::regclass ORDER BY c.relname"
    )
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute(sql)
            rows = cur.fetchall()
        names = [r["name"] if isinstance(r, dict) else r[0] for r in rows]
    else:
        rows = db_conn.fetch_all(sql) or []
        names = [r["name"] for r in rows]
    return [_validate_partition(n) for n in names]


def count_pending(
    conn: Any,
    partition: str,
    *,
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> int:
    from psycopg import sql

    _validate_partition(partition)
    date_sql, date_params = _date_clause(start, end)
    query = _COUNT_TEMPLATE.format(
        partition=sql.Identifier(partition).as_string(),
        pending=_PENDING_PREDICATE,
        date_filter=date_sql,
    )
    with conn.cursor() as cur:
        cur.execute(query, date_params)
        row = cur.fetchone()
    if row is None:
        return 0
    return int(row["n"] if isinstance(row, dict) else row[0])


def backfill_partition(
    conn: Any,
    partition: str,
    *,
    dry_run: bool = False,
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> Dict[str, Any]:
    """回填单个分区；返回 {"partition", "updated", "pending", "dry_run"}。

    dry_run=True 时只统计待回填行数，不执行 UPDATE。
    """
    from psycopg import sql

    _validate_partition(partition)
    pending = count_pending(conn, partition, start=start, end=end)
    if dry_run or pending == 0:
        return {"partition": partition, "updated": 0, "pending": pending, "dry_run": dry_run}

    date_sql, date_params = _date_clause(start, end)
    stmt = _UPDATE_TEMPLATE.format(
        partition=sql.Identifier(partition).as_string(),
        date_filter=date_sql,
    )
    params = (WAN_TO_YUAN, WAN_TO_YUAN, WAN_TO_YUAN, WAN_TO_YUAN) + date_params
    with conn.cursor() as cur:
        cur.execute(stmt, params)
        updated = int(cur.rowcount or 0)
    return {"partition": partition, "updated": updated, "pending": pending, "dry_run": False}


def run_backfill(
    *,
    dry_run: bool = False,
    start: Optional[str] = None,
    end: Optional[str] = None,
) -> Dict[str, Any]:
    """遍历 capital_flow 全部分区回填四列（每个分区独立事务提交，幂等）。"""
    partitions = list_partitions()
    results: List[Dict[str, Any]] = []
    with db_conn.connection() as conn:
        for name in partitions:
            res = backfill_partition(conn, name, dry_run=dry_run, start=start, end=end)
            results.append(res)
            if dry_run:
                if res["pending"]:
                    logger.info("%s 待回填 %d 行（dry-run）", name, res["pending"])
            else:
                logger.info("%s 更新 %d 行（待回填 %d）", name, res["updated"], res["pending"])
            if not dry_run and res["pending"]:
                # connection() 上下文正常退出时才 commit；逐分区提交保证失败只回滚当前分区。
                conn.commit()
    total_pending = sum(r["pending"] for r in results)
    total_updated = sum(r["updated"] for r in results)
    summary = {
        "partitions": len(results),
        "pending": total_pending,
        "updated": total_updated,
        "dry_run": dry_run,
        "details": results,
    }
    logger.info(
        "回填%s完成：分区 %d 个，待回填 %d 行，实际更新 %d 行",
        "(dry-run)" if dry_run else "",
        summary["partitions"],
        total_pending,
        total_updated,
    )
    return summary


def verify_backfill() -> Dict[str, Any]:
    """汇总 capital_flow 四列填充现状（全表聚合，走分区扫描但无写入）。"""
    row = db_conn.fetch_one(_VERIFY_SQL) or {}
    keys = ("total", "filled", "pending", "all_null", "zero_turnover")
    out = {k: int(row.get(k) or 0) for k in keys}
    logger.info(
        "capital_flow 四列现状：total=%s filled=%s pending=%s all_null=%s zero_turnover=%s",
        out["total"], out["filled"], out["pending"], out["all_null"], out["zero_turnover"],
    )
    return out


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="回填 capital_flow 的 main_net_ratio/main_net_pct/xl_net_ratio/xl_net_pct"
    )
    p.add_argument("--dry-run", action="store_true", help="只统计待回填行数，不写库")
    p.add_argument("--verify-only", action="store_true", help="只核对当前填充现状，不写库")
    p.add_argument("--start", default=None, help="只回填 trade_date >= start（YYYY-MM-DD）")
    p.add_argument("--end", default=None, help="只回填 trade_date <= end（YYYY-MM-DD）")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    from zstock.common.logging_setup import setup_logging

    setup_logging(
        "backfill_capital_flow_ratios",
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        db_conn.init_storage()
        if args.verify_only:
            verify_backfill()
            return 0
        summary = run_backfill(dry_run=args.dry_run, start=args.start, end=args.end)
        if not args.dry_run:
            verify_backfill()
        return 0
    except Exception as e:  # noqa: BLE001
        logger.error("回填 capital_flow 四列失败: %s", e)
        return 1
    finally:
        try:
            db_conn.close_storage()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
