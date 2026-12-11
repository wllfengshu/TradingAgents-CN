"""data.py 异步任务的日志文件接线：
1. _ACTION_LOG_NAME 必须覆盖 _ACTIONS 里的每一个 action，否则新加的 action
   会悄悄落到兜底的 f"data_{action}" 文件夹，和其它同类任务用的脚本名不一致。
2. _run 包装器（attach_file_log + 把路径塞进 result["log_file"]）在
   _dispatch 返回各种形态的 dict 时都要正确工作，不覆盖已有的同名 key。

这个文件需要 fastapi（data.py 顶层 import），用项目 .venv 跑：
    .venv/Scripts/python.exe -m pytest test/web/test/test_data_log_file.py
"""

from __future__ import annotations

import pytest

from web.backend.routers import data as data_mod


def test_action_log_name_covers_every_action():
    missing = data_mod._ACTIONS - set(data_mod._ACTION_LOG_NAME)
    assert not missing, f"_ACTION_LOG_NAME 没有覆盖这些 action: {missing}"
    # 值本身不能是空字符串（attach_file_log 会把空字符串兜底成 "zstock"，
    # 悄悄把好几个 action 的日志混到同一个文件夹）。
    for action, name in data_mod._ACTION_LOG_NAME.items():
        assert name.strip(), f"{action} 对应的日志文件夹名不能为空"


class _FakeJob:
    id = "fake-job-id"


@pytest.mark.asyncio
async def test_attach_log_and_run_injects_log_file(tmp_path, monkeypatch):
    """_attach_log_and_run 必须：1）真的调用 attach_file_log 落一份按天
    文件；2）把路径塞进 dispatch 返回的 dict 里当 log_file；3）用的文件夹名
    来自 _ACTION_LOG_NAME 映射，不是 action 本身的原始字符串。"""
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "project_root", lambda: tmp_path)

    async def _dispatch(job):
        return {"ok": True}

    out = await data_mod._attach_log_and_run(_FakeJob(), "ohlcv", _dispatch)
    assert out["ok"] is True
    assert "log_file" in out
    # "ohlcv" 映射到 "sync_ohlcv"，不是 "ohlcv" 或兜底的 "data_ohlcv"。
    assert "sync_ohlcv" in out["log_file"]
    assert "ohlcv" not in out["log_file"].replace("sync_ohlcv", "")


@pytest.mark.asyncio
async def test_attach_log_and_run_does_not_overwrite_existing_log_file(tmp_path, monkeypatch):
    """如果 dispatch 自己的返回值里已经带了 log_file（目前没有任何 action
    这么做，但防止以后改动踩到这个坑），不能被这层包装覆盖掉。"""
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "project_root", lambda: tmp_path)

    async def _dispatch(job):
        return {"ok": True, "log_file": "already-set-by-action"}

    out = await data_mod._attach_log_and_run(_FakeJob(), "lhb", _dispatch)
    assert out["log_file"] == "already-set-by-action"


@pytest.mark.asyncio
async def test_attach_log_and_run_falls_back_for_unmapped_action(tmp_path, monkeypatch):
    """_ACTION_LOG_NAME 漏了的 action（理论上不该发生，被上面那条覆盖率
    测试挡住了）仍要有个安全的兜底名字，不能直接 KeyError。"""
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "project_root", lambda: tmp_path)

    async def _dispatch(job):
        return {"ok": True}

    out = await data_mod._attach_log_and_run(_FakeJob(), "some_future_action", _dispatch)
    assert "data_some_future_action" in out["log_file"]
