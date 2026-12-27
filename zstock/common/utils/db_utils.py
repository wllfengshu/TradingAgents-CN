"""zstock 的存储生命周期入口与项目 .env 加载（PostgreSQL）。

数据库连接池由 ``zstock.data_management.db.connection`` 统一管理（同步池 +
ContextVar 隔离会话）。本模块只保留两个被大量脚本引用的生命周期入口和 .env 加载函数：
    - ``init_zstock_database`` → ``init_storage``（建池并探活）
    - ``close_zstock_database`` → ``close_storage``（关池）
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)


def _load_project_env() -> None:
    """把项目根目录 .env 填进环境变量，不覆盖进程里已经设置的值。

    仅支持简单 KEY=VALUE 格式（不含多行值、转义字符、export 前缀）。
    项目未引入 python-dotenv，如需高级特性再迁移。
    """
    env_path = Path(__file__).resolve().parents[3] / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


async def init_zstock_database() -> None:
    """初始化 PostgreSQL 存储（建连接池并探活）。重复调用安全。"""
    from zstock.data_management.db.connection import init_storage

    init_storage()


async def close_zstock_database() -> None:
    """关闭 PostgreSQL 连接池（隔离会话内不触碰全局池）。"""
    from zstock.data_management.db.connection import close_storage

    close_storage()
