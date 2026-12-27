"""PostgreSQL 连接配置（data_management 层内唯一读取 PG_* 的地方）。

取值优先级：进程环境变量 > 项目根 `.env` 的 PG_* 键 > 默认值。
默认值对齐本地开发实例（docs/pg_migration_plan.md 3.6），密码没有默认值、必须由环境或 .env 提供。
项目已全量切到 PostgreSQL，不存在多后端开关。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict

_PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _load_env_file() -> None:
    """把项目根 .env 里尚未设置的环境变量填进来（只处理 PG_*，忽略其余）。"""
    env_path = _PROJECT_ROOT / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key.startswith("PG_"):
            continue
        os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def pg_settings() -> Dict[str, Any]:
    """返回 PG 连接参数。PG_DATABASE 默认即 zstock（库名已定，见计划书 3.6）。"""
    _load_env_file()
    return {
        "host": os.environ.get("PG_HOST", "127.0.0.1"),
        "port": int(os.environ.get("PG_PORT", "5432")),
        "dbname": os.environ.get("PG_DATABASE", "zstock"),
        "user": os.environ.get("PG_USER", "postgres"),
        "password": os.environ.get("PG_PASSWORD", ""),
        "connect_timeout": int(os.environ.get("PG_CONNECT_TIMEOUT", "10")),
    }
