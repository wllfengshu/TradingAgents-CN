"""通用任务上下文：当前任务 id + 日志 hook + 终止检查。

web/backend/job_store.py 把进程内异步任务的通用部分放在这里，zstock 侧
（回测 / 同步 / 夜跑 / 执行管道）只需依赖本模块，不再反向 import web。

设计要点：
- 当前任务 id 用 ContextVar 存，隔离线程/异步任务各自独立；
- 日志 handler（``JobLogHandler``）与"是否已终止"都通过**注入回调**接 web 的
  JobStore 实现，默认回调为空——纯 CLI / 单测没有 web 进程时是空操作；
- web 侧在 import job_store 时调用 :func:`bind_job_hooks` 注册实现，行为与
  下沉前完全一致（见 web/backend/job_store.py）。
"""
from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Callable, Optional

logger = logging.getLogger(__name__)

_current_job_id: ContextVar[Optional[str]] = ContextVar(
    "zstock_current_job_id", default=None
)

# web 注入的回调：参数 (job_id, line) / () -> bool / () -> None
_log_sink: Optional[Callable[[str, str], None]] = None
_abort_checker: Optional[Callable[[], bool]] = None
_log_handler_installer: Optional[Callable[[], None]] = None


def get_current_job_id() -> Optional[str]:
    return _current_job_id.get()


def set_current_job_id(job_id: Optional[str]):
    """返回 token，调用方负责 reset（ContextVar 语义，与 web 侧一致）。"""
    return _current_job_id.set(job_id)


def reset_current_job_id(token) -> None:
    _current_job_id.reset(token)


# ---------------------------------------------------------------------------
# web 注入点
# ---------------------------------------------------------------------------
def bind_job_hooks(
    *,
    log_sink: Callable[[str, str], None],
    abort_checker: Callable[[], bool],
    log_handler_installer: Callable[[], None],
) -> None:
    """由 web/backend/job_store 在模块加载时注册，接上 JobStore 的真实实现。"""
    global _log_sink, _abort_checker, _log_handler_installer
    _log_sink = log_sink
    _abort_checker = abort_checker
    _log_handler_installer = log_handler_installer


class JobLogHandler(logging.Handler):
    """把 root logger 的 INFO+ 追加到当前任务的日志里。

    真正写日志的动作交给注入的 ``_log_sink``；无 web / 无当前任务时静默。
    """

    def emit(self, record: logging.LogRecord) -> None:
        jid = get_current_job_id()
        if not jid or _log_sink is None:
            return
        try:
            msg = self.format(record)
            if msg:
                _log_sink(jid, msg)
        except Exception:
            pass


def ensure_job_log_handler() -> None:
    """挂一次日志 handler；未注入 web 实现时为空操作。

    实际挂 handler 的动作也交给注入回调（web 侧要管理全局单例 + 锁），
    这里保留同名入口让 logging_setup.py 不必知道 web 的存在。
    """
    if _log_handler_installer is not None:
        _log_handler_installer()


def is_aborted() -> bool:
    """当前任务是否被请求终止；无 web / 无注入时恒为 False。"""
    if _abort_checker is not None:
        try:
            return bool(_abort_checker())
        except Exception:
            return False
    return False


def check_job_aborted() -> None:
    """供同步脚本在批次间隙调用；被终止时抛 RuntimeError，无任务时为空操作。"""
    if is_aborted():
        raise RuntimeError("已手动终止")
