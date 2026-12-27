"""夜跑跨进程互斥锁：避免多实例同时写 PostgreSQL / stockdb / 因子。"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

_LOCK_PATH = Path(__file__).resolve().parent / "output" / "nightly" / "pipeline.lock"
_MAX_AGE_SECONDS = 6 * 3600.0


class NightlyPipelineLockError(RuntimeError):
    """未能获取夜跑锁（另有实例在跑）。"""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel.OpenProcess(0x1000, False, pid)
            if handle:
                kernel.CloseHandle(handle)
                return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_lock(path: Path) -> Tuple[Optional[int], Optional[float]]:
    try:
        lines = path.read_text(encoding="utf-8").strip().splitlines()
        pid = int(lines[0]) if lines else None
        started = float(lines[1]) if len(lines) > 1 else None
        return pid, started
    except Exception:
        return None, None


def _lock_is_stale(path: Path) -> bool:
    pid, started = _read_lock(path)
    now = time.time()
    if started is not None and now - started > _MAX_AGE_SECONDS:
        return True
    if pid is not None and not _pid_alive(pid):
        return True
    try:
        if now - path.stat().st_mtime > _MAX_AGE_SECONDS:
            return True
    except OSError:
        return True
    return False


def active_lock_holder(path: Optional[Path] = None) -> Optional[int]:
    """当前持有夜跑锁且仍存活的进程 pid；无锁/锁已过期返回 None。

    只读检查，不清理锁文件（清理仍由 acquire 负责）。供调度器/CLI 在
    读取 state 时判断「另一个进程正在跑夜跑」，避免 import 时把运行中的
    last_status='running' 误改写成「进程重启，上次夜跑已中断」。
    """
    target = path or _LOCK_PATH
    if not target.is_file():
        return None
    if _lock_is_stale(target):
        return None
    pid, _ = _read_lock(target)
    if pid is not None and _pid_alive(pid):
        return pid
    return None


class NightlyPipelineLock:
    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or _LOCK_PATH
        self._fd: Optional[int] = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_file() and _lock_is_stale(self.path):
            logger.error("清除过期夜跑锁 %s", self.path)
            try:
                self.path.unlink(missing_ok=True)  # py3.8+ on 3.14 ok
            except TypeError:
                try:
                    self.path.unlink()
                except OSError:
                    pass
        payload = f"{os.getpid()}\n{time.time()}\n".encode("utf-8")
        try:
            self._fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(self._fd, payload)
            logger.info("夜跑锁已获取 pid=%s path=%s", os.getpid(), self.path)
            return True
        except FileExistsError:
            holder, _ = _read_lock(self.path)
            logger.error(
                "夜跑锁被占用 lock=%s holder_pid=%s，拒绝启动第二个 pipeline",
                self.path,
                holder,
            )
            return False

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if not self.path.is_file():
            return
        holder, _ = _read_lock(self.path)
        if holder != os.getpid():
            return
        try:
            self.path.unlink()
        except OSError as e:
            logger.error("释放夜跑锁失败: %s", e)
        else:
            logger.info("夜跑锁已释放 path=%s", self.path)


class nightly_pipeline_locked:
    """context manager：未拿到锁时 ``entered`` 为 False。"""

    def __init__(self, path: Optional[Path] = None) -> None:
        self._lock = NightlyPipelineLock(path)
        self.entered = False

    def __enter__(self) -> bool:
        self.entered = self._lock.acquire()
        return self.entered

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.entered:
            self._lock.release()

