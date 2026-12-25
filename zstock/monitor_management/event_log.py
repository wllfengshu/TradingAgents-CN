"""AI 触发与企微消息的本地事件日志。

追加写 ``output/monitor_events.jsonl``。发送/调用失败不能反过来打断业务，
所以 ``record_event`` 自己吞掉落盘异常。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)

_MAX_KEEP = 2000
_TRIM_TO = 1500
_lock = threading.Lock()
_source: ContextVar[str] = ContextVar("zstock_monitor_event_source", default="")
_SECRET_RE = re.compile(r"(key=|Bearer\s+)[^\s&)'\"]+", re.IGNORECASE)


def events_path() -> Path:
    override = os.environ.get("MONITOR_EVENTS_PATH", "").strip()
    if override:
        return Path(override)
    from zstock.common.logging_setup import output_dir

    return output_dir() / "monitor_events.jsonl"


@contextmanager
def event_source(name: str) -> Iterator[None]:
    """给同一次调用链打上来源（盘前体检 / 实时告警）。"""
    token = _source.set(name)
    try:
        yield
    finally:
        _source.reset(token)


def current_source(default: str) -> str:
    return _source.get() or default


def redact(text: str) -> str:
    return _SECRET_RE.sub(r"\1***", str(text or ""))


def record_event(
    kind: str,
    status: str,
    summary: str,
    *,
    source: str = "",
    detail: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    doc = {
        "id": uuid.uuid4().hex[:12],
        "kind": kind,
        "status": status,
        "source": source or current_source(kind),
        "summary": redact(summary)[:500],
        "created_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "detail": _redact_obj(detail or {}),
    }
    try:
        _append(doc)
    except Exception as e:
        logger.debug("monitor event 落盘跳过: %s", e)
    return doc


def list_events(*, kind: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
    rows = _read_all()
    if kind:
        rows = [row for row in rows if row.get("kind") == kind]
    # 同一时刻的后写入排在前面
    indexed = list(enumerate(rows))
    indexed.sort(key=lambda pair: (str(pair[1].get("created_at") or ""), pair[0]), reverse=True)
    rows = [row for _, row in indexed]
    return rows[: max(1, int(limit))]


def _append(doc: Dict[str, Any]) -> None:
    path = events_path()
    line = json.dumps(doc, ensure_ascii=False)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        _trim_unlocked(path)


def _trim_unlocked(path: Path) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    if len(lines) <= _MAX_KEEP:
        return
    kept = [ln for ln in lines[-_TRIM_TO:] if ln.strip()]
    path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")


def _read_all() -> List[Dict[str, Any]]:
    path = events_path()
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: List[Dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)[:8000]
    if isinstance(value, dict):
        return {str(k): _redact_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_obj(v) for v in value[:50]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact(str(value))[:2000]
