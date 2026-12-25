"""程序执行日志统一落盘到项目根 ``logs/``。"""

from __future__ import annotations

import logging
import os
import sys
import threading
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Union

PathLike = Union[str, Path]


# 当前正在执行的任务日志脚本名。attach_file_log 挂到 root 的文件 handler
# 默认会收到 root 上所有 logger 的记录；Web 进程里多个定时任务共存时，
# 一个任务的日志（如盘中每分钟刷 QMT 报错）会串进别的任务文件（如盘后复盘）。
# 每个任务执行前设置这个变量，文件 handler 用 _ScriptLogFilter 只放行属于自己的
# 记录。CLI 独立进程 / 未设置时放行全部，保持单任务场景兼容。
_active_log_script: ContextVar[Optional[str]] = ContextVar(
    "active_log_script", default=None
)

# 按结束日补跑历史任务时，日志文件也要落在「交易日」那天的文件里，而不是
# 运行当天：default_log_path 默认用 datetime.now()，补跑 12-18 会在 12-19
# 点按钮时生成 2026-12-19.log。这个 ContextVar 由 routers/data.py 的手动
# 任务包装器设置，随 asyncio.to_thread / 隔离线程传播到执行体内部所有
# default_log_path 调用（夜跑流水线自己的 _setup_logging 也在其中）。
_active_log_day: ContextVar[Optional[str]] = ContextVar(
    "active_log_day", default=None
)


def set_active_log_script(name: Optional[str]):
    """返回 token，调用方负责 reset（ContextVar 语义）。"""
    global _active_script_total
    cv_token = _active_log_script.set(name)
    if name:
        with _active_script_lock:
            _active_script_runs[name] = _active_script_runs.get(name, 0) + 1
            _active_script_total += 1
    return _LogScriptToken(cv_token, name)


def reset_active_log_script(token) -> None:
    global _active_script_total
    if isinstance(token, _LogScriptToken):
        _active_log_script.reset(token.cv_token)
        name = token.script
        if name:
            with _active_script_lock:
                left = _active_script_runs.get(name, 0) - 1
                if left > 0:
                    _active_script_runs[name] = left
                else:
                    _active_script_runs.pop(name, None)
                _active_script_total = max(0, _active_script_total - 1)
        return
    _active_log_script.reset(token)


def set_active_log_day(day: Optional[str]):
    """覆盖按天日志文件的日期标签（YYYY-MM-DD）；返回 token，调用方负责 reset。"""
    return _active_log_day.set(day)


def reset_active_log_day(token) -> None:
    _active_log_day.reset(token)


class _LogScriptToken:
    """set_active_log_script 的返回句柄：ContextVar token + 活跃计数归属。"""

    __slots__ = ("cv_token", "script")

    def __init__(self, cv_token, script: Optional[str]) -> None:
        self.cv_token = cv_token
        self.script = script


# 进程内当前处于「活跃运行」的任务脚本计数（跨线程/上下文）。
# 用于区分两种情况下的 current=None：
#   - 独立 CLI 单任务、从未设置过归属标记 → 放行全部 handler（历史兼容）；
#   - Web 后端里某个任务正在执行 → 主循环/其它线程的日志 current 也是 None，
#     不能放行，否则会漏进正在执行任务的文件。
_active_script_runs: Dict[str, int] = {}
_active_script_total = 0
_active_script_lock = threading.Lock()


class _ScriptLogFilter(logging.Filter):
    """只让当前任务（或进程内无任务运行时）的日志进入本文件 handler。"""

    def __init__(self, script_name: str) -> None:
        super().__init__()
        self.script_name = script_name

    def filter(self, record: logging.LogRecord) -> bool:
        current = _active_log_script.get()
        if current is not None:
            return current == self.script_name
        # 未标记归属：只有进程内没有任何活跃任务时才放行（CLI 单任务兼容）。
        # 否则这条记录来自主循环/其它线程，不能串进正在写的任务文件。
        with _active_script_lock:
            return _active_script_total == 0


class _NoWarningFilter(logging.Filter):
    """兜底把 WARNING 记录升级为 ERROR（handler 层）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno == logging.WARNING:
            record.levelno = logging.ERROR
            record.levelname = "ERROR"
        return True


# 系统日志只保留「正常(INFO)」和「错误(ERROR)」两级，不产生 WARNING 级别。
# 项目源码已全部改用 logger.error；这里在 Logger.handle 分发前统一把任何
# WARNING 升级为 ERROR，兜底第三方库（uvicorn / akshare / motor 等）以及
# 后续新增代码，保证落盘日志和控制台都不会再出现 WARNING。
_NO_WARNING_POLICY_INSTALLED = False
_ORIGINAL_LOGGER_HANDLE = logging.Logger.handle


def _handle_without_warnings(self, record: logging.LogRecord) -> None:
    if record.levelno == logging.WARNING:
        record.levelno = logging.ERROR
        record.levelname = "ERROR"
    return _ORIGINAL_LOGGER_HANDLE(self, record)


def install_no_warning_policy() -> None:
    """幂等安装全局「无 WARNING 级别」策略（导入本模块时自动执行）。"""
    global _NO_WARNING_POLICY_INSTALLED
    if _NO_WARNING_POLICY_INSTALLED:
        return
    logging.Logger.handle = _handle_without_warnings
    _NO_WARNING_POLICY_INSTALLED = True


def project_root() -> Path:
    # zstock/common/logging_setup.py → 项目根
    return Path(__file__).resolve().parents[2]


def logs_dir() -> Path:
    d = project_root() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def output_dir(*parts: str) -> Path:
    """项目根 ``output/`` 下的产物目录（任务报告 / 调度 state / JSON / 状态文件）。

    与 ``logs_dir`` 对称：所有层的可落盘产物都从这里派生，避免各模块再手写
    ``Path(__file__).resolve().parents[N] / "output"`` 造成路径漂移。
    """
    d = project_root() / "output"
    for part in parts:
        piece = str(part).strip().replace("\\", "/").strip("/")
        if piece:
            d = d / piece
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_log_path(script_name: str, *, stamped: bool = True) -> Path:
    """``stamped=True``：``logs/<script_name>/<YYYY-MM-DD>.log``——按脚本
    （也就是每个会被按钮/调度触发的任务）单开一个文件夹，文件夹里一天一个
    文件，同一天内反复跑（反复点同一个按钮、反复调参）追加写
    （``FileHandler`` 默认 append 模式），不再按每次调用生成一个带完整
    时间戳的新文件。2026-12-10 之前是 ``<script>_<时间戳>.log`` 平铺在
    ``logs/`` 根目录，跑几次回测、调几次参数就能堆出几十个同名前缀的文件，
    目录本身不可读，也没法简单回答"这个脚本今天都跑了什么"。

    ``stamped=False`` 的调用方（比如 ``web_backend``——要跨天连续一份文件
    方便多天维度的 AI 日志分析）完全不受影响，还是原来的单文件语义，不进
    子文件夹。
    """
    safe = str(script_name).strip().replace(" ", "_") or "zstock"
    if stamped:
        d = logs_dir() / safe
        d.mkdir(parents=True, exist_ok=True)
        # 补跑历史交易日时按 set_active_log_day 指定的日期命名；未设置时
        # 仍是运行当天，实时/CLI/其它 action 的行为完全不变。
        day = _active_log_day.get() or datetime.now().strftime("%Y-%m-%d")
        return d / f"{day}.log"
    return logs_dir() / f"{safe}.log"


def _write_run_banner(path: Path, script_name: str) -> None:
    """按天分文件后，同一天可能被多次追加（反复点同一个按钮/反复跑同一个
    脚本）。这里直接 open().write() 写一行分隔横线，不走 logging handler——
    不管 root logger 级别或各 handler 的过滤规则怎么设，这行横线都一定会
    写进去，方便人工在一份文件里认出"新的一次运行从这里开始"。
    """
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(
                f"\n{'=' * 20} {script_name} 启动 "
                f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} "
                f"pid={os.getpid()} {'=' * 20}\n"
            )
    except OSError:
        pass


class _DayRollingFileHandler(logging.FileHandler):
    """常驻进程按天自动切换 ``logs/<script_name>/<YYYY-MM-DD>.log``。

    ``FileHandler`` 一旦打开就一直写同一个文件，Web 常驻进程（如 web_backend）
    或跨午夜的长任务在 00:00 后仍会写进昨天的日志。这里在每次 emit 前按
    ``_active_log_day``（补跑历史交易日时指定）或系统当天检查日期，跨天时
    关闭旧流、按新日期重开并写启动分隔线；``baseFilename`` 同步更新，
    ``attach_file_log`` 的去重与 ``action_log`` 的跨天清理逻辑照常生效。
    """

    def __init__(self, script_name: str, encoding: str = "utf-8") -> None:
        self.script_name = script_name
        self._current_day = _active_log_day.get() or datetime.now().strftime("%Y-%m-%d")
        super().__init__(self._path_for_day(self._current_day), encoding=encoding)

    def _path_for_day(self, day: str) -> Path:
        d = logs_dir() / self.script_name
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{day}.log"

    def emit(self, record: logging.LogRecord) -> None:
        day = _active_log_day.get() or datetime.now().strftime("%Y-%m-%d")
        if day != self._current_day:
            self.close()
            self._current_day = day
            self.baseFilename = str(self._path_for_day(day))
            self.stream = self._open()
            _write_run_banner(Path(self.baseFilename), self.script_name)
        super().emit(record)


def setup_logging(
    script_name: str,
    *,
    log_file: Optional[PathLike] = None,
    level: int = logging.INFO,
    console: bool = True,
    stamped: bool = True,
    file_fmt: Optional[str] = None,
    console_fmt: Optional[str] = None,
) -> Path:
    """配置 root logger：可选控制台 + 文件（默认见 ``default_log_path``：
    ``stamped=True`` 时 ``logs/<script>/<日期>.log``，``stamped=False`` 时
    ``logs/<script>.log``）。

    ``log_file`` 显式传入时按该路径写（单测可用临时目录）。

    Web 隔离任务上下文（``job_store.get_current_job_id()`` 有值）下**不拆除**
    已有 handler，改走 ``attach_file_log``，避免拆掉 ``logs/web_backend/<日期>.log``。
    """
    try:
        from zstock.common.job_context import ensure_job_log_handler, get_current_job_id

        if get_current_job_id():
            path = attach_file_log(
                script_name,
                log_file=log_file,
                level=level,
                stamped=stamped,
                file_fmt=file_fmt,
            )
            ensure_job_log_handler()
            return path
    except Exception:
        pass

    path = Path(log_file) if log_file is not None else default_log_path(
        script_name, stamped=stamped
    )
    path.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)

    # 文件日志带完整日期，供跨天关联/AI 分析；控制台日志保留仅时间，交互时更简洁。
    file_datefmt = "%Y-%m-%d %H:%M:%S"
    console_datefmt = "%H:%M:%S"
    f_fmt = logging.Formatter(
        file_fmt or "%(asctime)s %(levelname)-7s %(message)s", datefmt=file_datefmt
    )
    c_fmt = logging.Formatter(console_fmt or "%(message)s", datefmt=console_datefmt)

    if console:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(c_fmt)
        sh.addFilter(_NoWarningFilter())
        root.addHandler(sh)

    if log_file is None and stamped:
        fh = _DayRollingFileHandler(script_name)
        path = Path(fh.baseFilename)
    else:
        fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(f_fmt)
    fh.addFilter(_NoWarningFilter())
    root.addHandler(fh)
    _write_run_banner(path, script_name)
    return path


def attach_file_log(
    script_name: str,
    *,
    log_file: Optional[PathLike] = None,
    level: int = logging.INFO,
    stamped: bool = True,
    file_fmt: Optional[str] = None,
) -> Path:
    """给 root logger **追加**文件 handler，不拆除已有控制台/Web 落盘。

    Web API 进程里跑 nightly_pipeline 时用这个：既保留 ``logs/web_backend/<日期>.log``，
    又单独生成 ``logs/nightly_pipeline/<日期>.log`` 供调度日志预览读取。
    同一路径已挂过则复用，避免重复写（也不会重复写启动横线）。
    """
    path = Path(log_file) if log_file is not None else default_log_path(
        script_name, stamped=stamped
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    resolved = str(path.resolve())

    root = logging.getLogger()
    root.setLevel(min(root.level or level, level))
    for h in root.handlers:
        if isinstance(h, logging.FileHandler):
            try:
                existing = str(Path(getattr(h, "baseFilename", "")).resolve())
                if existing.lower() == resolved.lower():
                    return path
            except Exception:
                continue

    fmt = logging.Formatter(
        file_fmt or "%(asctime)s  %(levelname)-7s  %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if log_file is None and stamped:
        fh = _DayRollingFileHandler(script_name)
        path = Path(fh.baseFilename)
    else:
        fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(level)
    fh.addFilter(_NoWarningFilter())
    fh.addFilter(_ScriptLogFilter(script_name))
    root.addHandler(fh)
    _write_run_banner(path, script_name)
    return path


install_no_warning_policy()
