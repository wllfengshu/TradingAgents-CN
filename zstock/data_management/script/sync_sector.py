"""同步板块成分：stockdb → PostgreSQL（sector / sector_members，source=stockdb）

数据源：stockdb 本地表 `板块`，通过 StockDbClient.get_sector_rows() 读取（与
sync_ohlcv / sync_capital_flow 共用同一个 stockdb 连接封装，不另起一套 SDK 初始化）。
stockdb 的板块表是当前快照，键形如 `板块:申万二级_电力:801740.SL`，没有 trade_date
历史时点；同步后仅作为「当前名单」使用，不冒充历史成分。

落库策略（不影响已有功能）：
    - 唯一键 (sector_code, source)，本次只写 source="stockdb" 的文档；
    - 不覆盖、不删除原有 source="xtquant" 的 131 个 SW2 板块文档；
    - 同步成功后清理本次源里已不存在的 source="stockdb" 旧文档，保持快照一致。

用法：
    python -m zstock.data_management.script.sync_sector
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger(__name__)

SOURCE = "stockdb"
FETCH_TIMEOUT_SECONDS = float(60.0)


def _fetch_sector_rows() -> List[Dict[str, Any]]:
    """同步阻塞调用 stockdb SDK；在线程池中执行，避免阻塞事件循环。"""
    from zstock.common.utils.stockdb_utils import StockDbClient

    client = StockDbClient()
    client.connect()
    return client.get_sector_rows()


def _normalize_docs(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """stockdb 板块行 → sector 记录（字段与迁移后的旧文档口径对齐）。"""
    from zstock.common.utils.common_utils import normalize_code

    # 与现有 zstock_sector 文档一致，使用本地时间（naive datetime）。
    now = datetime.now()
    docs: List[Dict[str, Any]] = []
    seen = set()
    for row in rows:
        code = str(row.get("code") or "").strip()
        name = str(row.get("name") or "").strip()
        if not code or not name:
            continue
        if code in seen:
            continue
        seen.add(code)

        symbols: List[str] = []
        for raw_symbol in row.get("symbols") or []:
            sym = normalize_code(str(raw_symbol))
            if sym and sym not in symbols:
                symbols.append(sym)

        docs.append(
            {
                "sector_code": code,
                "sector_name": name,
                "sector_type": str(row.get("type") or ""),
                "sector_group": str(row.get("group") or ""),
                "category": str(row.get("category") or ""),
                "source": SOURCE,
                "stocks": symbols,
                "raw_key": str(row.get("key") or ""),
                "updated_at": now,
                "stocks_updated_at": now,
            }
        )
    return docs


def _abort_checkpoint() -> None:
    try:
        from zstock.common.job_context import check_job_aborted

        check_job_aborted()
    except ImportError:
        return


async def sync_sector_from_stockdb() -> Dict[str, Any]:
    """从 stockdb 拉取全量板块快照并写入 PostgreSQL，返回同步统计。"""
    from zstock.data_management.db.connection import init_storage
    from zstock.data_management.stores import market_store

    init_storage()
    _abort_checkpoint()

    rows = await asyncio.wait_for(
        asyncio.get_running_loop().run_in_executor(None, _fetch_sector_rows),
        timeout=FETCH_TIMEOUT_SECONDS,
    )
    if not rows:
        raise RuntimeError("stockdb 板块表为空，未写入 PostgreSQL")

    docs = _normalize_docs(rows)
    if not docs:
        raise RuntimeError("stockdb 板块数据中没有有效的 code/name，未写入 PostgreSQL")

    # 单事务：upsert 本源板块 + 清理本源过期板块（级联删成员）+ 本源成员重建；
    # 只动 source=stockdb，绝不影响 xtquant 的板块与成员。
    replaced = await market_store.replace_sector_source(SOURCE, docs)

    categories = dict(Counter(doc["category"] for doc in docs))
    summary = {
        "source": SOURCE,
        "total": len(docs),
        "written": int(replaced["written"]),
        "deleted_stale": int(replaced["deleted_stale"]),
        "stocks": sum(len(doc["stocks"]) for doc in docs),
        "categories": categories,
        "synced_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    logger.info(
        "板块同步完成: 写入 %d / %d, 清理过期 %d, 成分引用 %d, 分类 %s",
        summary["written"],
        summary["total"],
        summary["deleted_stale"],
        summary["stocks"],
        categories,
    )
    return summary


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="同步 sector / sector_members（stockdb 板块快照 → PostgreSQL，source=stockdb）"
    )
    parser.parse_known_args(argv)
    return argparse.Namespace()


async def main(argv: Optional[List[str]] = None) -> int:
    from zstock.common.logging_setup import setup_logging

    setup_logging(
        "sync_sector",
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    _parse_args(argv)
    try:
        await sync_sector_from_stockdb()
        return 0
    finally:
        try:
            from zstock.data_management.db.connection import close_storage

            close_storage()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
