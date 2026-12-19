from __future__ import annotations

import re
from datetime import datetime, timedelta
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
    "precompute",
    "nightly",
    "factor_eval",
    "overnight_backtest",
    "style_detector",
    "light_detector",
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
# factors/factor_evaluation/run_style_detector/run_light_detector 的 CLI
# main() 本身也用这个名字 setup_logging，attach_file_log 的去重判断按
# 完整路径匹配，同名同天会落到同一份文件，不会各写各的）；nightly 这里特意
# 和 nightly_scheduler.py 用同一个 "nightly_pipeline"，两条触发路径（页面
# 自选区间 vs 调度器默认区间）共用同一份当天日志。
_ACTION_LOG_NAME = {
    "ohlcv": "sync_ohlcv",
    "ohlcv_1d": "sync_ohlcv",
    "ohlcv_5m": "sync_ohlcv",
    "ohlcv_1m": "sync_ohlcv",
    "ohlcv_index": "sync_ohlcv",
    "capital_flow": "sync_capital_flow",
    "lhb": "sync_lhb",
    "precompute": "precompute_factors",
    "nightly": "nightly_pipeline",
    "factor_eval": "factor_evaluation",
    "overnight_backtest": "overnight_backtest",
    "style_detector": "run_style_detector",
    "light_detector": "run_light_detector",
    # 手动按结束日跑的 4 个任务共用各自调度器的日志名，不另起文件夹。
    **TASK_LOG_NAME,
}


def _default_range(days: int) -> tuple[str, str]:
    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=max(1, days))).strftime("%Y-%m-%d")
    return start, end


async def _attach_log_and_run(job: Job, action: str, dispatch) -> Any:
    """给一次 trigger_sync 任务挂上按天日志文件，再跑真正的 dispatch。

    抽成独立函数（不是内嵌在 trigger_sync 里的闭包）方便单测直接验证
    "log_file 会被塞进返回的 dict、且不覆盖 dispatch 自己已经设置的同名
    key"这条行为，不用把整个 trigger_sync 端点（连着 Mongo/各种 service）
    一起跑起来才能测到这一小段逻辑。
    """
    from zstock.common.logging_setup import attach_file_log

    log_path = attach_file_log(_ACTION_LOG_NAME.get(action, f"data_{action}"))
    job_store.log(job.id, f"日志文件: {log_path}")
    result = await dispatch(job)
    if isinstance(result, dict):
        result.setdefault("log_file", str(log_path))
    return result


_STYLE_OUT = (
    Path(__file__).resolve().parents[3]
    / "zstock"
    / "strategy_management"
    / "script"
    / "output"
)
_STYLE_FILES = frozenset({"style_detection.csv", "style_detection.png"})
# 灯色检测落盘在同一个 output/ 目录下（按 run_id=时间戳分子目录），和风格
# 检测共用 _STYLE_OUT 这个根路径，只是产物文件名不同。
_LIGHT_FILES = frozenset({"light_detection.csv", "light_detection.png"})


@router.get("/style-runs/latest")
async def latest_style_run():
    """最近一次风格检测落盘目录摘要（兼容旧任务只返回 ok 的情况）。"""
    if not _STYLE_OUT.is_dir():
        raise HTTPException(404, "尚无风格检测产物")
    dirs = sorted(
        [p for p in _STYLE_OUT.iterdir() if p.is_dir() and re.fullmatch(r"\d{8}_\d{6}", p.name)],
        key=lambda p: p.name,
        reverse=True,
    )
    for d in dirs:
        csv_path = d / "style_detection.csv"
        if not csv_path.is_file():
            continue
        counts = {"momentum": 0, "reversal": 0, "neutral": 0}
        preview: List[Dict[str, Any]] = []
        latest: Dict[str, Any] = {}
        try:
            import csv

            with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            for row in rows:
                regime = str(row.get("regime") or "neutral")
                counts[regime] = int(counts.get(regime, 0)) + 1
            if rows:
                latest = {
                    "trade_date": rows[-1].get("trade_date"),
                    "regime": rows[-1].get("regime"),
                    "volume_gap": rows[-1].get("volume_gap"),
                    "strength": rows[-1].get("strength"),
                }
                preview = [
                    {
                        "trade_date": r.get("trade_date"),
                        "regime": r.get("regime"),
                        "volume_gap": r.get("volume_gap"),
                        "strength": r.get("strength"),
                    }
                    for r in rows[-15:]
                ]
        except Exception as e:
            raise HTTPException(500, f"读取 CSV 失败: {e}") from e
        plot_name = "style_detection.png" if (d / "style_detection.png").is_file() else None
        return {
            "ok": True,
            "kind": "style_detector",
            "run_id": d.name,
            "csv_name": "style_detection.csv",
            "plot_name": plot_name,
            "total_days": sum(counts.values()),
            "regime_counts": counts,
            "latest": latest,
            "preview": preview,
        }
    raise HTTPException(404, "尚无风格检测产物")


@router.get("/style-runs/{run_id}/{filename}")
async def style_run_artifact(run_id: str, filename: str):
    """读取风格检测落盘产物（CSV / PNG）。"""
    if not re.fullmatch(r"\d{8}_\d{6}", run_id):
        raise HTTPException(400, "无效 run_id")
    if filename not in _STYLE_FILES:
        raise HTTPException(400, "不支持的文件")
    base = _STYLE_OUT.resolve()
    path = (base / run_id / filename).resolve()
    if base not in path.parents:
        raise HTTPException(400, "路径非法")
    if not path.is_file():
        raise HTTPException(404, "文件不存在")
    media = "image/png" if filename.endswith(".png") else "text/csv; charset=utf-8"
    return FileResponse(path, media_type=media, filename=filename)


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
    end = (body.end or "").strip() or datetime.now().strftime("%Y-%m-%d")
    start_raw = (body.start or "").strip()
    sync_start = start_raw or (
        datetime.now() - timedelta(days=body.sync_days)
    ).strftime("%Y-%m-%d")
    factor_start = start_raw or (
        datetime.now() - timedelta(days=body.factor_days)
    ).strftime("%Y-%m-%d")
    # 风格检测至少回看 30 天；params 与真实执行用同一区间
    style_start, style_end = (
        (start_raw, end) if start_raw else _default_range(max(int(body.sync_days), 30))
    )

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

        if action == "precompute":
            job_store.log(job.id, f"precompute {factor_start}~{end}")
            from zstock.factor_management.script.precompute_factors import FactorPrecomputeService

            svc = FactorPrecomputeService()
            return await svc.precompute_date_range(
                factor_start, end, lookback_days=body.lookback
            )

        if action == "nightly":
            from zstock.data_management.script.nightly_pipeline import _parse_args, run_nightly

            argv = [
                "--sync-days",
                str(body.sync_days),
                "--factor-days",
                str(body.factor_days),
                "--lookback",
                str(body.lookback),
            ]
            # 显式区间优先于 sync_days / factor_days（与上方 strip 后的 start_raw/end 对齐）
            if start_raw:
                argv.extend(["--start", start_raw])
            if (body.end or "").strip():
                argv.extend(["--end", end])
            job_store.log(job.id, f"nightly_pipeline {' '.join(argv)}")
            args = _parse_args(argv)
            code = await run_nightly(args)
            if code != 0:
                # 2026-12-11 新增：之前这里永远是同一句"nightly_pipeline 失败"，
                # 看不出六步里具体哪一步、为什么——和 nightly_scheduler.py 用
                # 同一个 args.errors 兜底（见 nightly_pipeline.py::run_nightly）。
                detail = "；".join(getattr(args, "errors", None) or [])
                raise RuntimeError(detail or "nightly_pipeline 失败")
            return {"ok": True, "start": start_raw or None, "end": end}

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
                today = datetime.now().strftime("%Y-%m-%d")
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

        if action == "style_detector":
            from zstock.strategy_management.script.run_style_detector import run_style_detection

            job_store.log(job.id, f"style_detector {style_start}~{style_end} plot={body.plot}")
            # 隔离线程里已有 ContextVar Mongo；勿再 init 全局客户端
            payload = await run_style_detection(
                style_start,
                style_end,
                plot=bool(body.plot),
                init_db=False,
            )
            counts = payload.get("regime_counts") or {}
            job_store.log(
                job.id,
                "风格摘要 total={total} momentum={m} reversal={r} neutral={n} run_id={rid}".format(
                    total=payload.get("total_days"),
                    m=counts.get("momentum", 0),
                    r=counts.get("reversal", 0),
                    n=counts.get("neutral", 0),
                    rid=payload.get("run_id"),
                ),
            )
            return payload

        # light_detector（和 style_detector 同一套区间规则：至少回看 30 天）
        from zstock.strategy_management.script.run_light_detector import run_light_detection

        job_store.log(job.id, f"light_detector {style_start}~{style_end} plot={body.plot}")
        payload = await run_light_detection(
            style_start,
            style_end,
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

    async def _run(job: Job):
        return await _attach_log_and_run(job, action, _dispatch)

    # 回测级重任务：独立线程事件循环，避免卡死主 API
    heavy = {
        "factor_eval",
        "precompute",
        "nightly",
        "overnight_backtest",
        "style_detector",
        "light_detector",
        "ohlcv",
        "ohlcv_1d",
        "ohlcv_5m",
        "ohlcv_1m",
        "capital_flow",
        "lhb",
    } | set(TASK_ACTIONS)
    # 详情页展示用：同步/预计算看行情区间，测评等同理写入起止
    range_start = sync_start
    range_end = end
    if action in ("precompute", "factor_eval"):
        range_start = factor_start
    elif action in ("style_detector", "light_detector"):
        range_start, range_end = style_start, style_end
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
