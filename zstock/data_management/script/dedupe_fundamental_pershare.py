"""
检查/清理 fundamental_pershare 重复：同一 (code, ann_date) 只留一条。

PG 表已以 (code, ann_date) 为主键，正常情况下不会有重复；本脚本用于体检与
历史异常兜底：发现重复组时按「字段更全优先，其次 ctid 更大（更晚写入）」保留，
删除其余，并确保唯一索引 code_ann_date_unique 存在。

用法：
  python -m zstock.data_management.script.dedupe_fundamental_pershare
  python -m zstock.data_management.script.dedupe_fundamental_pershare --dry-run
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

TABLE = "fundamental_pershare"

# 除主键外的业务列（用于「字段更全优先」比较）
_VALUE_COLUMNS = ("bps", "eps", "roe", "rev_growth", "profit_growth", "debt_ratio", "gross_margin")


def _richness(row: Dict[str, Any]) -> int:
    n = 0
    for k in _VALUE_COLUMNS:
        v = row.get(k)
        if v is None or v == "":
            continue
        n += 1
    return n


def _count_dup_groups() -> int:
    from zstock.data_management.db.connection import fetch_one

    row = fetch_one(
        f"SELECT count(*) AS n FROM (SELECT code, ann_date FROM {TABLE} "
        "GROUP BY code, ann_date HAVING count(*) > 1) s"
    )
    return int((row or {}).get("n") or 0)


def _ensure_unique_index() -> None:
    from zstock.data_management.db.connection import execute

    execute(
        f"CREATE UNIQUE INDEX IF NOT EXISTS code_ann_date_unique ON {TABLE} (code, ann_date)"
    )


async def main_async(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    from zstock.common.logging_setup import setup_logging

    setup_logging("dedupe_fundamental_pershare", stamped=False)
    log = logging.getLogger("dedupe_fundamental_pershare")

    from zstock.data_management.db.connection import (
        close_storage,
        execute,
        fetch_all,
        fetch_one,
        init_storage,
    )
    from zstock.data_management.db.session import transaction

    await asyncio.to_thread(init_storage)
    try:
        groups = await asyncio.to_thread(
            fetch_all,
            f"SELECT code, ann_date, count(*) AS n FROM {TABLE} "
            "GROUP BY code, ann_date HAVING count(*) > 1",
        )
        log.info("重复组数: %s", len(groups))
        if not groups:
            if not args.dry_run:
                await asyncio.to_thread(_ensure_unique_index)
                log.info("已确保唯一索引 code_ann_date_unique")
            return 0

        cols = ", ".join(("code", "ann_date") + _VALUE_COLUMNS)
        to_delete: List[Dict[str, Any]] = []
        for g in groups:
            rows = await asyncio.to_thread(
                fetch_all,
                f"SELECT ctid::text AS rid, {cols} FROM {TABLE} WHERE code = %s AND ann_date = %s",
                (g["code"], g["ann_date"]),
            )
            if len(rows) <= 1:
                continue
            rows.sort(key=lambda r: (_richness(r), r["rid"]), reverse=True)
            keep = rows[0]
            for r in rows[1:]:
                to_delete.append({"code": g["code"], "ann_date": g["ann_date"], "rid": r["rid"]})
            if len(to_delete) <= 5 or len(groups) < 5:
                log.info(
                    "keep ctid=%s code=%s ann=%s richness=%s drop=%s",
                    keep["rid"],
                    g["code"],
                    g["ann_date"],
                    _richness(keep),
                    len(rows) - 1,
                )

        log.info("将删除重复行: %s", len(to_delete))
        if args.dry_run:
            log.info("dry-run，不写入")
            return 0

        deleted = 0
        batch = 2000
        for i in range(0, len(to_delete), batch):
            chunk = to_delete[i : i + batch]
            with transaction() as conn:
                with conn.cursor() as cur:
                    for item in chunk:
                        cur.execute(
                            f"DELETE FROM {TABLE} WHERE code = %s AND ann_date = %s AND ctid = %s::tid",
                            (item["code"], item["ann_date"], item["rid"]),
                        )
                        deleted += int(cur.rowcount or 0)
            log.info("  已删 %s / %s", deleted, len(to_delete))

        # 再建唯一索引（若仍有重复会失败）
        try:
            await asyncio.to_thread(_ensure_unique_index)
            log.info("已确保唯一索引 code_ann_date_unique")
        except Exception as e:  # noqa: BLE001
            log.error("创建唯一索引失败: %s", e)
            return 1

        left = await asyncio.to_thread(_count_dup_groups)
        total = await asyncio.to_thread(fetch_one, f"SELECT count(*) AS n FROM {TABLE}")
        log.info(
            "清理后剩余重复组: %s  当前行数≈%s",
            left,
            int((total or {}).get("n") or 0),
        )
        return 0
    finally:
        await asyncio.to_thread(close_storage)


def main() -> int:
    return asyncio.run(main_async())


if __name__ == "__main__":
    raise SystemExit(main())
