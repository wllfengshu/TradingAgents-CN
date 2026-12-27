from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from web.backend import job_persist
from web.backend.job_persist import _jsonable
from web.backend.job_store import job_store

router = APIRouter(prefix="/api/jobs", tags=["jobs"])
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
# 夜跑日志：新路径 logs/；兼容旧 output/nightly/
NIGHTLY_LOG_DIRS = [
    PROJECT_ROOT / "logs",
    PROJECT_ROOT / "output" / "nightly",
]


class SchedulerAction(BaseModel):
    action: str  # run | enable | disable | query
    time: str | None = None  # optional HH:MM when enabling


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _is_run_banner(line: str) -> bool:
    """任务日志里一次运行的启动分隔线：`==== xxx 启动 YYYY-MM-DD ... pid=N ====`。

    按天分文件后同一天会多次追加运行，页面日志预览必须只显示最近一次运行，
    否则当天早些时候的旧错误（如桥没开时的 WinError 10061）会混在最新成功
    运行的日志里，让人误以为刚跑的任务也失败了。
    """
    return " 启动 " in line and "pid=" in line and line.lstrip().startswith("=")


def _last_run_lines(text: List[str]) -> List[str]:
    """截取最后一次启动分隔线之后的日志；没有分隔线则原样返回。"""
    last = -1
    for i, line in enumerate(text):
        if _is_run_banner(line):
            last = i
    return text[last:] if last >= 0 else text


# logs/web_backend/<日期>.log 兜底预览只认任务自身 logger/标题开头的行；不能用泛泛的
# 「夜跑/盘前」关键字——复盘 AI 结论里引用「8:00盘前体检失败」这类正文会被
# 误当成夜跑日志显示在页面上（2026-12-21 实测）。
_TASK_LOG_HINT_RE = re.compile(
    r"(nightly_pipeline|nightly_2000|nightly_scheduler|20:00夜间计算任务|每晚流水线|"
    r"premarket_review|premarket_0800|premarket_scheduler|8:00盘前体检任务)"
)


def _decode_tail(raw: bytes, pos: int) -> List[str]:
    """把从文件尾部读到的字节块解码成行；块不从文件头开始时丢弃可能被截断的首行。"""
    if pos > 0:
        i = 0
        while i < len(raw) and (raw[i] & 0xC0) == 0x80:
            i += 1  # 丢掉块边界切开的 UTF-8 续字节，避免首行乱码
        raw = raw[i:]
    return raw.decode("utf-8", errors="replace").splitlines()


def _tail_lines(path: Path, n: int) -> List[str]:
    """从文件尾部按块回读最后 ``n`` 行（不整文件读入）。"""
    if n <= 0:
        return []
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []
    block = 64 * 1024
    with path.open("rb") as f:
        pos = size
        buf = b""
        while pos > 0 and buf.count(b"\n") <= n:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            lines = _decode_tail(buf, pos)
    return lines[-n:]


def _last_run_tail(path: Path, n: int) -> List[str]:
    """任务日志：从尾部回读，定位最后一次运行的启动分隔线，返回其后的最后 ``n`` 行。

    同一天多次追加运行会写进同一个文件；整文件没有分隔线时等价于取文件尾部 n 行。
    """
    if n <= 0:
        return []
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []
    block = 64 * 1024
    with path.open("rb") as f:
        pos = size
        buf = b""
        while True:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            lines = _decode_tail(buf, pos)
            # pos > 0 时首行可能是被块边界截断的半行，不能拿来判断/返回
            first = 1 if pos > 0 else 0
            for i in range(len(lines) - 1, first - 1, -1):
                if _is_run_banner(lines[i]):
                    return lines[i:][-n:]
            if pos == 0:
                return lines[-n:]


def _read_tail(path: Path, n: int) -> List[str]:
    if path.parent.name == "web_backend":
        # 先多取一些尾部行（至少 400 行）再按任务 logger 关键字过滤，避免一次运行
        # 中间夹着大量非任务日志时把任务行挤出 n 行窗口。
        return [
            ln
            for ln in _tail_lines(path, max(400, n * 5))
            if _TASK_LOG_HINT_RE.search(ln)
        ][-n:]
    # 任务日志：只看最近一次运行，避免旧错误混入；再取最后 n 行。
    return _last_run_tail(path, n)


def _newest(paths: List[Path]) -> List[Path]:
    seen: set[str] = set()
    out: List[Path] = []
    for path in sorted(paths, key=_mtime, reverse=True):
        try:
            key = str(path.resolve())
        except Exception:
            key = str(path)
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def _pick_nightly_log_path() -> Path | None:
    """夜跑专用日志优先；web_backend 仅作兜底（其 mtime 会被任意 API 请求刷新）。

    抽成单独函数而不是内嵌在 ``_tail_logs`` 里：/scheduler/nightly 现在还要
    把这份路径原样回传给前端（见 ``nightly_status``），不能只有预览文本。
    """
    pipelines: List[Path] = []
    sched_files: List[Path] = []
    web_files: List[Path] = []
    for log_dir in NIGHTLY_LOG_DIRS:
        if not log_dir.is_dir():
            continue
        # 每个脚本一个文件夹、每天一个 .log（见
        # zstock/common/logging_setup.py::default_log_path）。web 调度器写
        # nightly_2000/，zstock 流水线写 nightly_pipeline/，旧调度器写
        # nightly_scheduler/；按 mtime 取最新一份即最近一次夜跑。
        for sub in ("nightly_2000", "nightly_pipeline", "nightly_scheduler"):
            nightly_subdir = log_dir / sub
            if nightly_subdir.is_dir():
                pipelines.extend(nightly_subdir.glob("*.log"))
        for name in ("nightly_scheduler.log", "scheduler.log"):
            p = log_dir / name
            if p.is_file():
                sched_files.append(p)
        web_dir = log_dir / "web_backend"
        if web_dir.is_dir():
            web_files.extend(web_dir.glob("*.log"))

    pipelines = _newest(pipelines)
    sched_files = _newest(sched_files)
    web_files = _newest(web_files)

    # 有专用 pipeline 日志时不要拿 web_backend 顶着（那会显示几小时前的旧 ERROR）
    if pipelines:
        return pipelines[0]
    if sched_files:
        return sched_files[0]
    if web_files:
        return web_files[0]
    return None


def _tail_logs(n: int = 100) -> List[str]:
    path = _pick_nightly_log_path()
    if path is None:
        return []
    try:
        return [f"── {path.name} ──", *_read_tail(path, n)]
    except Exception as e:
        return [f"读取 {path.name} 失败: {e}"]


def _latest_nightly_report(max_lines: int = 160) -> str:
    """最近一次夜跑流水线日志。短则全文，长则保留开头和收尾摘要。"""
    files: List[Path] = []
    for log_dir in NIGHTLY_LOG_DIRS:
        for sub in ("nightly_2000", "nightly_pipeline", "nightly_scheduler"):
            nightly_subdir = log_dir / sub
            if nightly_subdir.is_dir():
                files.extend(nightly_subdir.glob("*.log"))
    files = _newest(files)
    if not files:
        return ""
    path = files[0]
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception as e:
        return f"读取 {path.name} 失败: {e}"
    if len(lines) <= max_lines:
        body = lines
    else:
        tail_at = 0
        for i, line in enumerate(lines):
            if "每晚流水线结束" in line or line.endswith("摘要:") or "摘要:" in line:
                tail_at = i
        tail = lines[tail_at:] if tail_at else lines[-40:]
        body = [*lines[:12], "…", *tail]
    return "\n".join([f"── {path.name} ──", *body])


def _pick_premarket_log_path() -> Path | None:
    """同 ``_pick_nightly_log_path``：抽成单独函数好把路径回传给前端。"""
    log_dir = PROJECT_ROOT / "logs"
    if not log_dir.is_dir():
        return None
    candidates: List[Path] = []
    for sub in ("premarket_0800", "premarket_review", "premarket_scheduler"):
        subdir = log_dir / sub
        if subdir.is_dir():
            candidates.extend(subdir.glob("*.log"))
    reviews = _newest(candidates)
    if reviews:
        return reviews[0]
    sched = log_dir / "premarket_scheduler.log"
    if sched.is_file():
        return sched
    web_dir = log_dir / "web_backend"
    webs = _newest(list(web_dir.glob("*.log"))) if web_dir.is_dir() else []
    if webs:
        return webs[0]
    return None


def _tail_premarket_logs(n: int = 100) -> List[str]:
    path = _pick_premarket_log_path()
    if path is None:
        return []
    try:
        return [f"── {path.name} ──", *_read_tail(path, n)]
    except Exception as e:
        return [f"读取 {path.name} 失败: {e}"]


def _scheduler():
    from web.backend.job_scripts import nightly_scheduler

    return nightly_scheduler


def _job_to_dict(j) -> dict:
    # 必须洗掉 NaN，否则 FastAPI JSON 响应会 500
    return _jsonable(
        {
            "id": j.id,
            "kind": j.kind,
            "status": j.status,
            "message": j.message,
            "created_at": j.created_at,
            "started_at": getattr(j, "started_at", None),
            "finished_at": j.finished_at,
            # 2026-12-10 从 120 提到 2000：120 对跑几十秒的任务够用，但
            # run_order_session 要盯一整个交易日（开盘计算信号本身就能打
            # 出 80+ 行，再加每 5 分钟一次风控 tick），很容易超过 120 行，
            # 早期的日志会在这里被直接切掉，前端再怎么改都看不到。完整record
            # 始终在 logs/<job 对应脚本>/<日期>.log 里，这里放宽上限只是让
            # UI 预览更接近"全量"，不是唯一的完整来源。
            # 截断上限与落库口径共用 job_persist.JOB_LOGS_MAX，避免 UI 条数与
            # 持久化条数不一致。
            "logs": j.logs[-job_persist.JOB_LOGS_MAX:],
            "result": j.result,
            "params": getattr(j, "params", None) or {},
            "abort_requested": bool(getattr(j, "abort_requested", False)),
        }
    )


@router.get("")
async def list_jobs(limit: int = 100):
    # 内存优先，再与 jobs 表合并（重启后仍能看见历史）
    live = {j.id for j in job_store.list(limit=500)}
    mem_rows = [_job_to_dict(j) for j in job_store.list(limit=limit)]
    mem = {row["id"]: row for row in mem_rows}
    try:
        await job_persist.ensure_job_indexes()
        for row in await job_persist.list_jobs(limit=limit):
            mid = row["id"]
            # 库里仍 running、但本进程没有的任务 = 幽灵任务（进程已死）
            if (
                mid not in live
                and str(row.get("status") or "") in ("queued", "running")
            ):
                row = {
                    **row,
                    "status": "error",
                    "message": row.get("message")
                    or "服务已重启，原进程中的任务已中断",
                    "finished_at": row.get("finished_at") or row.get("created_at"),
                }
                try:
                    await job_persist.mark_job_error(
                        mid, message="服务已重启，原进程中的任务已中断"
                    )
                except Exception as e:
                    logger.warning("幽灵任务 %s 落库失败（页面仍标记中断）: %s", mid, e)
            if mid not in mem or (row.get("finished_at") and not mem[mid].get("finished_at")):
                mem[mid] = row
            elif mid in mem and row.get("result") and not mem[mid].get("result"):
                mem[mid]["result"] = row["result"]
    except Exception as e:
        logger.warning("合并 jobs 历史任务失败，仅返回内存中的任务: %s", e)
    rows = sorted(mem.values(), key=lambda x: x.get("created_at") or "", reverse=True)
    return {"items": _jsonable(rows[:limit])}


@router.post("/reap-orphans")
async def reap_orphan_jobs():
    """手动清理：jobs 表中 queued/running 但不在本进程的幽灵任务。"""
    live = {j.id for j in job_store.list(limit=500)}
    return await job_persist.reap_orphan_jobs(keep_ids=live)


@router.post("/{job_id}/abort")
async def abort_job(job_id: str):
    """终止任务：标记 abort，隔离线程在抢锁/批次间隙退出，不再回写成功。"""
    live = job_store.request_abort(job_id)
    if live:
        await job_persist.upsert_job(live)
        return _job_to_dict(live)
    doc = await job_persist.mark_job_error(job_id, message="已手动终止")
    if doc:
        return doc
    # 2026-12-27 修复 P2-11：仓储层只允许把 queued/running 置为 error
    # （已结束的历史任务原样保留）。这里区分「不存在」与「已结束」，
    # 避免把一次对成功任务的误点/重试静默当成成功终止。
    existing = await job_persist.get_job(job_id)
    if existing:
        raise HTTPException(
            409, f"任务已结束（status={existing.get('status')}），无法终止"
        )
    raise HTTPException(404, "任务不存在")


@router.get("/evals")
async def list_factor_evals(limit: int = 30):
    try:
        await job_persist.ensure_job_indexes()
        items = await job_persist.list_factor_evals(limit=limit)
    except Exception as e:
        raise HTTPException(503, f"无法读取测评结果: {e}") from e
    return {"items": items}


@router.get("/scheduler/nightly")
async def nightly_status():
    info = _scheduler().status()
    info["logs"] = _tail_logs(100)
    info["latest_report"] = _latest_task_report("nightly")
    # 2026-12-10 新增：预览只给最近 100 行，完整记录要让用户能直接在本机
    # 打开文件看——和「订单」页「立即下单」/「全天下单+风控」按钮同一个
    # 处理方式（见 web/backend/signal_service.py）。
    log_path = _pick_nightly_log_path()
    info["log_file"] = str(log_path.resolve()) if log_path else None
    return info


@router.post("/scheduler/nightly")
async def nightly_action(body: SchedulerAction):
    action = body.action
    sched = _scheduler()
    if action == "query":
        return await nightly_status()
    if action == "run":
        # 提交前就占位：job_store 隔离任务排队等并发名额期间也要挡住定时循环，
        # 否则排队窗口内定时触发会并发跑同一个任务。
        if not sched.claim():
            return {
                **sched.status(),
                "message": "夜跑已在执行中",
                "accepted": False,
            }

        async def _run(job):
            job_store.log(job.id, "scheduler:nightly 开始（isolated）")
            await sched._execute(claimed=True)
            job_store.log(
                job.id,
                f"结束 last_status={sched.last_status} {sched.last_message}",
            )
            if sched.last_status != "ok":
                raise RuntimeError(sched.last_message or "夜跑失败")
            return {
                "ok": True,
                "last_status": sched.last_status,
                "last_message": sched.last_message,
                "last_run": sched.last_run,
                "log_file": sched.last_log_file,
            }

        try:
            job = await job_store.run(
                "scheduler:nightly",
                _run,
                message="立即跑夜跑",
                isolated=True,
                params={"action": "nightly", "note": "调度器默认区间（非页面自选）"},
                on_finally=lambda _job: sched.release_claim(),
            )
        except Exception:
            sched.release_claim()
            raise
        return {
            **sched.status(),
            "message": "已提交立即执行（见下方执行结果）",
            "accepted": True,
            "job_id": job.id,
        }
    if action == "enable":
        if body.time:
            try:
                from web.backend.job_scripts import _parse_hhmm_nightly as _parse_hhmm

                hour, minute = _parse_hhmm(body.time)
                sched.set_time(hour, minute)
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
        return sched.set_enabled(True)
    if action == "disable":
        return sched.set_enabled(False)
    raise HTTPException(400, f"未知 action: {action}")


def _premarket_scheduler():
    from web.backend.job_scripts import premarket_scheduler

    return premarket_scheduler


def _latest_premarket_report() -> str:
    out_dir = PROJECT_ROOT / "output" / "premarket"
    if not out_dir.is_dir():
        return ""
    files = sorted(out_dir.glob("*.md"), key=lambda p: p.name)
    if not files:
        return ""
    try:
        return files[-1].read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return f"读取 {files[-1].name} 失败: {e}"


@router.get("/scheduler/premarket")
async def premarket_status():
    info = _premarket_scheduler().status()
    info["latest_report"] = _latest_task_report("premarket")
    info["logs"] = _tail_premarket_logs(100)
    log_path = _pick_premarket_log_path()
    info["log_file"] = str(log_path.resolve()) if log_path else None
    return info


@router.post("/scheduler/premarket")
async def premarket_action(body: SchedulerAction):
    action = body.action
    sched = _premarket_scheduler()
    if action == "query":
        return await premarket_status()
    if action == "run":
        # 与夜跑一致：提交前占位（覆盖 job_store 排队窗口）+ claimed 执行
        if not sched.claim():
            return {
                **sched.status(),
                "message": "盘前体检已在执行中",
                "accepted": False,
            }

        async def _run(job):
            job_store.log(job.id, "scheduler:premarket 开始（isolated）")
            await sched._execute(claimed=True)
            job_store.log(
                job.id,
                f"结束 last_status={sched.last_status} {sched.last_message}",
            )
            if sched.last_status != "ok":
                raise RuntimeError(sched.last_message or "盘前体检失败")
            return {
                "ok": True,
                "last_status": sched.last_status,
                "last_message": sched.last_message,
                "last_run": sched.last_run,
                "log_file": sched.last_log_file,
            }

        try:
            job = await job_store.run(
                "scheduler:premarket",
                _run,
                message="立即跑盘前体检",
                isolated=True,
                params={"action": "premarket"},
                on_finally=lambda _job: sched.release_claim(),
            )
        except Exception:
            sched.release_claim()
            raise
        return {
            **sched.status(),
            "message": "已提交立即执行（见任务列表）",
            "accepted": True,
            "job_id": job.id,
        }
    if action == "enable":
        if body.time:
            try:
                from web.backend.job_scripts import premarket_parse_hhmm as _parse_hhmm

                hour, minute = _parse_hhmm(body.time)
                sched.set_time(hour, minute)
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
        return sched.set_enabled(True)
    if action == "disable":
        return sched.set_enabled(False)
    raise HTTPException(400, f"未知 action: {action}")


# ===========================================================================
# 交易时段定时任务：09:15~14:59 盘中（含 9:15 集合竞价报单 + 14:00 撤挂 + 14:55~14:59 盘尾避险窗口）
# / 18:00 盘后复盘，两个任务共用同一套 GET/POST 路由（和 nightly/premarket 同一模式）。
# 早盘集合竞价、午盘撤挂、盘尾避险均已并入盘中任务，不再有独立路由/调度。
# ===========================================================================
def _trading_scheduler(key: str):
    from web.backend.job_scripts import get_scheduler

    return get_scheduler(key)


def _tail_trading_logs(log_name: str, n: int = 100) -> List[str]:
    from zstock.common.logging_setup import logs_dir

    out: List[str] = []
    candidates = sorted((logs_dir() / log_name).glob("*.log"), key=lambda p: p.stat().st_mtime)
    if candidates:
        try:
            # 只显示最近一次运行：同一天多次执行会追加进同一文件，若直接
            # tail n 行，早先失败运行（如桥未启动的 WinError 10061）会混进
            # 刚跑成功的日志里，误让人以为当前任务也失败。
            out = _last_run_tail(candidates[-1], n)
        except Exception as e:
            logger.warning("读取 %s 日志文件 %s 失败: %s", log_name, candidates[-1].name, e)
            out = []
    return out


def _pick_trading_log_file(log_name: str) -> str | None:
    from zstock.common.logging_setup import logs_dir

    candidates = sorted((logs_dir() / log_name).glob("*.log"), key=lambda p: p.stat().st_mtime)
    return str(candidates[-1].resolve()) if candidates else None


# 7 个定时任务的「最近一份报告」都走同一套：任务收口时由
# _base.write_task_report(key, day, text) 写 output/<key>/<交易日>.md，
# 状态接口统一用 _latest_task_report(key) 读，前端卡片统一折叠展示。
_TASK_REPORT_KEYS = (
    "premarket", "morning", "intraday", "noon", "tail", "postmarket", "nightly",
)


def _latest_task_report(key: str) -> str:
    """读 output/<key>/<交易日>.md 的最新一份（4 个调度任务共用）。

    目录与写报告的 ``_base.write_task_report`` 同源，避免前端展示路径和
    任务落盘路径各写一份、日后改了一边忘了另一边。统一目录尚未产出时
    （老任务今天还没用新版跑过）回退到各自历史来源，卡片不会突然变空。
    """
    from web.backend.job_scripts import _base

    text = _base.latest_task_report(key)
    if text:
        return text
    if key == "premarket":
        return _latest_premarket_report()
    if key == "nightly":
        return _latest_nightly_report()
    return ""


def _trading_status(key: str):
    sched = _trading_scheduler(key)
    info = sched.status()
    info["key"] = key
    info["logs"] = _tail_trading_logs(sched.log_name, 100)
    info["log_file"] = sched.last_log_file or _pick_trading_log_file(sched.log_name)
    if key in _TASK_REPORT_KEYS:
        # 各任务读自己 output/<key>/<交易日>.md 的最新一份。早盘集合竞价已并入
        # 盘中任务首拍，但集合竞价报告仍单独落 output/morning/（保留明细入口），
        # 盘中报告是每分钟最近一拍的收口（含早盘报单/补发概要）。收口报告与
        # 「调度日志预览」分开：日志看最近 100 行，报告看本轮完整结论，
        # 且同日重跑覆盖、不会混入旧运行的明细。
        info["latest_report"] = _latest_task_report(key)
    return info


def _make_trading_routes(key: str):
    """为单个交易任务生成 GET（状态）+ POST（动作）两个处理函数。"""

    async def trading_status_route():
        return _trading_status(key)

    async def trading_action_route(body: SchedulerAction):
        action = body.action
        sched = _trading_scheduler(key)
        cn = sched.cn_name
        if action == "query":
            return _trading_status(key)
        if action == "run":
            if not sched.claim():
                return {**sched.status(), "message": f"{cn}已在执行中", "accepted": False}

            async def _run(job):
                job_store.log(job.id, f"scheduler:trading/{key} 开始（isolated）")
                await sched._execute(claimed=True)
                job_store.log(job.id, f"结束 last_status={sched.last_status} {sched.last_message}")
                if sched.last_status != "ok":
                    raise RuntimeError(sched.last_message or f"{cn}失败")
                return {
                    "ok": True,
                    "last_status": sched.last_status,
                    "last_message": sched.last_message,
                    "last_run": sched.last_run,
                    "log_file": sched.last_log_file,
                }

            try:
                job = await job_store.run(
                    f"scheduler:trading/{key}",
                    _run,
                    message=f"立即跑{cn}",
                    isolated=True,
                    params={"action": key},
                    on_finally=lambda _job: sched.release_claim(),
                    # 与定时拍同池：盘中「立即跑」必须走交易专用名额，不能被回测/同步
                    # 占满通用池后排队到集合竞价窗口外（postmarket 是盘后重任务，走通用池）。
                    slot_group="trading" if key == "intraday" else "user",
                )
            except Exception:
                sched.release_claim()
                raise
            return {
                **sched.status(),
                "message": "已提交立即执行（见下方执行结果）",
                "accepted": True,
                "job_id": job.id,
            }
        if key == "intraday" and action == "clear_orders":
            from web.backend.job_scripts.intraday_0930 import clear_today_generated_orders

            async def _run_clear(job):
                from web.backend.action_log import action_log

                with action_log(
                    "intraday_clear_orders", "盘中任务·清空当天已生成的订单"
                ) as log_path:
                    job_store.log(job.id, f"日志文件: {log_path}")
                    job_store.log(job.id, "清空当天已生成的订单开始")
                    logger.info("清空当天已生成的订单开始")
                    res = await asyncio.to_thread(clear_today_generated_orders)
                    summary = (
                        "清空结束 trade_date=%s 删除订单=%s 笔 删除调仓回执=%s 条 守卫已重置=%s"
                        % (
                            res.get("trade_date"), res.get("orders_removed", 0),
                            res.get("receipts_removed", 0), res.get("guards_reset"),
                        )
                    )
                    logger.info(summary)
                    job_store.log(job.id, summary)
                    return {**res, "log_file": str(log_path)}

            # 同步等待执行完再返回结果，同时把这次操作记进「异步任务」列表。
            job = await job_store.run(
                "manual:intraday:clear_orders",
                _run_clear,
                message="盘中任务·清空当天已生成的订单",
                params={"action": "intraday", "op": "clear_orders"},
                wait=True,
            )
            if job.status != "ok":
                raise HTTPException(400, job.message or "清空订单失败")
            res = job.result if isinstance(job.result, dict) else {}
            return {
                **res,
                "job_id": job.id,
                "message": (
                    f"已清空 {res.get('trade_date')} 生成的订单 "
                    f"{res.get('orders_removed', 0)} 笔、调仓回执 "
                    f"{res.get('receipts_removed', 0)} 条，并重置当日任务守卫"
                ),
            }
        if key == "intraday" and action == "regenerate_orders":
            from web.backend.job_scripts import intraday_0930

            async def _record_rejected_regenerate(reason: str, extra: Dict[str, Any] | None = None):
                """把被拒绝的一次「重新生成订单并提交」也记进「异步任务」列表。

                之前直接在路由里 raise 400 / return accepted=false，任务列表里
                什么都不留：用户点了按钮、弹窗关了、错误横幅又容易被忽略，就像
                任务丢了。现在先落一条 error 任务（带日志文件与拒绝原因）再报错。
                """
                params: Dict[str, Any] = {
                    "action": "intraday", "op": "regenerate_orders", "rejected": True,
                }
                params.update(extra or {})

                async def _reject(job):
                    from web.backend.action_log import action_log

                    with action_log(
                        "intraday_regenerate_orders", "盘中任务·重新生成订单并提交"
                    ) as log_path:
                        job_store.log(job.id, f"日志文件: {log_path}")
                        job_store.log(job.id, f"重新生成订单并提交被拒绝：{reason}")
                        logger.warning("盘中任务·重新生成订单并提交被拒绝：%s", reason)
                        raise RuntimeError(reason)

                return await job_store.run(
                    "manual:intraday:regenerate_orders",
                    _reject,
                    message="盘中任务·重新生成订单并提交（被拒绝）",
                    params=params,
                    wait=True,
                )

            # 先按当前时段判定报价方式；休市时段直接拒绝，但拒绝本身也留任务记录
            try:
                pricing_plan = intraday_0930.regenerate_pricing_plan()
            except ValueError as e:
                reason = str(e)
                await _record_rejected_regenerate(reason)
                raise HTTPException(
                    400, f"{reason}（已记入「执行结果 → 异步任务」）"
                ) from e
            try:
                existing = await asyncio.to_thread(
                    intraday_0930.count_generated_orders_today
                )
            except Exception as e:
                reason = str(e)
                await _record_rejected_regenerate(reason)
                raise HTTPException(
                    400, f"{reason}（已记入「执行结果 → 异步任务」）"
                ) from e
            if existing:
                reason = (
                    f"当天已存在 {existing} 笔订单，请先点击「清空当天已生成的订单」再重新生成"
                )
                await _record_rejected_regenerate(
                    reason, {"existing_orders": int(existing)}
                )
                raise HTTPException(
                    400, f"{reason}（已记入「执行结果 → 异步任务」）"
                )
            if sched.running:
                reason = f"{cn}已在执行中，请稍后再试"
                await _record_rejected_regenerate(reason)
                return {
                    **sched.status(),
                    "message": f"{reason}（已记入「执行结果 → 异步任务」）",
                    "accepted": False,
                }

            async def _run_regen(job):
                from web.backend.action_log import action_log

                with action_log(
                    "intraday_regenerate_orders", "盘中任务·重新生成订单并提交"
                ) as log_path:
                    job_store.log(job.id, f"日志文件: {log_path}")
                    head = (
                        "盘中任务·重新生成订单并提交开始（时段=%s，%s，%s）"
                        % (
                            pricing_plan["session"],
                            "集合竞价宽价" if pricing_plan["auction_wide_price"] else "现价限价",
                            pricing_plan["price_note"],
                        )
                    )
                    job_store.log(job.id, head)
                    logger.info(head)
                    res = await intraday_0930.regenerate_today_orders_async()
                    summary = (
                        "重新生成订单并提交结束 status=%s 生成=%s 提交=%s 推迟=%s error=%s"
                        % (
                            res.get("status"), res.get("orders_generated"),
                            res.get("orders_submitted"), res.get("orders_deferred"),
                            res.get("error"),
                        )
                    )
                    logger.info(summary)
                    job_store.log(job.id, summary)
                    res = dict(res)
                    res["log_file"] = str(log_path)
                    if res.get("status") != "ok":
                        raise RuntimeError(str(res.get("error") or "重新生成订单失败")[:300])
                    return res

            # 不占用/改动调度器状态（与 manual_task_runs 同一原则）：定时拍与
            # 重新生成靠 intraday_0930._RUN_LOCK 串行，不能把 last_status 写成
            # running 再由 release_claim 收口成「异常退出」。
            job = await job_store.run(
                "manual:intraday:regenerate_orders",
                _run_regen,
                message="盘中任务·重新生成订单并提交",
                isolated=True,
                # 盘中下单路径：走交易专用名额，避免排在两个重任务（回测/同步）之后。
                slot_group="trading",
                params={
                    "action": "intraday", "op": "regenerate_orders",
                    "session": pricing_plan["session"],
                    "auction_wide_price": pricing_plan["auction_wide_price"],
                    "buy_cap_at_open": pricing_plan["buy_cap_at_open"],
                },
            )
            return {
                **sched.status(),
                "ok": True,
                "accepted": True,
                "job_id": job.id,
                "message": "已提交重新生成订单并提交（见下方执行结果）",
            }
        if action == "enable":
            if body.time:
                try:
                    from web.backend.job_scripts import _parse_hhmm

                    hour, minute = _parse_hhmm(body.time, (sched.hour, sched.minute))
                    sched.set_time(hour, minute)
                except ValueError as e:
                    raise HTTPException(400, str(e)) from e
            return sched.set_enabled(True)
        if action == "disable":
            return sched.set_enabled(False)
        raise HTTPException(400, f"未知 action: {action}")

    return trading_status_route, trading_action_route


for _trading_key in ("intraday", "postmarket"):
    _status_route, _action_route = _make_trading_routes(_trading_key)
    router.add_api_route(
        f"/scheduler/trading/{_trading_key}", _status_route, methods=["GET"],
        name=f"trading_{_trading_key}_status",
    )
    router.add_api_route(
        f"/scheduler/trading/{_trading_key}", _action_route, methods=["POST"],
        name=f"trading_{_trading_key}_action",
    )


@router.get("/evals/{eval_id}")
async def get_factor_eval(eval_id: str):
    doc = await job_persist.get_factor_eval(eval_id)
    if not doc:
        raise HTTPException(404, "测评结果不存在")
    return doc


@router.get("/{job_id}")
async def get_job(job_id: str):
    j = job_store.get(job_id)
    if j:
        return _job_to_dict(j)
    doc = await job_persist.get_job(job_id)
    if not doc:
        raise HTTPException(404, "任务不存在")
    return _jsonable(doc)
