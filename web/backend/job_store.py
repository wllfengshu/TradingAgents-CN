"""进程内异步任务状态。

重任务（回测 / 因子测评等）用 isolated=True：在独立线程里跑新的事件循环，
避免阻塞 uvicorn 主循环。隔离线程通过 ContextVar 注入小连接池，
不改动全局 db_manager，避免主循环拿到跨 event-loop 的 Motor 客户端。

隔离任务全局最多并发 2 个（``_isolated_slots``）：申请不到名额期间保持
``queued``，拿到名额后才标 ``running``，避免列表里多个「假 running」。
每个隔离任务自带小连接池（max_pool=8），2 个并发合计 16 个连接，仍在全局
Mongo 连接池上限（默认 60）之内。
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

# 通用任务上下文（ContextVar / JobLogHandler / 终止检查）已下沉到 zstock/common，
# zstock 侧只依赖那一层，不再反向 import web。这里 re-export 保持 web 侧 API 不变。
from zstock.common import job_context
from zstock.common.job_context import (
    JobLogHandler,
    get_current_job_id,
)

# re-export：兼容 web 侧既有调用（真正实现在 zstock.common.job_context）
check_job_aborted = job_context.check_job_aborted

logger = logging.getLogger(__name__)

# 隔离任务并发名额：最多 2 个同时跑，再多排队。
# 用 BoundedSemaphore 而不是 Lock：每个隔离任务独立开 Mongo 会话（max_pool=8），
# 2 路并发的连接数可控，同时避免所有重任务互相阻塞近十分钟。
ISOLATED_MAX_CONCURRENCY = 2
_isolated_slots = threading.BoundedSemaphore(ISOLATED_MAX_CONCURRENCY)
# 交易关键调度专用名额：与用户触发的回测/同步/因子测评隔离，避免重任务占满
# _isolated_slots 导致 9:15 集合竞价拍排队到窗口外而全天漏报。
_TRADING_MAX_CONCURRENCY = 1
_trading_slots = threading.BoundedSemaphore(_TRADING_MAX_CONCURRENCY)
# 交易名额等待上限（秒）：等不到就明确失败，不能让调度循环在 _acquire 里无限挂起。
_TRADING_ACQUIRE_TIMEOUT_SECONDS = 30.0
# 通用名额不限时（用户手动任务可以排队，且随时可手动终止），仅交易名额有上限。
# 每个定时任务在 zstock_jobs 里保留最近多少条「定时触发」记录。
# 盘中任务每分钟一拍，不裁剪会把「异步任务」列表刷满，反而看不到定点任务。
SCHEDULED_KEEP = 30
_job_log_handler: Optional[JobLogHandler] = None
_job_log_handler_lock = threading.Lock()


def ensure_job_log_handler() -> None:
    """挂一次 JobLogHandler，不拆除 Web / 文件 handler。"""
    global _job_log_handler
    with _job_log_handler_lock:
        if _job_log_handler is not None:
            root = logging.getLogger()
            if _job_log_handler in root.handlers:
                return
        handler = JobLogHandler(level=logging.INFO)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logging.getLogger().addHandler(handler)
        _job_log_handler = handler


@dataclass
class Job:
    id: str
    kind: str
    status: str = "queued"  # queued | running | ok | error
    message: str = ""
    created_at: str = ""
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    result: Any = None
    logs: List[str] = field(default_factory=list)
    params: Dict[str, Any] = field(default_factory=dict)
    abort_requested: bool = False


class JobStore:
    def __init__(self) -> None:
        self._jobs: Dict[str, Job] = {}
        # _jobs 同时被主循环（路由/调度）与隔离线程（log_sink/终止检查）访问，
        # 用 RLock 保护，避免 list() 排序时并发增删触发 dict changed size。
        self._jobs_lock = threading.RLock()
        # 显式持有后台任务引用：asyncio.create_task 的返回值若不被引用，
        # 可能被 GC 提前回收导致「立即跑」任务无声消失。
        self._bg_tasks: set = set()

    def get(self, job_id: str) -> Optional[Job]:
        with self._jobs_lock:
            return self._jobs.get(job_id)

    def list(self, limit: int = 50) -> List[Job]:
        with self._jobs_lock:
            rows = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        return rows[:limit]

    def create(
        self,
        kind: str,
        message: str = "",
        *,
        params: Optional[Dict[str, Any]] = None,
    ) -> Job:
        job = Job(
            id=uuid.uuid4().hex[:12],
            kind=kind,
            message=message,
            created_at=datetime.now(timezone.utc).isoformat(),
            params=dict(params or {}),
        )
        with self._jobs_lock:
            self._jobs[job.id] = job
        return job

    def log(self, job_id: str, line: str) -> None:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if job:
                job.logs.append(line)

    def request_abort(self, job_id: str) -> Optional[Job]:
        """标记终止；隔离线程在批次间隙 / 抢锁前后会检查并退出。

        不立刻改 ``error``：保持 queued/running，便于 UI 显示「终止中」；
        由 runner 在检查点退出后再收口为 error。
        """
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            if job.status not in ("queued", "running"):
                return job
            if job.abort_requested:
                return job
            job.abort_requested = True
            job.message = "终止中，等待当前批次结束"
            job.logs.append("用户请求终止")
            return job

    def is_aborted(self, job_id: str) -> bool:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            return bool(job and job.abort_requested)

    def raise_if_aborted(self, job_id: Optional[str] = None) -> None:
        jid = job_id or get_current_job_id()
        if jid and self.is_aborted(jid):
            raise RuntimeError("已手动终止")

    async def run(
        self,
        kind: str,
        coro_factory: Callable[[Job], Awaitable[Any]],
        message: str = "",
        *,
        isolated: bool = False,
        params: Optional[Dict[str, Any]] = None,
        wait: bool = False,
        on_finally: Optional[Callable[[Job], Any]] = None,
        slot_group: str = "user",
    ) -> Job:
        """提交后台任务。

        默认 ``wait=False``：create_task 后立即返回（Web 路由的「立即跑」）。
        ``wait=True``：直接 await runner，返回时 job 已收口（status / result /
        finished_at 都已写回 Mongo）。定时调度循环用这个模式——它本来就是
        「到点执行一次、跑完才进下一拍」的串行语义，同步等待既能复用同一套
        zstock_jobs 执行记录，也避免 create_task 抢跑导致 next_run 重复触发。
        """
        job = self.create(kind, message=message, params=params)
        await self._persist(job)
        if (params or {}).get("trigger") == "scheduled":
            await self._prune_scheduled(kind)

        async def _runner() -> None:
            try:
                if job.abort_requested:
                    # 2026-12-21 修复（5）：排队中就被终止时旧逻辑直接 return，
                    # 任务永久停在 queued（无 error/无 finished_at）；这里正常收口。
                    job.status = "error"
                    job.message = "已手动终止"
                    job.finished_at = job.finished_at or datetime.now(timezone.utc).isoformat()
                    await self._persist(job)
                    return
                # 非隔离：立刻 running。隔离：等锁期间保持 queued，获锁后再标 running。
                if not isolated:
                    job.status = "running"
                    job.started_at = job.started_at or datetime.now(timezone.utc).isoformat()
                    await self._persist(job)
                else:
                    pool = "交易调度专用" if slot_group == "trading" else f"最多 {ISOLATED_MAX_CONCURRENCY} 个"
                    job.logs.append(f"排队等待并发名额（{pool}）…")
                    await self._persist(job)
                try:
                    if isolated:
                        job.result = await asyncio.to_thread(
                            self._run_isolated, job, coro_factory, slot_group
                        )
                    else:
                        token = job_context.set_current_job_id(job.id)
                        try:
                            ensure_job_log_handler()
                            self.raise_if_aborted(job.id)
                            job.result = await coro_factory(job)
                        finally:
                            job_context.reset_current_job_id(token)
                    if job.abort_requested:
                        job.status = "error"
                        job.message = "已手动终止"
                    else:
                        from web.backend.job_result import interpret_job_result

                        st, msg = interpret_job_result(job.result)
                        job.status = st
                        job.message = (
                            msg if st == "error" else (job.message or msg)
                        )
                except asyncio.CancelledError:
                    # 取消（停机/强制取消）时让隔离线程看到终止标记：若它还排在
                    # 并发名额队列里，会立刻抛「已手动终止」退出，不再等到名额后开跑。
                    job.abort_requested = True
                    await self._mark_cancelled(job)
                    raise
                except Exception as e:
                    if job.abort_requested or "已手动终止" in str(e):
                        job.status = "error"
                        job.message = "已手动终止"
                    else:
                        job.status = "error"
                        job.message = str(e)
                        job.logs.append(traceback.format_exc())
                finally:
                    job.finished_at = job.finished_at or datetime.now(timezone.utc).isoformat()
                    await self._persist(job)
            except asyncio.CancelledError:
                # 取消也可能发生在进入 coro 之前的 running 落库阶段；
                # 不把 job 永久粘在 queued/running，否则下次启动会被当成幽灵任务。
                # 同样置终止标记，避免排队中的隔离线程拿到名额后继续执行。
                job.abort_requested = True
                if job.status in ("queued", "running"):
                    await self._mark_cancelled(job)
                raise
            finally:
                # 不管 runner 是否真正进入 coro（排队中被终止时不会调用 _run），
                # 都要执行清理回调（调度器占位释放等），避免占位泄漏到超时自愈。
                if on_finally is not None:
                    try:
                        res = on_finally(job)
                        if hasattr(res, "__await__"):
                            await res
                    except Exception:
                        logger.exception("job on_finally 清理回调失败")

        if wait:
            await _runner()
        else:
            task = asyncio.create_task(_runner())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            await asyncio.sleep(0)
        return job

    async def _mark_cancelled(self, job: Job) -> None:
        """取消收口：补齐错误状态与结束时间并落库，避免幽灵任务。"""
        job.status = "error"
        job.message = "任务已取消（事件循环关闭或主动取消）"
        job.finished_at = job.finished_at or datetime.now(timezone.utc).isoformat()
        await self._persist(job)

    async def _prune_scheduled(self, kind: str, keep: int = SCHEDULED_KEEP) -> None:
        """裁剪旧的定时记录；Mongo 和进程内字典一起清，避免合并列表时复活。"""
        try:
            from web.backend import job_persist

            ids = await job_persist.prune_scheduled_jobs(kind, keep)
        except Exception as e:
            logger.debug("prune scheduled jobs skip: %s", e)
            return
        with self._jobs_lock:
            for jid in ids:
                self._jobs.pop(jid, None)

    @staticmethod
    async def _persist(job: Job) -> None:
        try:
            from web.backend.job_persist import upsert_job

            await upsert_job(job)
        except Exception as e:
            logger.error("job 状态写库失败（进程内任务仍有效）: %s", e)

    @staticmethod
    def _acquire_isolated_slot(
        job: Job,
        slots: Optional[threading.BoundedSemaphore] = None,
        timeout: Optional[float] = None,
    ) -> None:
        """等待并发名额；等待期间仍可响应手动终止，超时则放弃本次执行。

        ``timeout=None``：一直等（通用池）；交易名额传有界秒数，超时抛错让
        调用方拿到明确失败，而不是让调度循环无限挂在队列里。
        """
        slots = slots if slots is not None else _isolated_slots
        deadline = (time.monotonic() + timeout) if timeout else None
        while True:
            if job.abort_requested:
                raise RuntimeError("已手动终止")
            if slots.acquire(timeout=0.5):
                return
            if deadline is not None and time.monotonic() >= deadline:
                raise RuntimeError(
                    f"等待交易并发名额超时（{int(timeout)}s），本次放弃执行"
                )

    @staticmethod
    def _run_isolated(
        job: Job,
        coro_factory: Callable[[Job], Awaitable[Any]],
        slot_group: str = "user",
    ) -> Any:
        slots = _trading_slots if slot_group == "trading" else _isolated_slots
        timeout = _TRADING_ACQUIRE_TIMEOUT_SECONDS if slot_group == "trading" else None
        JobStore._acquire_isolated_slot(job, slots, timeout)
        try:
            if job.abort_requested:
                raise RuntimeError("已手动终止")
            # 拿到名额后才进入 running，列表里排队任务不再误显示为执行中
            if job.status == "queued":
                job.status = "running"
                job.started_at = datetime.now(timezone.utc).isoformat()
                job.logs.append("已获并发名额，开始执行")
            return asyncio.run(JobStore._run_isolated_async(job, coro_factory))
        finally:
            slots.release()

    @staticmethod
    async def _run_isolated_async(
        job: Job,
        coro_factory: Callable[[Job], Awaitable[Any]],
    ) -> Any:
        """在隔离循环里用临时连接跑任务，不碰全局 Motor 客户端。"""
        from zstock.common.utils.db_utils import isolated_mongo_session

        token = job_context.set_current_job_id(job.id)
        try:
            ensure_job_log_handler()
            job_store.raise_if_aborted(job.id)
            async with isolated_mongo_session(max_pool=8, min_pool=1):
                job_store.raise_if_aborted(job.id)
                await JobStore._persist(job)
                return await coro_factory(job)
        finally:
            job_context.reset_current_job_id(token)


job_store = JobStore()

# 把 web 的 JobStore 实现注册给 zstock/common 的任务上下文：日志 sink、
# 终止检查、日志 handler 安装器。这样 zstock 侧只 import job_context 即可，
# 不再反向依赖 web；未 import job_store 的纯 CLI / 单测里这些回调为空操作。
job_context.bind_job_hooks(
    log_sink=lambda jid, line: job_store.log(jid, line),
    abort_checker=lambda: job_store.is_aborted(get_current_job_id()),
    log_handler_installer=ensure_job_log_handler,
)
