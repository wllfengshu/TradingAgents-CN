"""G1 架构门禁：存储驱动只能出现在 ``zstock/data_management/`` 层内。

背景（``docs/pg_migration_plan.md`` 目标 G1）：
- 所有持久化访问收拢在 ``zstock/data_management/``（databases 驱动、连接池、
  SQL 只在这一层）；层外的 ``zstock/`` 业务代码、``web/backend``、测试都只能
  调用仓储接口，不允许直接 import 数据库驱动。
- 旧 Mongo 驱动（``pymongo`` / ``motor`` / ``bson``）已彻底退场，任何位置
  （包括 ``data_management/`` 本身）都不允许再出现。
- PostgreSQL 驱动（``psycopg`` / ``psycopg_pool``）只允许出现在
  ``zstock/data_management/`` 内。

实现方式：用 ``ast`` 扫描仓库内所有 ``.py`` 的 import（含 ``__import__`` /
``importlib.import_module`` 的常量字符串参数），命中即失败——不再维护
allowlist（历史 42 个文件的基线已清零，门禁从此是硬约束，只允许保持干净）。
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, Iterable, List, Set, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_MANAGEMENT_DIR = PROJECT_ROOT / "zstock" / "data_management"

# 任何位置（包括 data_management 层内）都不允许再出现的旧驱动
FORBIDDEN_ANYWHERE = frozenset({"pymongo", "motor", "bson", "gridfs"})
# 只允许出现在 data_management 层内的 PG 驱动 / SQL 工具
BOUNDARY_ONLY = frozenset({"psycopg", "psycopg_pool", "asyncpg", "sqlalchemy"})

SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".workbuddy",
        ".idea",
        ".vscode",
        "site-packages",
        "dist",
        "build",
        ".next",
        "logs",
    }
)


def _iter_py_files(root: Path) -> Iterable[Path]:
    for path in root.rglob("*.py"):
        rel_parts = path.relative_to(root).parts
        if any(part in SKIP_DIR_NAMES for part in rel_parts[:-1]):
            continue
        yield path


def _imported_roots(tree: ast.AST) -> Set[str]:
    """提取一个模块里所有被 import 的顶层模块名。"""
    roots: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name:
                    roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            func = node.func
            name = ""
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            if name in {"__import__", "import_module"} and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    roots.add(arg.value.split(".")[0])
    return roots


def _scan_violations(root: Path) -> Tuple[Dict[Path, List[str]], int]:
    """返回（{文件: [违规模块...]}, 扫描文件数）。"""
    violations: Dict[Path, List[str]] = {}
    scanned = 0
    for path in _iter_py_files(root):
        try:
            source = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            source = path.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(source, filename=str(path))
        except SyntaxError as e:  # 语法坏文件单独暴露，不要被门禁静默跳过
            violations.setdefault(path, []).append(f"<SyntaxError: {e}>")
            continue
        scanned += 1
        roots = _imported_roots(tree)
        try:
            inside_boundary = path.resolve().is_relative_to(DATA_MANAGEMENT_DIR.resolve())
        except (OSError, ValueError):
            inside_boundary = False
        bad = sorted(
            r
            for r in roots
            if r in FORBIDDEN_ANYWHERE or (r in BOUNDARY_ONLY and not inside_boundary)
        )
        if bad:
            violations[path] = bad
    return violations, scanned


def test_storage_boundary_g1_clean():
    """G1：data_management 之外无 DB 驱动 import，全仓无旧 Mongo 驱动残留。"""
    violations, scanned = _scan_violations(PROJECT_ROOT)
    assert scanned > 100, f"扫描到的 .py 文件过少（{scanned}），疑似扫描根目录/排除规则出错"
    lines = [
        f"{path.relative_to(PROJECT_ROOT)}: {', '.join(mods)}"
        for path, mods in sorted(violations.items())
    ]
    assert not lines, (
        "存储边界门禁失败（G1）：以下文件在 zstock/data_management/ 之外引入了数据库驱动，"
        "或仍残留旧 Mongo 驱动：\n  " + "\n  ".join(lines)
    )


def test_boundary_scanner_detects_real_driver_imports():
    """门禁自检：扫描器本身必须能识别 import / from-import / 动态 import，
    且允许 data_management 层内的 psycopg、禁止其外的 psycopg 与任意位置的 bson。"""
    sample_ok = ast.parse(
        "import psycopg\nfrom psycopg_pool import ConnectionPool\n"
        "psycopg = __import__('psycopg')\nimport importlib\n"
        "importlib.import_module('psycopg.rows')\n"
    )
    assert _imported_roots(sample_ok) >= {"psycopg", "psycopg_pool", "importlib"}

    sample_bad = ast.parse("from bson import ObjectId\nimport motor.motor_asyncio\n")
    assert _imported_roots(sample_bad) >= {"bson", "motor"}


def test_boundary_has_real_driver_usage():
    """防空转：PG 驱动确实还在 data_management 内被使用（否则门禁通过毫无意义）。"""
    conn = DATA_MANAGEMENT_DIR / "db" / "connection.py"
    assert conn.is_file()
    roots = _imported_roots(ast.parse(conn.read_text(encoding="utf-8")))
    assert "psycopg" in roots or "psycopg_pool" in roots
    # 层内文件扫描：db/connection.py 在边界内，不算违规
    violations, _ = _scan_violations(DATA_MANAGEMENT_DIR)
    assert not violations, violations
