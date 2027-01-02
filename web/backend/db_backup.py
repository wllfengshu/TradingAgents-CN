"""每日 PostgreSQL 备份。

库在 WSL 的宝塔 PostgreSQL 里，Windows 侧没有 pg_dump。
备份写到 D:\\zstock_backups，因为 E 盘剩余空间不够放下整库导出。
每次导出后用 pg_restore --list 确认文件可读，并只保留最近 7 份。
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

BACKUP_DIR = Path("D:/zstock_backups")
KEEP = 7
WSL_DISTRO = "Ubuntu-24.04"
PG_DUMP = "/www/server/pgsql/bin/pg_dump"
PG_RESTORE = "/www/server/pgsql/bin/pg_restore"
_SHANGHAI = timezone(timedelta(hours=8))


def _stamp() -> str:
    return datetime.now(_SHANGHAI).strftime("%Y%m%d_%H%M%S")


def _wsl_path(path: Path) -> str:
    resolved = path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    rest = resolved.as_posix().split(":", 1)[-1]
    return f"/mnt/{drive}{rest}"


def _run_wsl(args: List[str], *, timeout: int) -> subprocess.CompletedProcess:
    cmd = ["wsl", "-d", WSL_DISTRO, "-u", "root", "--", *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def latest_backup() -> Dict[str, Any]:
    if not BACKUP_DIR.is_dir():
        return {"exists": False}
    dumps = sorted(BACKUP_DIR.glob("zstock_*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not dumps:
        return {"exists": False}
    newest = dumps[0]
    meta_path = newest.with_suffix(".json")
    meta: Dict[str, Any] = {}
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            meta = {}
    return {
        "exists": True,
        "path": str(newest),
        "mtime": datetime.fromtimestamp(newest.stat().st_mtime, _SHANGHAI).strftime("%Y-%m-%d %H:%M:%S"),
        "verified": bool(meta.get("verified")),
        "size_mb": round(newest.stat().st_size / 1024 / 1024, 1),
    }


def _prune() -> None:
    dumps = sorted(BACKUP_DIR.glob("zstock_*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in dumps[KEEP:]:
        try:
            old.unlink()
            meta = old.with_suffix(".json")
            if meta.is_file():
                meta.unlink()
        except OSError as exc:
            logger.warning("删除过期备份失败 %s: %s", old, exc)


def run_backup() -> Dict[str, Any]:
    """导出 zstock 库并校验目录可读。失败时不删除已有备份。"""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(BACKUP_DIR)
    if usage.free < 40 * 1024 ** 3:
        raise RuntimeError(f"D 盘剩余 {usage.free / 1024 ** 3:.1f} GB，不足以安全备份")

    from zstock.data_management.db.config import pg_settings

    cfg = pg_settings()
    stamp = _stamp()
    target = BACKUP_DIR / f"zstock_{stamp}.dump"
    partial = BACKUP_DIR / f"zstock_{stamp}.dump.partial"
    wsl_partial = _wsl_path(partial)

    env_prefix = []
    password = str(cfg.get("password") or "")
    # 密码只放进 WSL 进程环境，不写进命令行和日志。
    dump_cmd = (
        f"PGPASSWORD={_shell_quote(password)} {PG_DUMP} "
        f"-h 127.0.0.1 -p {int(cfg.get('port') or 5432)} "
        f"-U {_shell_quote(str(cfg.get('user') or 'postgres'))} "
        f"-d {_shell_quote(str(cfg.get('dbname') or 'zstock'))} "
        f"-Fc -f {_shell_quote(wsl_partial)}"
    )
    logger.info("开始备份数据库到 %s", target)
    dumped = _run_wsl(["bash", "-lc", dump_cmd], timeout=3600)
    if dumped.returncode != 0 or not partial.is_file() or partial.stat().st_size <= 0:
        if partial.exists():
            partial.unlink()
        err = (dumped.stderr or dumped.stdout or "pg_dump 失败").strip()
        raise RuntimeError(err[:300])

    listed = _run_wsl([PG_RESTORE, "--list", wsl_partial], timeout=180)
    if listed.returncode != 0 or "TABLE" not in (listed.stdout or ""):
        partial.unlink(missing_ok=True)
        err = (listed.stderr or listed.stdout or "备份文件无法读取").strip()
        raise RuntimeError(f"备份校验失败: {err[:240]}")

    partial.replace(target)
    meta = {
        "verified": True,
        "created_at": datetime.now(_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S"),
        "size_bytes": target.stat().st_size,
        "database": cfg.get("dbname"),
    }
    target.with_suffix(".json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _prune()
    logger.info("数据库备份完成 %s size=%s", target.name, target.stat().st_size)
    return {"ok": True, "path": str(target), **meta}


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def backup_is_fresh(max_age_hours: float = 36.0) -> bool:
    info = latest_backup()
    if not info.get("exists") or not info.get("verified"):
        return False
    path = Path(str(info["path"]))
    age = datetime.now().timestamp() - path.stat().st_mtime
    return age <= max_age_hours * 3600
