import os
import time

import pytest

from zstock.data_management.script import nightly_pipeline_lock as npl
from zstock.data_management.script.nightly_pipeline_lock import (
    NightlyPipelineLock,
    nightly_pipeline_locked,
)


def test_pipeline_lock_exclusive(tmp_path):
    path = tmp_path / "pipeline.lock"
    a = NightlyPipelineLock(path)
    b = NightlyPipelineLock(path)
    assert a.acquire() is True
    assert b.acquire() is False
    a.release()
    assert b.acquire() is True
    b.release()


def test_pid_alive_non_positive_and_error_paths(monkeypatch):
    assert npl._pid_alive(0) is False
    assert npl._pid_alive(-1) is False

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    assert npl._pid_alive(9999) is True

    def raise_oserror(pid, sig):
        raise OSError("no such process")

    monkeypatch.setattr(os, "kill", raise_oserror)
    assert npl._pid_alive(9999) is False

    monkeypatch.setattr(os, "name", "nt")
    assert npl._pid_alive(os.getpid()) is True
    assert npl._pid_alive(0x7FFFFFFF) is False

    monkeypatch.setattr(npl, "os", type("FakeOS", (), {"name": "nt"})())
    # ctypes 异常兜底：在 Windows 分支强制异常
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *a, **kw):
        if name == "ctypes":
            raise ImportError("no ctypes")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert npl._pid_alive(123) is False


def test_read_lock_and_stale_detection(tmp_path, monkeypatch):
    missing = tmp_path / "missing.lock"
    assert npl._read_lock(missing) == (None, None)
    assert npl._lock_is_stale(missing) is True
    assert npl.active_lock_holder(missing) is None

    bad = tmp_path / "bad.lock"
    bad.write_text("not-a-pid\nnot-a-time\n", encoding="utf-8")
    assert npl._read_lock(bad) == (None, None)
    # 内容损坏但 mtime 很新时不算过期，避免误删其它进程的锁
    assert npl._lock_is_stale(bad) is False
    # stat 失败则保守判为过期
    class _Unstatable:
        def stat(self):
            raise OSError("stat failed")

    assert npl._lock_is_stale(_Unstatable()) is True

    monkeypatch.setattr(npl, "_pid_alive", lambda pid: True)
    alive = tmp_path / "alive.lock"
    alive.write_text(f"{os.getpid()}\n{time.time()}\n", encoding="utf-8")
    assert npl.active_lock_holder(alive) == os.getpid()
    assert npl._lock_is_stale(alive) is False

    old = tmp_path / "old.lock"
    old.write_text(f"{os.getpid()}\n{time.time() - npl._MAX_AGE_SECONDS - 10}\n", encoding="utf-8")
    assert npl._lock_is_stale(old) is True
    assert npl.active_lock_holder(old) is None

    dead = tmp_path / "dead.lock"
    dead.write_text(f"{os.getpid()}\n{time.time()}\n", encoding="utf-8")
    monkeypatch.setattr(npl, "_pid_alive", lambda pid: False)
    assert npl._lock_is_stale(dead) is True


def test_acquire_clears_stale_lock_and_handles_unlink_fallback(tmp_path, monkeypatch):
    path = tmp_path / "pipeline.lock"
    path.write_text(f"{os.getpid()}\n{time.time() - npl._MAX_AGE_SECONDS - 10}\n", encoding="utf-8")
    lock = NightlyPipelineLock(path)
    assert lock.acquire() is True
    lock.release()
    assert not path.exists()

    # 老版本 Path.unlink 不接受 missing_ok 时走 TypeError 兜底
    path.write_text(f"{os.getpid()}\n{time.time() - npl._MAX_AGE_SECONDS - 10}\n", encoding="utf-8")

    class OldPath(type(path)):
        def unlink(self, *a, **kw):
            if "missing_ok" in kw:
                raise TypeError("unexpected kwarg")
            return super().unlink()

    old = OldPath(path)
    lock2 = NightlyPipelineLock(old)
    assert lock2.acquire() is True
    lock2.release()


def test_release_handles_missing_closed_fd_and_foreign_holder(tmp_path, monkeypatch):
    path = tmp_path / "pipeline.lock"
    lock = NightlyPipelineLock(path)
    lock.release()  # 未获取过，直接返回
    assert lock.acquire() is True
    lock.release()
    assert not path.exists()

    # fd 已关闭时 os.close 抛异常也被吞，继续删锁
    lock._fd = 12345

    class _OsProxy:
        def __getattr__(self, name):
            return getattr(os, name)

        @staticmethod
        def close(fd):
            raise OSError("already closed")

    monkeypatch.setattr(npl, "os", _OsProxy())
    path.write_text(f"{os.getpid()}\n{time.time()}\n", encoding="utf-8")
    lock.release()
    assert not path.exists()

    # 锁属于别的进程时不能误删
    path.write_text("999999\n1.0\n", encoding="utf-8")
    lock.release()
    assert path.exists()


def test_nightly_pipeline_locked_context_manager(tmp_path):
    path = tmp_path / "pipeline.lock"
    with nightly_pipeline_locked(path) as entered:
        assert entered is True
        with nightly_pipeline_locked(path) as second:
            assert second is False
    with nightly_pipeline_locked(path) as third:
        assert third is True

