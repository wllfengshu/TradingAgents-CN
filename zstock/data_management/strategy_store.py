"""策略与回测结果的 Mongo CRUD（数据层）。"""
from __future__ import annotations

import copy
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from bson import ObjectId

from zstock.common.config.strategy_config import load_strategy_params

logger = logging.getLogger(__name__)

COL_STRATEGIES = "zstock_strategies"
COL_BACKTESTS = "zstock_backtests"

# active_factors 下允许写回的全部层。前三层的 momentum/reversal 是截面打分因子；
# etf/low 是 ETF 轮动与低波防御的序列算子/门槛（扁平 list、无打分权重），
# 2026-12-20 起随策略文档一起保存，生产打分只消费前三层。
ACTIVE_FACTOR_LAYERS = ("sector", "dragon", "force", "etf", "low")
SCORING_FACTOR_LAYERS = ("sector", "dragon", "force")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _oid(value: str) -> ObjectId:
    return ObjectId(str(value))


def _serialize(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not doc:
        return None
    out = dict(doc)
    if "_id" in out:
        out["id"] = str(out.pop("_id"))
    for key in ("created_at", "updated_at", "finished_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            # Motor/PyMongo 默认不带时区读回 BSON datetime（naive），但 _now()
            # 写入时存的是 UTC 时刻；不补回 tzinfo 直接 isoformat() 会丢失
            # "这是 UTC" 的信息，前端按本地时区解析就会整体偏移（2026-12-09
            # 用户反馈时间差 8 小时，根因就是这里）。
            if val.tzinfo is None:
                val = val.replace(tzinfo=timezone.utc)
            out[key] = val.isoformat()
    return out


async def ensure_strategy_indexes(db) -> None:
    await db[COL_STRATEGIES].create_index([("updated_at", -1)])
    await db[COL_STRATEGIES].create_index([("name", 1)])
    await db[COL_BACKTESTS].create_index([("strategy_id", 1), ("created_at", -1)])


def default_template_params() -> Dict[str, Any]:
    """磁盘 strategy_params.json 深拷贝，仅作新建模板。"""
    return copy.deepcopy(load_strategy_params() or {})


def count_active_factors(active_factors: Optional[Dict[str, Any]]) -> int:
    """统计截面打分层（sector/dragon/force）的因子条数。

    兼容两种形状：旧策略文档的 {momentum/reversal: [...]} 嵌套形，以及当前
    strategy_params.json 的扁平 list 形（layer_factor_list 同样兼容两者）。
    etf/low 是序列算子层，不参与"至少选一个打分因子"的保存校验，故不计数。
    """
    if not active_factors or not isinstance(active_factors, dict):
        return 0
    n = 0
    for layer in SCORING_FACTOR_LAYERS:
        layer_data = active_factors.get(layer)
        if isinstance(layer_data, list):
            n += sum(1 for e in layer_data if isinstance(e, dict) and e.get("field"))
            continue
        if not isinstance(layer_data, dict):
            continue
        for regime in ("momentum", "reversal"):
            entries = layer_data.get(regime)
            if isinstance(entries, list):
                n += len(entries)
    return n


async def create_strategy(
    db,
    *,
    name: str,
    description: str = "",
    active_factors: Optional[Dict[str, Any]] = None,
    backtest: Optional[Dict[str, Any]] = None,
    params_override: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    params = params_override if params_override is not None else default_template_params()
    params = copy.deepcopy(params)
    params["strategy_name"] = name
    if description:
        params["description"] = description
    if active_factors is not None:
        # 保留 profiles（若模板有），前端可只传部分层
        merged = copy.deepcopy(params.get("active_factors") or {})
        for layer in ACTIVE_FACTOR_LAYERS:
            if layer in active_factors:
                merged[layer] = active_factors[layer]
        if "profiles" in active_factors:
            merged["profiles"] = active_factors["profiles"]
        params["active_factors"] = merged
    if backtest:
        bt = copy.deepcopy(params.get("backtest") or {})
        bt.update(backtest)
        params["backtest"] = bt

    now = _now()
    doc = {
        "name": name,
        "description": description or params.get("description", ""),
        "params": params,
        "created_at": now,
        "updated_at": now,
    }
    result = await db[COL_STRATEGIES].insert_one(doc)
    doc["_id"] = result.inserted_id
    return _serialize(doc)  # type: ignore[return-value]


async def list_strategies(db, *, limit: int = 100) -> List[Dict[str, Any]]:
    cursor = db[COL_STRATEGIES].find({}).sort("updated_at", -1).limit(limit)
    rows = []
    async for doc in cursor:
        item = _serialize(doc)
        if item:
            # 列表不塞完整 params，只摘要
            params = item.pop("params", {}) or {}
            item["strategy_name"] = params.get("strategy_name") or item.get("name")
            item["version"] = params.get("version")
            af = params.get("active_factors") or {}
            # 截面层是 {momentum/reversal: [...]}，序列算子层（etf/low）是扁平
            # list；统一成 {层: {口径: 条数}}，前端 StrategiesPage 按层取 max。
            summary: Dict[str, Dict[str, int]] = {}
            for layer in ACTIVE_FACTOR_LAYERS:
                block = af.get(layer)
                if isinstance(block, dict):
                    summary[layer] = {
                        regime: len(entries or [])
                        for regime, entries in block.items()
                        if isinstance(entries, list)
                    }
                elif isinstance(block, list):
                    summary[layer] = {"default": len(block)}
            item["factor_summary"] = summary
            rows.append(item)
    return rows


async def get_strategy(db, strategy_id: str) -> Optional[Dict[str, Any]]:
    doc = await db[COL_STRATEGIES].find_one({"_id": _oid(strategy_id)})
    return _serialize(doc)


async def update_strategy(
    db,
    strategy_id: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    active_factors: Optional[Dict[str, Any]] = None,
    backtest: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    doc = await db[COL_STRATEGIES].find_one({"_id": _oid(strategy_id)})
    if not doc:
        return None
    body = copy.deepcopy(doc.get("params") or {})
    if params is not None:
        body = copy.deepcopy(params)
    if name is not None:
        doc["name"] = name
        body["strategy_name"] = name
    if description is not None:
        doc["description"] = description
        body["description"] = description
    if active_factors is not None:
        merged = copy.deepcopy(body.get("active_factors") or {})
        for layer in (*ACTIVE_FACTOR_LAYERS, "profiles"):
            if layer in active_factors:
                merged[layer] = active_factors[layer]
        body["active_factors"] = merged
    if backtest is not None:
        bt = copy.deepcopy(body.get("backtest") or {})
        bt.update(backtest)
        body["backtest"] = bt
    doc["params"] = body
    doc["updated_at"] = _now()
    await db[COL_STRATEGIES].replace_one({"_id": doc["_id"]}, doc)
    return _serialize(doc)


async def delete_strategy(db, strategy_id: str) -> bool:
    result = await db[COL_STRATEGIES].delete_one({"_id": _oid(strategy_id)})
    return int(result.deleted_count or 0) > 0


async def create_backtest_record(
    db,
    *,
    strategy_id: str,
    status: str = "running",
    start_date: str = "",
    end_date: str = "",
    job_id: str = "",
) -> Dict[str, Any]:
    now = _now()
    doc = {
        "strategy_id": strategy_id,
        "job_id": job_id,
        "status": status,
        "start_date": start_date,
        "end_date": end_date,
        "metrics": {},
        "equity": [],
        "error": None,
        "created_at": now,
        "finished_at": None,
    }
    result = await db[COL_BACKTESTS].insert_one(doc)
    doc["_id"] = result.inserted_id
    return _serialize(doc)  # type: ignore[return-value]


async def finish_backtest_record(
    db,
    backtest_id: str,
    *,
    status: str,
    metrics: Optional[Dict[str, Any]] = None,
    equity: Optional[List[Dict[str, Any]]] = None,
    error: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    update = {
        "status": status,
        "finished_at": _now(),
        "metrics": metrics or {},
        "equity": equity or [],
        "error": error,
    }
    await db[COL_BACKTESTS].update_one({"_id": _oid(backtest_id)}, {"$set": update})
    doc = await db[COL_BACKTESTS].find_one({"_id": _oid(backtest_id)})
    return _serialize(doc)


async def get_backtest(db, backtest_id: str) -> Optional[Dict[str, Any]]:
    doc = await db[COL_BACKTESTS].find_one({"_id": _oid(backtest_id)})
    return _serialize(doc)


async def list_backtests(
    db,
    *,
    strategy_id: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    query: Dict[str, Any] = {}
    if strategy_id:
        query["strategy_id"] = strategy_id
    cursor = db[COL_BACKTESTS].find(query).sort("created_at", -1).limit(limit)
    rows = []
    async for doc in cursor:
        item = _serialize(doc)
        if item:
            # 列表省略长 equity
            item.pop("equity", None)
            rows.append(item)
    return rows
