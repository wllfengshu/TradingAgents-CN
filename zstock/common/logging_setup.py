"""程序执行日志统一落盘到项目根 ``logs/``。"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Union

PathLike = Union[str, Path]


def project_root() -> Path:
    # zstock/common/logging_setup.py → 项目根
    return Path(__file__).resolve().parents[2]


def logs_dir() -> Path:
    d = project_root() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_log_path(script_name: str, *, stamped: bool = True) -> Path:
    safe = str(script_name).strip().replace(" ", "_") or "zstock"
    if stamped:
        return logs_dir() / f"{safe}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    return logs_dir() / f"{safe}.log"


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
    """配置 root logger：可选控制台 + 文件（默认 ``logs/<script>_时间戳.log``）。

    ``log_file`` 显式传入时按该路径写（单测可用临时目录）。

    Web 隔离任务上下文（``job_store.get_current_job_id()`` 有值）下**不拆除**
    已有 handler，改走 ``attach_file_log``，避免拆掉 ``web_backend.log``。
    """
    try:
        from web.backend.job_store import ensure_job_log_handler, get_current_job_id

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
        root.addHandler(sh)

    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(f_fmt)
    root.addHandler(fh)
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

    Web API 进程里跑 nightly_pipeline 时用这个：既保留 ``logs/web_backend.log``，
    又单独生成 ``logs/nightly_pipeline_*.log`` 供调度日志预览读取。
    同一路径已挂过则复用，避免重复写。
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
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(level)
    root.addHandler(fh)
    return path
