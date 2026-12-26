"""涨跌停/拒买拒卖等限价拦截留痕，供日结摘要汇总。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Dict, List, Optional

from zstock.common.logging_setup import output_dir

logger = logging.getLogger(__name__)

_LIMIT_LOG_DIR = output_dir("limit_blocks")
_LOCK = Lock()


def record_limit_block(
    *,
    code: str,
    side: str,
    reason: str,
    trade_date: Optional[str] = None,
    extra: Optional[Dict[str, Any]] = None,
    order_id: Optional[str] = None,
) -> None:
    """追加一条拦截记录（JSONL，按自然日分文件）。

    order_id 提升到顶层，供 18:00 盘后对账精确回写到 zstock_orders；
    兼容调用方放在 extra["order_id"] 的老写法（broker.py 三处即如此）。
    """
    now_sh = datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
    day = (trade_date or now_sh.strftime("%Y-%m-%d"))[:10]
    row = {
        "at": now_sh.isoformat(sep=" ", timespec="seconds"),
        "trade_date": day,
        "code": str(code or "").strip(),
        "side": str(side or "").lower(),
        "reason": str(reason or "").strip(),
    }
    oid = str(order_id or (extra or {}).get("order_id") or "").strip()
    if oid:
        row["order_id"] = oid
    if extra:
        row["extra"] = extra
    _LIMIT_LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = _LIMIT_LOG_DIR / f"{day}.jsonl"
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with _LOCK:
        with path.open("a", encoding="utf-8") as f:
            f.write(line)
    logger.info("LIMIT_BLOCK %s", row)


def load_limit_blocks(trade_date: str) -> List[Dict[str, Any]]:
    path = _LIMIT_LOG_DIR / f"{trade_date[:10]}.jsonl"
    if not path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out

