"""影子账快照 / 调仓回执的 MongoDB 存储层（同步接口）。

2026-12-19：影子账从磁盘 JSON 迁到 MongoDB。原来数据散落在
    zstock/strategy_management/script/output/shadow/<trade_date>.json
    web/backend/job_scripts/output/rebalance/<snapshot_date>.json
两类文件里，读写端各自解析、排序、容错，逻辑重复；迁库后统一到这里。

为什么用同步 pymongo 而不是 motor：
    7 个读写点里多数是同步函数（collectors / _base / routers / performance /
    orders），且被 job 脚本的线程池 + asyncio.run 隔离循环调用。同步函数里
    没法 await motor，跨 event loop 又会报 "attached to a different loop"。
    pymongo 同步客户端无 event loop 约束，任务线程/Web 线程都能直接用。

集合与幂等：
    zstock_shadow_snapshots  以 trade_date 为 _id，一次 upsert 覆盖同日快照。
    zstock_shadow_receipts   以 snapshot_date 为 _id，一次 upsert 覆盖同日回执。
两个集合都由本模块懒建索引，不需要调用方 init。

对外接口（全部同步，db 可注入以便测试用 FakeDB）：
    save_snapshot / load_snapshot / list_snapshots / latest_snapshot /
    previous_snapshot / save_receipt / load_receipt
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from pymongo import MongoClient

from zstock.common.utils.db_utils import _mongo_settings

logger = logging.getLogger(__name__)

COL_SNAPSHOTS = "zstock_shadow_snapshots"
COL_RECEIPTS = "zstock_shadow_receipts"

# 懒加载的同步单例客户端：pymongo.MongoClient 线程安全、自带连接池，
# 进程内复用一个即可；不在 import 时连接，避免无 DB 环境（部分单测）import 失败。
_client: Optional[MongoClient] = None
_db_name: Optional[str] = None
# 测试注入点：非 None 时优先返回它（内存 FakeDB），无需真实 Mongo。
_db_override: Any = None


def _get_db() -> Any:
    """返回同步 MongoDB 数据库句柄。测试可通过 _db_override 注入内存 FakeDB。"""
    global _client, _db_name
    if _db_override is not None:
        return _db_override
    if _client is None:
        cfg = _mongo_settings()
        _db_name = str(cfg["database"])
        _client = MongoClient(
            cfg["uri"],
            serverSelectionTimeoutMS=int(cfg["server_selection_timeout_ms"]),
            connectTimeoutMS=int(cfg["connect_timeout_ms"]),
            socketTimeoutMS=int(cfg["socket_timeout_ms"]),
        )
    return _client[_db_name]


def get_sync_database() -> Any:
    """供其它同步消费方复用同一个 pymongo 句柄（无事件循环约束）。

    盘前体检等工作线程里再起 asyncio.run 的场景不能用 Motor 全局客户端——
    它绑定 Web 后端主循环，跨 loop 查询会抛异常。同步 pymongo 没有这个限制。
    """
    return _get_db()


def _strip_id(doc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not doc:
        return {}
    out = dict(doc)
    out.pop("_id", None)
    return out


# ---------------- 快照 ----------------

def save_snapshot(payload: Dict[str, Any], db: Any = None) -> bool:
    """按 trade_date upsert 一份影子账快照；返回是否成功。"""
    day = str(payload.get("trade_date") or "").strip()[:10]
    if not day:
        logger.warning("影子账快照缺 trade_date，拒写")
        return False
    doc = dict(payload)
    doc["_id"] = day
    try:
        (db or _get_db())[COL_SNAPSHOTS].replace_one({"_id": day}, doc, upsert=True)
        return True
    except Exception as e:
        logger.error("影子账快照写库失败 %s: %s", day, e)
        return False


def load_snapshot(day: str, db: Any = None) -> Dict[str, Any]:
    """按交易日读一份快照；不存在/异常返回空 dict。"""
    key = str(day or "").strip()[:10]
    if not key:
        return {}
    try:
        return _strip_id((db or _get_db())[COL_SNAPSHOTS].find_one({"_id": key}))
    except Exception as e:
        logger.warning("影子账快照读库失败 %s: %s", key, e)
        return {}


def list_snapshots(db: Any = None) -> List[Dict[str, Any]]:
    """按 trade_date 升序返回全部快照（调用方自行决定倒序展示）。"""
    try:
        cursor = (db or _get_db())[COL_SNAPSHOTS].find({}).sort("_id", 1)
        return [_strip_id(d) for d in cursor]
    except Exception as e:
        logger.warning("影子账快照列表读库失败: %s", e)
        return []


def latest_snapshot(before: Optional[str] = None, db: Any = None) -> Dict[str, Any]:
    """最新一份快照；before 给定时只取严格早于该日的（补跑防未来数据）。"""
    query: Dict[str, Any] = {}
    if before:
        query["_id"] = {"$lt": str(before).strip()[:10]}
    try:
        doc = (db or _get_db())[COL_SNAPSHOTS].find_one(query, sort=[("_id", -1)])
        return _strip_id(doc)
    except Exception as e:
        logger.warning("影子账最新快照读库失败: %s", e)
        return {}


def previous_snapshot(day: str, db: Any = None) -> Dict[str, Any]:
    """严格早于 day 的最近一份快照（供影子账持仓延续性）。"""
    return latest_snapshot(before=day, db=db)


# ---------------- 调仓回执 ----------------

def save_receipt(payload: Dict[str, Any], db: Any = None) -> bool:
    """按 snapshot_date upsert 一份调仓回执；返回是否成功。"""
    day = str(payload.get("snapshot_date") or "").strip()[:10]
    if not day:
        return False
    doc = dict(payload)
    doc["_id"] = day
    try:
        (db or _get_db())[COL_RECEIPTS].replace_one({"_id": day}, doc, upsert=True)
        return True
    except Exception as e:
        logger.error("调仓回执写库失败 %s: %s", day, e)
        return False


def load_receipt(day: str, db: Any = None) -> Dict[str, Any]:
    """按快照交易日读回执；不存在/异常返回空 dict。"""
    key = str(day or "").strip()[:10]
    if not key:
        return {}
    try:
        return _strip_id((db or _get_db())[COL_RECEIPTS].find_one({"_id": key}))
    except Exception as e:
        logger.warning("调仓回执读库失败 %s: %s", key, e)
        return {}


def list_receipts(db: Any = None) -> List[Dict[str, Any]]:
    """按 snapshot_date 升序返回全部回执。"""
    try:
        cursor = (db or _get_db())[COL_RECEIPTS].find({}).sort("_id", 1)
        return [_strip_id(d) for d in cursor]
    except Exception as e:
        logger.warning("调仓回执列表读库失败: %s", e)
        return []
