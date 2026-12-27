"""全量测试的根夹具：把测试统一固定到独立的 PostgreSQL 测试库。

背景：2026-12-27 起数据层唯一存储是 PostgreSQL，``PG_DATABASE`` 默认指向
生产库 ``zstock``（见 ``zstock/data_management/db/config.py``）。UT 里既有
用真库验证 SQL 的用例（同步脚本、审计脚本），也有大量用内存 stub 的用例；
前者绝不能写生产库，所以这里在 pytest 收集任何测试模块之前把进程环境变量
``PG_DATABASE`` 固定为测试库（默认 ``zstock_ut``，可用 ``ZSTOCK_TEST_PG_DATABASE``
覆盖），与生产库彻底隔离。

测试库准备（只需一次）::

    .venv/Scripts/python.exe -c "from zstock.data_management.db.migrate_runner import apply_schema; apply_schema()"

（带上 ``PG_DATABASE=zstock_ut``，脚本会按 001~004 建表并记录 schema_migrations。）
"""
from __future__ import annotations

import os

_TEST_DB = (os.environ.get("ZSTOCK_TEST_PG_DATABASE") or "zstock_ut").strip()

if _TEST_DB in ("", "zstock"):
    raise RuntimeError(
        "测试禁止使用生产库 zstock：请用 ZSTOCK_TEST_PG_DATABASE 指定独立测试库（默认 zstock_ut）"
    )

# 进程环境变量优先级高于 .env（db/config.py 的 _load_env_file 用 setdefault），
# 这里提前写入即可保证后续所有 zstock 模块都连测试库。
os.environ["PG_DATABASE"] = _TEST_DB
