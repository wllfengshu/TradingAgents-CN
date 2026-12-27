"""数据库隔离护栏：pytest 进程绝不允许连生产库 zstock。"""

from __future__ import annotations

import pytest

from zstock.data_management.db import connection as conn


def test_pool_params_refuses_prod_db_under_pytest(monkeypatch):
    monkeypatch.setenv("PG_DATABASE", "zstock")
    monkeypatch.setenv("PG_PASSWORD", "secret")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_x.py::test_y (call)")
    with pytest.raises(RuntimeError, match="禁止连接生产库 zstock"):
        conn._pool_params()


def test_pool_params_allows_test_db_under_pytest(monkeypatch):
    monkeypatch.setenv("PG_DATABASE", "zstock_ut")
    monkeypatch.setenv("PG_PASSWORD", "secret")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_x.py::test_y (call)")
    cfg = conn._pool_params()
    assert cfg["dbname"] == "zstock_ut"


def test_pool_params_allows_prod_db_outside_pytest(monkeypatch):
    # 生产进程（无 PYTEST_CURRENT_TEST）连 zstock 是正常路径，不受护栏影响
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("PG_DATABASE", "zstock")
    monkeypatch.setenv("PG_PASSWORD", "secret")
    cfg = conn._pool_params()
    assert cfg["dbname"] == "zstock"
