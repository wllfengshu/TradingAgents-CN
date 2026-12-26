from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from web.backend.deps import get_db
from web.backend.job_store import Job, job_store
from zstock.data_management import strategy_store as store

router = APIRouter(prefix="/api/strategies", tags=["strategies"])

# 网页回测最长日历跨度：更长区间一次预加载 M3/M4 易把进程内存打爆。
_MAX_BACKTEST_DAYS = 366


def _parse_backtest_range(start: str, end: str) -> Tuple[str, str]:
    try:
        s = datetime.strptime(start.strip()[:10], "%Y-%m-%d").date()
        e = datetime.strptime(end.strip()[:10], "%Y-%m-%d").date()
    except ValueError as ex:
        raise HTTPException(400, f"日期格式无效: {ex}") from ex
    if e < s:
        raise HTTPException(400, "结束日期不能早于开始日期")
    today = datetime.now(timezone(timedelta(hours=8))).date()
    if e > today:
        e = today
    days = (e - s).days
    if days > _MAX_BACKTEST_DAYS:
        raise HTTPException(
            400,
            f"网页回测区间最长 {_MAX_BACKTEST_DAYS} 天（当前 {days} 天），请缩短后再试",
        )
    return s.isoformat(), e.isoformat()


class StrategyCreate(BaseModel):
    name: str = Field(..., min_length=1)
    description: str = ""
    active_factors: Optional[Dict[str, Any]] = None
    backtest: Optional[Dict[str, Any]] = None


class StrategyUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    active_factors: Optional[Dict[str, Any]] = None
    backtest: Optional[Dict[str, Any]] = None
    params: Optional[Dict[str, Any]] = None


class BacktestRequest(BaseModel):
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    use_precomputed: bool = True
    universe_mode: str = Field(default="funnel", description="full | prefilter | funnel")


@router.get("/default-template")
async def default_template():
    params = store.default_template_params()
    return {
        "strategy_name": params.get("strategy_name"),
        "description": params.get("description"),
        "version": params.get("version"),
        "active_factors": params.get("active_factors") or {},
        "backtest": params.get("backtest") or {},
        "params": params,
    }


@router.get("")
async def list_strategies(db=Depends(get_db)):
    await store.ensure_strategy_indexes(db)
    return {"items": await store.list_strategies(db)}


def _require_at_least_one_factor(active_factors: Optional[Dict[str, Any]]) -> None:
    if store.count_active_factors(active_factors) < 1:
        raise HTTPException(400, "至少选择一个因子后再保存")


@router.post("")
async def create_strategy(body: StrategyCreate, db=Depends(get_db)):
    await store.ensure_strategy_indexes(db)
    # 显式传入空组合时拒绝；未传则走模板（模板本身需含因子）
    if body.active_factors is not None:
        _require_at_least_one_factor(body.active_factors)
    else:
        _require_at_least_one_factor(
            (store.default_template_params().get("active_factors") or {})
        )
    doc = await store.create_strategy(
        db,
        name=body.name.strip(),
        description=body.description or "",
        active_factors=body.active_factors,
        backtest=body.backtest,
    )
    return doc


@router.get("/{strategy_id}")
async def get_strategy(strategy_id: str, db=Depends(get_db)):
    doc = await store.get_strategy(db, strategy_id)
    if not doc:
        raise HTTPException(404, "策略不存在")
    return doc


@router.put("/{strategy_id}")
async def update_strategy(strategy_id: str, body: StrategyUpdate, db=Depends(get_db)):
    if body.active_factors is not None:
        _require_at_least_one_factor(body.active_factors)
    elif body.params is not None:
        _require_at_least_one_factor(body.params.get("active_factors") or {})
    doc = await store.update_strategy(
        db,
        strategy_id,
        name=body.name,
        description=body.description,
        active_factors=body.active_factors,
        backtest=body.backtest,
        params=body.params,
    )
    if not doc:
        raise HTTPException(404, "策略不存在")
    return doc


@router.delete("/{strategy_id}")
async def delete_strategy(strategy_id: str, db=Depends(get_db)):
    ok = await store.delete_strategy(db, strategy_id)
    if not ok:
        raise HTTPException(404, "策略不存在")
    return {"ok": True}


@router.post("/{strategy_id}/backtest")
async def run_backtest(strategy_id: str, body: BacktestRequest, db=Depends(get_db)):
    strategy = await store.get_strategy(db, strategy_id)
    if not strategy:
        raise HTTPException(404, "策略不存在")
    params = dict(strategy.get("params") or {})
    bt_cfg = dict(params.get("backtest") or {})
    start_raw = body.start_date or bt_cfg.get("start_date") or "2024-01-01"
    end_raw = body.end_date or bt_cfg.get("end_date") or "2024-12-31"
    start, end = _parse_backtest_range(str(start_raw), str(end_raw))
    bt_cfg["start_date"] = start
    bt_cfg["end_date"] = end
    universe_mode = str(body.universe_mode or "funnel").strip().lower()
    if universe_mode not in ("full", "prefilter", "funnel"):
        raise HTTPException(400, f"不支持的 universe_mode: {body.universe_mode!r}")
    bt_cfg["universe_mode"] = universe_mode
    params["backtest"] = bt_cfg
    params["universe_mode"] = universe_mode

    record = await store.create_backtest_record(
        db,
        strategy_id=strategy_id,
        status="running",
        start_date=start,
        end_date=end,
    )
    backtest_id = record["id"]

    async def _run(job: Job):
        from web.backend.action_log import action_log

        # 与 CLI backtester 共用脚本名和目录 logs/backtester/<日期>.log；
        # 走统一 action_log，日志只写本脚本文件且按天归档。
        with action_log("backtester", "策略回测") as log_path:
            job_store.log(job.id, f"日志文件: {log_path}")
            return await _run_backtest(job, log_path)

    async def _run_backtest(job: Job, log_path) -> dict:
        from zstock.common.utils.db_utils import get_database
        from zstock.strategy_management.script.backtester import Backtester

        job_store.log(
            job.id,
            f"回测 {start} ~ {end} strategy={strategy_id} universe={universe_mode}",
        )

        # 隔离线程已通过 ContextVar 注入 Mongo；勿再 init/碰全局 db_manager。
        capital = float(bt_cfg.get("initial_capital") or 10_000_000)
        fee = float(bt_cfg.get("fee_rate") or 0.0015)
        stamp_tax = float(bt_cfg.get("stamp_tax") or 0.0005)
        rebalance = bt_cfg.get("rebalance_freq")
        bt = Backtester(initial_capital=capital, fee_rate=fee)
        bt.stamp_tax = stamp_tax
        bt.strategy._turnover_controller.stamp_tax = stamp_tax
        try:
            # Web 路径限流，避免 OHLCV 扇出压垮 Mongo
            result = await bt.run_real_data(
                start,
                end,
                use_precomputed_factors=body.use_precomputed,
                rebalance_freq=int(rebalance) if rebalance is not None else None,
                strategy_config=params,
                save_outputs=False,
                verbose=False,
                ohlcv_query_concurrency=2,
                ohlcv_batch_size=40,
            )
        except Exception as e:
            await store.finish_backtest_record(
                get_database(),
                backtest_id,
                status="error",
                error=str(e),
            )
            raise

        equity: List[Dict[str, Any]] = []
        for dt, val in result.equity_curve.items():
            equity.append({"date": str(dt), "equity": float(val)})
        metrics = {
            k: (float(v) if isinstance(v, (int, float)) else v)
            for k, v in (result.metrics or {}).items()
        }
        await store.finish_backtest_record(
            get_database(),
            backtest_id,
            status="ok",
            metrics=metrics,
            equity=equity,
        )
        job_store.log(job.id, f"完成 backtest_id={backtest_id}")
        return {"backtest_id": backtest_id, "metrics": metrics, "log_file": str(log_path)}

    job = await job_store.run(
        "backtest",
        _run,
        message=f"策略回测 {strategy.get('name')}",
        isolated=True,
    )
    from zstock.common.utils import db_utils as db_module

    await db_module.db_manager.init_mongodb()
    await db_module.db_manager.mongo_db[store.COL_BACKTESTS].update_one(
        {"_id": store._oid(backtest_id)},
        {"$set": {"job_id": job.id}},
    )
    return {"job_id": job.id, "backtest_id": backtest_id, "status": job.status}
