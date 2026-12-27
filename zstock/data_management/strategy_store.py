"""策略与回测记录的存取（PostgreSQL）。

存储实现在 ``stores/strategy_store.py``（表 ``strategies`` / ``backtests``），
本模块保留原对外函数签名与返回结构：
- 返回 dict 的 ``id`` 为字符串（不再是 ObjectId，但外观/用法一致：不透明字符串）。
- 时间字段统一 UTC 带 ``+00:00`` 的 ISO 字符串（前端按 UTC 解析，不再偏 8 小时）。
- 列表摘要：``list_strategies`` 不带完整 ``params``，改出 ``strategy_name`` /
  ``version`` / ``factor_summary``；``list_backtests`` 省略 ``equity``。
- ``db`` 参数为过渡兼容保留，已忽略（PG 连接由连接池提供）。
"""
from __future__ import annotations

import copy
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from zstock.common.config.strategy_config import load_strategy_params
from zstock.data_management.stores import strategy_store as pg_store

logger = logging.getLogger(__name__)

# active_factors 下允许写回的全部层。各层统一为扁平 list（与 strategy_params.json
# 同构）；前三层的条目带 weight/polarity 是截面打分因子，etf/low 是 ETF 轮动与
# 低波防御的序列算子/门槛（无打分权重），生产打分只消费前三层。
ACTIVE_FACTOR_LAYERS = ("sector", "dragon", "force", "etf", "low")
SCORING_FACTOR_LAYERS = ("sector", "dragon", "force")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def ensure_strategy_indexes(db=None) -> None:
    """索引由 ``db/schema/002_indexes.sql`` 管理；保留空实现兼容启动钩子调用。"""
    return None


def default_template_params() -> Dict[str, Any]:
    """磁盘 strategy_params.json 深拷贝，仅作新建模板。"""
    return copy.deepcopy(load_strategy_params() or {})


def count_active_factors(active_factors: Optional[Dict[str, Any]]) -> int:
    """统计截面打分层（sector/dragon/force）的因子条数。

    active_factors 各层统一为扁平 list。etf/low 是序列算子层，不参与
    "至少选一个打分因子"的保存校验，故不计数。
    """
    if not active_factors or not isinstance(active_factors, dict):
        return 0
    n = 0
    for layer in SCORING_FACTOR_LAYERS:
        layer_data = active_factors.get(layer)
        if isinstance(layer_data, list):
            n += sum(1 for e in layer_data if isinstance(e, dict) and e.get("field"))
    return n


def _merge_active_factors(
    body: Dict[str, Any], active_factors: Dict[str, Any]
) -> None:
    """把 active_factors 按层合并进 params 体（只覆盖传入的层）。"""
    merged = copy.deepcopy(body.get("active_factors") or {})
    for layer in ACTIVE_FACTOR_LAYERS:
        if layer in active_factors:
            merged[layer] = active_factors[layer]
    body["active_factors"] = merged


def _summarize(item: Dict[str, Any]) -> Dict[str, Any]:
    """列表摘要：去掉完整 params，改出 strategy_name/version/factor_summary。"""
    params = item.pop("params", {}) or {}
    item["strategy_name"] = params.get("strategy_name") or item.get("name")
    item["version"] = params.get("version")
    af = params.get("active_factors") or {}
    # 各层统一为扁平 list；摘要成 {层: {"default": 条数}}，
    # 前端 StrategiesPage 按层取条数。
    summary: Dict[str, Dict[str, int]] = {}
    for layer in ACTIVE_FACTOR_LAYERS:
        block = af.get(layer)
        if isinstance(block, list):
            summary[layer] = {"default": len(block)}
    item["factor_summary"] = summary
    return item


async def create_strategy(
    db=None,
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
        merged = copy.deepcopy(params.get("active_factors") or {})
        for layer in ACTIVE_FACTOR_LAYERS:
            if layer in active_factors:
                merged[layer] = active_factors[layer]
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
    return await pg_store.insert_strategy(doc)


async def list_strategies(db=None, *, limit: int = 100) -> List[Dict[str, Any]]:
    items = await pg_store.list_strategies(limit=limit)
    return [_summarize(item) for item in items]


async def get_strategy(db=None, strategy_id: str = "") -> Optional[Dict[str, Any]]:
    return await pg_store.get_strategy(strategy_id)


async def update_strategy(
    db=None,
    strategy_id: str = "",
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    active_factors: Optional[Dict[str, Any]] = None,
    backtest: Optional[Dict[str, Any]] = None,
    params: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    doc = await pg_store.get_strategy(strategy_id)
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
        _merge_active_factors(body, active_factors)
    if backtest is not None:
        bt = copy.deepcopy(body.get("backtest") or {})
        bt.update(backtest)
        body["backtest"] = bt
    doc["params"] = body
    doc["updated_at"] = _now()
    return await pg_store.replace_strategy(strategy_id, doc)


async def delete_strategy(db=None, strategy_id: str = "") -> bool:
    return await pg_store.delete_strategy(strategy_id)


async def create_backtest_record(
    db=None,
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
    return await pg_store.insert_backtest(doc)


async def finish_backtest_record(
    db=None,
    backtest_id: str = "",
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
    return await pg_store.update_backtest(backtest_id, update)


async def attach_backtest_job(db=None, backtest_id: str = "", job_id: str = "") -> Optional[Dict[str, Any]]:
    """回填回测记录关联的 job_id（记录先建、job 后提交，原先用 update_one 单独补写）。"""
    return await pg_store.update_backtest(backtest_id, {"job_id": job_id})


async def get_backtest(db=None, backtest_id: str = "") -> Optional[Dict[str, Any]]:
    return await pg_store.get_backtest(backtest_id)


async def list_backtests(
    db=None,
    *,
    strategy_id: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    items = await pg_store.list_backtests(strategy_id=strategy_id, limit=limit)
    for item in items:
        item.pop("equity", None)  # 列表省略长 equity
    return items
