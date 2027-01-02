"""实盘下单开关。

暂停后拒绝向券商提交新委托，夜跑、影子账和复盘不受影响。
状态写在 output/runtime/live_trading.json，进程重启后仍然有效。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STATE_PATH = PROJECT_ROOT / "output" / "runtime" / "live_trading.json"
_SHANGHAI = timezone(timedelta(hours=8))


def _now() -> str:
    return datetime.now(_SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def read_live_switch() -> Dict[str, Any]:
    if not STATE_PATH.is_file():
        return {"paused": False, "reason": "", "updated_at": None}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.error("读取实盘开关失败，按未暂停处理: %s", exc)
        return {"paused": False, "reason": "开关文件损坏", "updated_at": None}
    if not isinstance(data, dict):
        return {"paused": False, "reason": "", "updated_at": None}
    return {
        "paused": bool(data.get("paused")),
        "reason": str(data.get("reason") or ""),
        "updated_at": data.get("updated_at"),
    }


def live_orders_paused() -> bool:
    return bool(read_live_switch().get("paused"))


def set_live_paused(paused: bool, reason: str = "") -> Dict[str, Any]:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "paused": bool(paused),
        "reason": str(reason or ("手动暂停实盘" if paused else "")),
        "updated_at": _now(),
    }
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)
    logger.warning("实盘开关已更新 paused=%s reason=%s", payload["paused"], payload["reason"])
    return payload
