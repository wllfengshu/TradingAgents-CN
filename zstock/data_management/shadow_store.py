"""影子账快照 / 调仓回执存取（同步接口，PostgreSQL）。

2026-12-27 起后端为 PostgreSQL（表 ``shadow_snapshots`` / ``shadow_receipts``，
DDL 见 ``db/schema/001_init.sql``，查询实现在 ``stores/shadow_store.py``）。

对外接口（全部同步，签名稳定，失败仍返回 False / {} / []）：
    save_snapshot / load_snapshot / list_snapshots / latest_snapshot /
    previous_snapshot / save_receipt / load_receipt / list_receipts /
    delete_receipts / patch_receipt

为什么保留同步接口：7 个读写点里多数是同步函数（collectors / _base / routers /
performance / orders），且被 job 脚本的线程池 + asyncio.run 隔离循环调用。
PG 连接池是线程安全的同步池，任何线程直接调用即可，没有事件循环约束。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from zstock.data_management.stores import shadow_store as _store

logger = logging.getLogger(__name__)


class SnapshotReadError(RuntimeError):
    """影子账读库失败。不能当成「快照不存在」。"""


# ---------------- 快照 ----------------

def save_snapshot(payload: Dict[str, Any], db: Any = None) -> bool:
    """按 trade_date upsert 一份影子账快照；返回是否成功。

    ``db`` 为过渡兼容参数，已忽略（PG 由连接池提供连接）。
    """
    day = str(payload.get("trade_date") or "").strip()[:10]
    if not day:
        logger.error("影子账快照缺 trade_date，拒写")
        return False
    try:
        _store.save_snapshot_sync(payload)
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("影子账快照写库失败 %s: %s", day, e)
        return False


def load_snapshot(day: str, db: Any = None) -> Dict[str, Any]:
    """按交易日读一份快照。不存在返回空 dict；读库失败抛 SnapshotReadError。"""
    key = str(day or "").strip()[:10]
    if not key:
        return {}
    try:
        return _store.load_snapshot_sync(key) or {}
    except Exception as e:  # noqa: BLE001
        logger.error("影子账快照读库失败 %s: %s", key, e)
        raise SnapshotReadError(f"影子账快照读库失败 {key}: {e}") from e


def list_snapshots(db: Any = None) -> List[Dict[str, Any]]:
    """按 trade_date 升序返回全部快照。读库失败抛 SnapshotReadError。"""
    try:
        return _store.list_snapshots_sync()
    except Exception as e:  # noqa: BLE001
        logger.error("影子账快照列表读库失败: %s", e)
        raise SnapshotReadError(f"影子账快照列表读库失败: {e}") from e


def latest_snapshot(before: Optional[str] = None, db: Any = None) -> Dict[str, Any]:
    """最新一份快照；before 给定时只取严格早于该日的（补跑防未来数据）。"""
    try:
        return _store.latest_snapshot_sync(before=before) or {}
    except Exception as e:  # noqa: BLE001
        logger.error("影子账最新快照读库失败: %s", e)
        raise SnapshotReadError(f"影子账最新快照读库失败: {e}") from e


def previous_snapshot(day: str, db: Any = None) -> Dict[str, Any]:
    """严格早于 day 的最近一份快照（供影子账持仓延续性）。"""
    return latest_snapshot(before=day, db=db)


# ---------------- 调仓回执 ----------------

def save_receipt(payload: Dict[str, Any], db: Any = None) -> bool:
    """按 snapshot_date upsert 一份调仓回执；返回是否成功。"""
    day = str(payload.get("snapshot_date") or "").strip()[:10]
    if not day:
        logger.error("调仓回执缺 snapshot_date，拒写")
        return False
    try:
        _store.save_receipt_sync(payload)
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("调仓回执写库失败 %s: %s", day, e)
        return False


def load_receipt(day: str, db: Any = None) -> Dict[str, Any]:
    """按快照交易日读回执；不存在/异常返回空 dict。"""
    key = str(day or "").strip()[:10]
    if not key:
        return {}
    try:
        return _store.load_receipt_sync(key) or {}
    except Exception as e:  # noqa: BLE001
        logger.error("调仓回执读库失败 %s: %s", key, e)
        return {}


def list_receipts(db: Any = None) -> List[Dict[str, Any]]:
    """按 snapshot_date 升序返回全部回执。"""
    try:
        return _store.list_receipts_sync()
    except Exception as e:  # noqa: BLE001
        logger.error("调仓回执列表读库失败: %s", e)
        return []


def delete_receipts(day: str, db: Any = None) -> int:
    """删除某日相关回执（重跑盘中任务前清理用）；返回删除条数，出错返回 0。"""
    try:
        return _store.delete_receipts_sync(day)
    except Exception as e:  # noqa: BLE001
        logger.error("调仓回执删除失败 %s: %s", day, e)
        return 0


def patch_receipt(day: str, fields: Dict[str, Any], db: Any = None) -> bool:
    """按 snapshot_date 局部合并回执字段（对应旧 ``$set`` + upsert）。

    给 ``shadow_rebalance`` 盘后回填用：只写 ``postmarket_by_code`` /
    ``postmarket_at`` 等字段，不覆盖早盘已写的 by_code / status / executed_at。
    """
    key = str(day or "").strip()[:10]
    if not key:
        return False
    try:
        _store.patch_receipt_sync(key, fields)
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("调仓回执局部更新失败 %s: %s", key, e)
        return False
