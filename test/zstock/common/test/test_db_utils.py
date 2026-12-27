"""db_utils：生命周期包装（init/close）委托给 db.connection，不连真实库。"""

from __future__ import annotations

import pytest

from zstock.common.utils import db_utils


@pytest.mark.asyncio
async def test_init_zstock_database_delegates_to_init_storage(monkeypatch):
    called = []
    monkeypatch.setattr(
        "zstock.data_management.db.connection.init_storage", lambda: called.append("init")
    )
    await db_utils.init_zstock_database()
    assert called == ["init"]


@pytest.mark.asyncio
async def test_close_zstock_database_delegates_to_close_storage(monkeypatch):
    called = []
    monkeypatch.setattr(
        "zstock.data_management.db.connection.close_storage", lambda: called.append("close")
    )
    await db_utils.close_zstock_database()
    assert called == ["close"]


@pytest.mark.asyncio
async def test_init_propagates_errors(monkeypatch):
    def _boom():
        raise RuntimeError("no db")

    monkeypatch.setattr("zstock.data_management.db.connection.init_storage", _boom)
    with pytest.raises(RuntimeError, match="no db"):
        await db_utils.init_zstock_database()
