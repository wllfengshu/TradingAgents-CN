from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from web.backend.deps import get_db
from web.backend.job_store import Job, job_store
from web.backend.manual_task_runs import TASK_ACTIONS, TASK_LABELS, TASK_LOG_NAME
from zstock.data_management.query_service import (
    COL_CAPITAL_FLOW,
    COL_FACTOR_DRAGON,
    COL_FACTOR_FORCE,
    COL_FACTOR_MARKET,
    COL_FACTOR_SECTOR,
    COL_OHLCV,
    COL_SECTOR,
    COL_STOCK_INFO,
)

router = APIRouter(prefix="/api/data", tags=["data"])

_SHANGHAI_TZ = timezone(timedelta(hours=8))


def _shanghai_now() -> datetime:
    """上海时间的 naive datetime，交易日/日期区间统一口径。"""
    return datetime.now(_SHANGHAI_TZ).replace(tzinfo=None)

_WATCH = [
    COL_STOCK_INFO,
    COL_OHLCV,
    COL_CAPITAL_FLOW,
    COL_SECTOR,
    COL_FACTOR_MARKET,
    COL_FACTOR_SECTOR,
    COL_FACTOR_DRAGON,
    COL_FACTOR_FORCE,
    "zstock_strategies",
    "zstock_backtests",
    "zstock_orders",
    "zstock_jobs",
    "zstock_factor_evals",
]

_OHLCV_ACTIONS = {
    "ohlcv": "1d",
    "ohlcv_1d": "1d",
    "ohlcv_5m": "5m",
    "ohlcv_1m": "1m",
}

_ACTIONS = {
    *_OHLCV_ACTIONS,
    "ohlcv_index",
    "capital_flow",
    "lhb",
    "sector",
    "precompute",
    "nightly",
    "factor_eval",
    "overnight_backtest",
    "light_detector",
    "volatility_detector",
    # 「因子 / 流水线（手动）」按结束日期跑 4 个定时任务（见 manual_task_runs.py）
    *TASK_ACTIONS,
}


class TriggerBody(BaseModel):
    action: str
    sync_days: int = 15
    factor_days: int = 5
    lookback: int = 120
    start: Optional[str] = None
    end: Optional[str] = None
    years: Optional[str] = None
    period: int = 5
    plot: bool = False
    skip_precompute: bool = False
    skip_eval: bool = False
    skip_grid: bool = True
    max_combinations: int = 80
    space: str = "wide"
    eval_year: Optional[int] = Field(default=None, description="overnight_backtest --year")
    layer: Optional[str] = Field(default=None, description="factor_eval 单层")
    field: Optional[str] = Field(default=None, description="factor_eval 单因子字段")
    universe_mode: str = Field(
        default="funnel",
        description="factor_eval 宇宙: full | prefilter | funnel",
    )


# 2026-12-11 新增：之前这些异步任务点"详情"只能看到 job.logs（受条数
# 上限约束），完整记录只能靠人去猜日志文件在哪。这里给每个 action 一个
# 固定的日志文件夹名——尽量和脚本自己的 CLI 用的名字一致（precompute_
# factors/factor_evaluation/run_light_detector 的 CLI
# main() 本身也用这个名字 setup_logging，attach_file_log 的去重判断按
# 完整路径匹配，同名同天会落到同一份文件，不会各写各的）；nightly 这里特意
# 和 nightly_2000.py 用同一个 "nightly_2000"，两条触发路径（页面
# 自选区间 vs 调度器默认区间）共用同一份当天日志。
_ACTION_LOG_NAME = {
    "ohlcv": "sync_ohlcv",
    "ohlcv_1d": "sync_ohlcv",
    "ohlcv_5m": "sync_ohlcv",
    "ohlcv_1m": "sync_ohlcv",
    "ohlcv_index": "sync_ohlcv",
    "capital_flow": "sync_capital_flow",
    "lhb": "sync_lhb",
    "sector": "sync_sector",
    "precompute": "precompute_factors",
    "nightly": "nightly_2000",
    "factor_eval": "factor_evaluation",
    "overnight_backtest": "overnight_backtest",
    "light_detector": "run_light_detector",
    "volatility_detector": "run_volatility_detector",
    # 手动按结束日跑的 4 个任务共用各自调度器的日志名，不另起文件夹。
    **TASK_LOG_NAME,
}


def _default_range(days: int) -> tuple[str, str]:
    end = _shanghai_now().strftime("%Y-%m-%d")
    start = (_shanghai_now() - timedelta(days=max(1, days))).strftime("%Y-%m-%d")
    return start, end


# 页面按钮/任务名（仅用于日志起止行的可读标题；落盘目录仍用脚本名）。
_ACTION_TITLE = {
    "ohlcv": "同步日线",
    "ohlcv_1d": "同步日线",
    "ohlcv_5m": "同步 5 分钟",
    "ohlcv_1m": "同步 1 分钟",
    "ohlcv_index": "同步指数",
    "capital_flow": "同步资金流",
    "lhb": "同步龙虎榜",
    "sector": "同步板块成分",
    "precompute": "区间预计算因子",
    "nightly": "区间夜间计算任务（无预计算）",
    "factor_eval": "因子测评（当前区间）",
    "overnight_backtest": "隔夜回测（跳过网格）",
    "light_detector": "市场灯色检测",
    "volatility_detector": "市场波动检测",
    **TASK_LABELS,
}


async def _attach_log_and_run(
    job: Job, action: str, dispatch, *, trade_date: Optional[str] = None
) -> Any:
    """给一次 trigger_sync 任务挂上按天日志文件，再跑真正的 dispatch。

    统一走 action_log：所有手动触发动作（不只 4 个「结束时间」任务）都会
    设置 active log script，使该动作期间的日志只写入自己的日志文件，不与
    并发的定时任务/其它手动动作串日志；同时负责清理该脚本过期日期的旧
    handler，跨天后不会重复写入历史文件。

    ``trade_date`` 只对 4 个「（结束时间）」手动任务生效：它们跑的是所选
    交易日而非运行当天，日志落进 logs/<log_name>/<trade_date>.log。
    """
    from web.backend.action_log import action_log

    name = _ACTION_LOG_NAME.get(action, f"data_{action}")
    title = _ACTION_TITLE.get(action) or action
    with action_log(
        name, title, day=trade_date if action in TASK_ACTIONS else None
    ) as log_path:
        job_store.log(job.id, f"日志文件: {log_path}")
        result = await dispatch(job)
    if isinstance(result, dict):
        result.setdefault("log_file", str(log_path))
    return result

async def run_nightly_range_no_precompute(
    start: str,
    end: str,
    *,
    sync_days: int = 15,
    factor_days: int = 5,
    lookback: int = 120,
    db: Any = None,
    log=None,
) -> Dict[str, Any]:
    """区间内每个交易日各跑一遍 20:00 夜间计算任务，**跳过因子预计算**。

    与「25:00 夜间计算任务（结束时间）」按钮、定时夜跑共用同一套
    nightly_pipeline：数据更新、行情/资金流/龙虎榜同步、影子账、完整性抽查
    全部照常，唯独第 4 步因子预计算用 ``--skip-factors`` 跳过（该开关跳过时
    不计入 critical_errors，影子账等后续步骤不受影响）。区别只在调度方式：
    这里是"逐个交易日各跑一遍"，每次 start=end=当日，让每遍夜跑只产出当日
    的影子账，而不是把整个区间当作一遍夜跑的窗口。

    交易日从行情库 distinct 得到（只跑有行情的交易日，周末/停牌日不空跑）。
    某一天失败只记进 failed_days 并继续下一天，和夜跑本身的 fail-soft 一致；
    全部成功才 ok=True，方便页面一眼看出哪几天需要补跑。
    """
    from zstock.data_management.script.nightly_pipeline import _parse_args, run_nightly

    def _log(line: str) -> None:
        if log:
            log(line)

    # 交易日列表：优先用传入 db，否则用当前隔离会话注入的库。
    if db is None:
        from zstock.common.utils.db_utils import get_database

        db = get_database()
    days = await db[COL_OHLCV].distinct(
        "trade_date", {"period": "D", "trade_date": {"$gte": start, "$lte": end}}
    )
    trade_days = sorted(str(d)[:10] for d in days if d)
    if not trade_days:
        raise RuntimeError(
            f"区间 {start}~{end} 内没有交易日行情，无法逐日跑夜间计算任务"
            "（请先同步该区间行情，或改用「区间预计算因子」）"
        )

    _log(
        f"区间夜间计算任务（无预计算）：{len(trade_days)} 个交易日 "
        f"{trade_days[0]}~{trade_days[-1]}，逐日跑夜跑并跳过因子预计算"
    )
    succeeded: List[str] = []
    failed_days: List[Dict[str, Any]] = []
    for day in trade_days:
        argv = [
            "--start",
            day,
            "--end",
            day,
            "--sync-days",
            str(sync_days),
            "--factor-days",
            str(factor_days),
            "--lookback",
            str(lookback),
            "--skip-factors",
        ]
        _log(f"[{day}] nightly_pipeline {' '.join(argv)}")
        args = _parse_args(argv)
        code = await run_nightly(args)
        if code == 0:
            succeeded.append(day)
            _log(f"[{day}] 夜跑完成")
        else:
            from zstock.common.job_context import StepFailures

            # 夜跑已统一 failed_steps（中文步号 + 步骤名 + 原因），优先展示它，
            # 兼容旧 args.errors Only 的调用路径。
            detail = StepFailures.format_detail(getattr(args, "failed_steps", None))
            if not detail:
                detail = "；".join(getattr(args, "errors", None) or [])
            failed_days.append({"trade_date": day, "errors": detail or f"退出码 {code}"})
            _log(f"[{day}] 夜跑失败：{detail or f'退出码 {code}'}")

    return {
        "ok": not failed_days,
        "start": start,
        "end": end,
        "trade_days": len(trade_days),
        "succeeded": len(succeeded),
        "failed_days": failed_days,
        "skip_precompute": True,
    }


_STYLE_OUT = (
    Path(__file__).resolve().parents[3]
    / "zstock"
    / "strategy_management"
    / "script"
    / "output"
)
_VOL_FILES = frozenset({"volatility_detection.csv", "volatility_detection.png"})
_LIGHT_FILES = frozenset({"light_detection.csv", "light_detection.png"})


@router.get("/light-runs/latest")
async def latest_light_run():
    """最近一次灯色检测落盘目录摘要。和 latest_style_run 同一个模式，只是
    产物文件名/字段改成灯色（grade: green/yellow/red）。"""
    if not _STYLE_OUT.is_dir():
        raise HTTPException(404, "尚无灯色检测产物")
    dirs = sorted(
        [p for p in _STYLE_OUT.iterdir() if p.is_dir() and re.fullmatch(r"\d{8}_\d{6}", p.name)],
        key=lambda p: p.name,
        reverse=True,
    )
    for d in dirs:
        csv_path = d / "light_detection.csv"
        if not csv_path.is_file():
            continue
        counts = {"green": 0, "yellow": 0, "red": 0}
        preview: List[Dict[str, Any]] = []
        latest: Dict[str, Any] = {}
        try:
            import csv

            with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            for row in rows:
                grade = str(row.get("grade") or "yellow")
                counts[grade] = int(counts.get(grade, 0)) + 1
            if rows:
                latest = {
                    "trade_date": rows[-1].get("trade_date"),
                    "grade": rows[-1].get("grade"),
                    "trend_gap": rows[-1].get("trend_gap"),
                    "score": rows[-1].get("score"),
                }
                preview = [
                    {
                        "trade_date": r.get("trade_date"),
                        "grade": r.get("grade"),
                        "trend_gap": r.get("trend_gap"),
                        "score": r.get("score"),
                    }
                    for r in rows[-15:]
                ]
        except Exception as e:
            raise HTTPException(500, f"读取 CSV 失败: {e}") from e
        plot_name = "light_detection.png" if (d / "light_detection.png").is_file() else None
        return {
            "ok": True,
            "kind": "light_detector",
            "run_id": d.name,
            "csv_name": "light_detection.csv",
            "plot_name": plot_name,
            "total_days": sum(counts.values()),
            "grade_counts": counts,
            "latest": latest,
            "preview": preview,
        }
    raise HTTPException(404, "尚无灯色检测产物")


@router.get("/light-runs/{run_id}/{filename}")
async def light_run_artifact(run_id: str, filename: str):
    """读取灯色检测落盘产物（CSV / PNG）。"""
    if not re.fullmatch(r"\d{8}_\d{6}", run_id):
        raise HTTPException(400, "无效 run_id")
    if filename not in _LIGHT_FILES:
        raise HTTPException(400, "不支持的文件")
    base = _STYLE_OUT.resolve()
    path = (base / run_id / filename).resolve()
    if base not in path.parents:
        raise HTTPException(400, "路径非法")
    if not path.is_file():
        raise HTTPException(404, "文件不存在")
    media = "image/png" if filename.endswith(".png") else "text/csv; charset=utf-8"
    return FileResponse(path, media_type=media, filename=filename)



@router.get("/volatility-runs/latest")
async def latest_volatility_run():
    """最近一次市场波动检测落盘目录摘要。"""
    if not _STYLE_OUT.is_dir():
        raise HTTPException(404, "尚无市场波动检测产物")
    dirs = sorted(
        [p for p in _STYLE_OUT.iterdir() if p.is_dir() and re.fullmatch(r"\d{8}_\d{6}", p.name)],
        key=lambda p: p.name,
        reverse=True,
    )
    for d in dirs:
        csv_path = d / "volatility_detection.csv"
        if not csv_path.is_file():
            continue
        counts = {"low": 0, "normal": 0, "high": 0}
        preview: List[Dict[str, Any]] = []
        latest: Dict[str, Any] = {}
        try:
            import csv

            with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            for row in rows:
                regime = str(row.get("volatility_regime") or row.get("regime") or "normal")
                counts[regime] = int(counts.get(regime, 0)) + 1
            if rows:
                last = rows[-1]
                latest = {
                    "trade_date": last.get("trade_date"),
                    "volatility_regime": last.get("volatility_regime") or last.get("regime"),
                    "regime_label": last.get("regime_label"),
                    "risk_scale": last.get("risk_scale"),
                }
                preview = [
                    {
                        "trade_date": r.get("trade_date"),
                        "volatility_regime": r.get("volatility_regime") or r.get("regime"),
                        "regime_label": r.get("regime_label"),
                        "risk_scale": r.get("risk_scale"),
                    }
                    for r in rows[-15:]
                ]
        except Exception as e:
            raise HTTPException(500, f"读取 CSV 失败: {e}") from e
        plot_name = "volatility_detection.png" if (d / "volatility_detection.png").is_file() else None
        return {
            "ok": True,
            "kind": "volatility_detector",
            "run_id": d.name,
            "csv_name": "volatility_detection.csv",
            "plot_name": plot_name,
            "total_days": sum(counts.values()),
            "regime_counts": counts,
            "latest": latest,
            "preview": preview,
        }
    raise HTTPException(404, "尚无市场波动检测产物")


@router.get("/volatility-runs/{run_id}/{filename}")
async def volatility_run_artifact(run_id: str, filename: str):
    if not re.fullmatch(r"\d{8}_\d{6}", run_id):
        raise HTTPException(400, "无效 run_id")
    if filename not in _VOL_FILES:
        raise HTTPException(400, "不支持的文件")
    base = _STYLE_OUT.resolve()
    path = (base / run_id / filename).resolve()
    if base not in path.parents:
        raise HTTPException(400, "路径非法")
    if not path.is_file():
        raise HTTPException(404, "文件不存在")
    media = "image/png" if filename.endswith(".png") else "text/csv; charset=utf-8"
    return FileResponse(path, media_type=media, filename=filename)


@router.get("/stats")
async def collection_stats(db=Depends(get_db)):
    items: List[Dict[str, Any]] = []
    for name in _WATCH:
        col = db[name]
        try:
            count = await col.estimated_document_count()
        except Exception:
            count = await col.count_documents({})
        latest = None
        try:
            doc = await col.find_one(
                {"trade_date": {"$exists": True}},
                sort=[("trade_date", -1)],
                projection={"trade_date": 1},
            )
            if doc:
                latest = doc.get("trade_date")
        except Exception:
            latest = None
        items.append({"collection": name, "count": int(count or 0), "latest_trade_date": latest})
    return {"items": items}


@router.post("/trigger")
async def trigger_sync(body: TriggerBody):
    action = body.action.strip()
    if action not in _ACTIONS:
        raise HTTPException(400, f"不支持的 action: {action}")

    # 空字符串不能当「未传」的假值漏掉——否则会静默退回 sync_days=15
    end = (body.end or "").strip() or _shanghai_now().strftime("%Y-%m-%d")
    start_raw = (body.start or "").strip()
    sync_start = start_raw or (
        _shanghai_now() - timedelta(days=body.sync_days)
    ).strftime("%Y-%m-%d")
    factor_start = start_raw or (
        _shanghai_now() - timedelta(days=body.factor_days)
    ).strftime("%Y-%m-%d")
    # 灯色检测至少回看 30 天（未传 start 时以用户选的 end 为终点回推）
    if start_raw:
        light_start, light_end = start_raw, end
    else:
        try:
            end_dt = datetime.strptime(end, "%Y-%m-%d")
        except ValueError:
            end_dt = _shanghai_now()
        light_end = end_dt.strftime("%Y-%m-%d")
        light_start = (
            end_dt - timedelta(days=max(int(body.sync_days), 30))
        ).strftime("%Y-%m-%d")

    async def _dispatch(job: Job):
        # 隔离任务由 job_store 注入 ContextVar Mongo；主循环任务用已有全局连接。
        # 勿在此再 init_mongodb，以免隔离线程 ping 到跨 loop 的全局客户端。

        if action in TASK_ACTIONS:
            # 「（结束时间）」按钮：只认 end，把它当作任务执行日；start 完全不参与。
            from web.backend.manual_task_runs import run_manual_task

            job_store.log(job.id, f"{TASK_LABELS[action]} 按结束日 {end} 手动执行")
            return await run_manual_task(action, end)

        if action in _OHLCV_ACTIONS:
            freq = _OHLCV_ACTIONS[action]
            job_store.log(job.id, f"sync_ohlcv freq={freq} {sync_start}~{end}")
            from zstock.data_management.script import sync_ohlcv

            await sync_ohlcv.main(
                [
                    "--freq",
                    freq,
                    "--start",
                    sync_start,
                    "--end",
                    end,
                ]
            )
            return {"ok": True, "freq": freq}

        if action == "ohlcv_index":
            job_store.log(job.id, f"sync_ohlcv index-only {sync_start}~{end}")
            from zstock.data_management.script import sync_ohlcv

            await sync_ohlcv.main(
                [
                    "--index-only",
                    "--freq",
                    "1d",
                    "--start",
                    sync_start,
                    "--end",
                    end,
                ]
            )
            return {"ok": True, "scope": "index"}

        if action == "capital_flow":
            job_store.log(job.id, f"sync_capital_flow {sync_start}~{end}")
            from zstock.data_management.script.sync_capital_flow import sync_capital_flow_range

            n = await sync_capital_flow_range(sync_start, end)
            return {"written": n}

        if action == "lhb":
            job_store.log(job.id, f"sync_lhb {sync_start}~{end}")
            from zstock.data_management.script.sync_lhb import sync_lhb_range

            return await sync_lhb_range(sync_start, end)

        if action == "sector":
            job_store.log(job.id, "sync_sector (stockdb 板块快照 → Mongo，source=stockdb)")
            from zstock.data_management.script.sync_sector import sync_sector_from_stockdb

            return await sync_sector_from_stockdb()

        if action == "precompute":
            job_store.log(job.id, f"precompute {factor_start}~{end}")
            from zstock.factor_management.script.precompute_factors import FactorPrecomputeService

            svc = FactorPrecomputeService()
            return await svc.precompute_date_range(
                factor_start, end, lookback_days=body.lookback
            )

        if action == "nightly":
            day_results = await run_nightly_range_no_precompute(
                start_raw or sync_start,
                end,
                sync_days=body.sync_days,
                factor_days=body.factor_days,
                lookback=body.lookback,
                log=lambda line: job_store.log(job.id, line),
            )
            return day_results

        if action == "factor_eval":
            from zstock.factor_management.script.factor_evaluation import FactorEvaluation
            from zstock.strategy_management.strategy_section.universe import (
                build_universe_by_date,
                normalize_universe_mode,
            )

            if body.layer == "market":
                raise RuntimeError("market 层为时序状态指标，不支持横截面 IC 测评")

            mode = normalize_universe_mode(body.universe_mode, default="funnel")
            start = body.start or factor_start
            # years 批量时取各年窗口并集再构建宇宙
            if body.years:
                years = [int(y.strip()) for y in body.years.split(",") if y.strip()]
                today = _shanghai_now().strftime("%Y-%m-%d")
                windows = [FactorEvaluation.year_eval_window(y, today=today) for y in years]
                u_start = min(w[0] for w in windows)
                u_end = max(w[1] for w in windows)
            else:
                u_start, u_end = start, end
                years = None

            from web.backend import job_persist

            # 先占位入库，前端轮询即可看到「进行中」
            eval_start = u_start if years is not None else start
            eval_end = u_end if years is not None else end
            eval_id = await job_persist.begin_factor_eval(
                job_id=job.id,
                start=eval_start,
                end=eval_end,
                universe_mode=mode,
                period=body.period,
                layer=body.layer,
                field=body.field,
                total=len(years) if years is not None else 1,
            )
            job_store.log(job.id, f"factor_eval 已创建记录 eval_id={eval_id}")

            await job_persist.update_factor_eval(
                eval_id, progress="构建宇宙…", status="running"
            )
            from zstock.common.config.strategy_config import load_strategy_params

            universe = await build_universe_by_date(
                u_start,
                u_end,
                mode=mode,
                strategy_config=load_strategy_params(),
            )
            job_store.log(
                job.id,
                f"factor_eval mode={mode} {u_start}~{u_end} "
                f"layer={body.layer or '-'} field={body.field or '-'} "
                f"universe_days={0 if universe is None else len(universe)}",
            )

            rows: List[Dict[str, Any]] = []
            try:
                if years is not None:
                    import pandas as pd

                    await job_persist.update_factor_eval(
                        eval_id,
                        progress=f"批量测评 0/{len(years)} 年",
                        total=len(years),
                        done=0,
                    )
                    # 逐年跑，便于过程可见（不用 year_parallel）
                    for i, y in enumerate(years, start=1):
                        await job_persist.update_factor_eval(
                            eval_id, progress=f"测评 {y}（{i}/{len(years)}）", done=i - 1
                        )
                        paths = await FactorEvaluation.run_batch_years(
                            [y],
                            period=body.period,
                            invert_negative=True,
                            plot=body.plot,
                            universe_by_date=universe,
                            layer=body.layer,
                            field=body.field,
                            workers=1,
                            year_parallel=1,
                        )
                        for _yy, csv_path in sorted(paths.items()):
                            if csv_path and Path(csv_path).is_file():
                                rows.extend(
                                    pd.read_csv(csv_path).to_dict(orient="records")
                                )
                        await job_persist.update_factor_eval(
                            eval_id,
                            rows=rows,
                            done=i,
                            total=len(years),
                            progress=f"已完成 {y}（{i}/{len(years)}）",
                        )
                else:
                    evaluator = FactorEvaluation(
                        start_date=start,
                        end_date=end,
                        period=body.period,
                        invert_negative=True,
                        plot=body.plot,
                        universe_by_date=universe,
                        layer=body.layer,
                        field=body.field,
                        workers=1,
                    )

                    async def _on_progress(*, row, done, total, rows: List[Dict[str, Any]]):
                        label = f"{row.get('layer')}.{row.get('field')}"
                        await job_persist.update_factor_eval(
                            eval_id,
                            rows=rows,
                            done=done,
                            total=total,
                            progress=f"{done}/{total} · {label}",
                            status="running",
                        )
                        job_store.log(job.id, f"进度 {done}/{total} {label}")

                    await job_persist.update_factor_eval(
                        eval_id, progress="计算中…", status="running"
                    )
                    rows = await evaluator.run(on_progress=_on_progress)

                await job_persist.save_factor_eval(
                    job_id=job.id,
                    start=eval_start,
                    end=eval_end,
                    universe_mode=mode,
                    period=body.period,
                    layer=body.layer,
                    field=body.field,
                    rows=rows,
                    eval_id=eval_id,
                    status="ok",
                )
            except Exception as e:
                await job_persist.update_factor_eval(
                    eval_id,
                    status="error",
                    progress="失败",
                    error=str(e),
                    rows=rows,
                )
                raise

            job_store.log(job.id, f"factor_eval 完成 eval_id={eval_id} rows={len(rows)}")
            return {
                "ok": True,
                "universe_mode": mode,
                "eval_id": eval_id,
                "row_count": len(rows),
                "summary": job_persist._jsonable(rows[:30]),
            }

        if action == "overnight_backtest":
            from zstock.strategy_management.script import overnight_backtest as ov

            argv = ["--lookback", str(body.lookback), "--end-date", end]
            if body.skip_precompute:
                argv.append("--skip-precompute")
            if body.skip_eval:
                argv.append("--skip-eval")
            if body.skip_grid:
                argv.append("--skip-grid")
            if body.plot:
                argv.append("--plot-eval")
            if body.eval_year is not None:
                argv.extend(["--year", str(body.eval_year)])
            argv.extend(
                [
                    "--max-combinations",
                    str(body.max_combinations),
                    "--space",
                    body.space,
                    "--eval-period",
                    str(body.period),
                ]
            )
            job_store.log(job.id, f"overnight_backtest {' '.join(argv)}")
            args = ov.build_parser().parse_args(argv)
            code = await ov.async_main(args)
            if code != 0:
                raise RuntimeError("overnight_backtest 失败")
            return {"ok": True}

        if action == "light_detector":
            from zstock.strategy_management.script.run_light_detector import run_light_detection

            job_store.log(job.id, f"light_detector {light_start}~{light_end} plot={body.plot}")
            payload = await run_light_detection(
                light_start,
                light_end,
                plot=bool(body.plot),
                init_db=False,
            )
            counts = payload.get("grade_counts") or {}
            job_store.log(
                job.id,
                "灯色摘要 total={total} green={g} yellow={y} red={r} run_id={rid}".format(
                    total=payload.get("total_days"),
                    g=counts.get("green", 0),
                    y=counts.get("yellow", 0),
                    r=counts.get("red", 0),
                    rid=payload.get("run_id"),
                ),
            )
            return payload

        if action == "volatility_detector":
            from zstock.strategy_management.script.run_volatility_detector import (
                run_volatility_detection,
            )

            job_store.log(
                job.id,
                f"volatility_detector {light_start}~{light_end} plot={body.plot}",
            )
            payload = await run_volatility_detection(
                light_start,
                light_end,
                plot=bool(body.plot),
                init_db=False,
            )
            counts = payload.get("regime_counts") or {}
            job_store.log(
                job.id,
                "波动摘要 total={total} low={l} normal={n} high={h} run_id={rid}".format(
                    total=payload.get("total_days"),
                    l=counts.get("low", 0),
                    n=counts.get("normal", 0),
                    h=counts.get("high", 0),
                    rid=payload.get("run_id"),
                ),
            )
            return payload


    async def _run(job: Job):
        return await _attach_log_and_run(
            job, action, _dispatch,
            trade_date=end if action in TASK_ACTIONS else None,
        )

    # 回测级重任务：独立线程事件循环，避免卡死主 API
    heavy = {
        "factor_eval",
        "precompute",
        "nightly",
        "overnight_backtest",
        "light_detector",
        "volatility_detector",
        "ohlcv",
        "ohlcv_1d",
        "ohlcv_5m",
        "ohlcv_1m",
        "capital_flow",
        "lhb",
        "sector",
    } | set(TASK_ACTIONS)
    # 详情页展示用：同步/预计算看行情区间，测评等同理写入起止
    range_start = sync_start
    range_end = end
    if action in ("precompute", "factor_eval"):
        range_start = factor_start
    elif action in ("light_detector", "volatility_detector"):
        range_start, range_end = light_start, light_end
    if action in TASK_ACTIONS:
        # 只用结束日，不写 start（写了会让人误以为区间生效）
        params = {
            "action": action,
            "end": end,
            "trade_date": end,
            "note": "按结束日期手动执行，与开始日期无关",
        }
    else:
        params = {
            "action": action,
            "start": range_start,
            "end": range_end,
        }
        if action in _OHLCV_ACTIONS:
            params["freq"] = _OHLCV_ACTIONS[action]
        if action == "factor_eval":
            params["universe_mode"] = body.universe_mode
            if body.layer:
                params["layer"] = body.layer
            if body.field:
                params["field"] = body.field
    submit_message = (
        f"{TASK_LABELS[action]} · 结束日 {end}"
        if action in TASK_ACTIONS
        else f"触发 {action} · {range_start}~{range_end}"
    )

    job = await job_store.run(
        f"data:{action}",
        _run,
        message=submit_message,
        isolated=action in heavy,
        params=params,
    )
    return {"job_id": job.id, "status": job.status}
