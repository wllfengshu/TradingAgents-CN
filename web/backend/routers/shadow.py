"""影子账户：夜跑算出的目标持仓快照（只读展示）。

数据来自 shadow/<trade_date>.json。夜跑在 T 日晚执行时：按库内最新行情日算策略，
落盘标签 trade_date 为 T 的下一工作日（见 live_target.write_shadow_snapshot 与
payload.signal_trade_date）。盘前/早盘读「当天」标签文件。

流水线日志仍为 logs/nightly_pipeline/<执行当晚>.log，与影子账文件名无关。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter

from web.backend.stock_names import KNOWN_DISPLAY_NAMES as _CODE_NAMES

router = APIRouter(prefix="/api/trade/shadow", tags=["shadow"])

SHADOW_DIR = Path(__file__).resolve().parents[3] / "zstock" / "strategy_management" / "script" / "output" / "shadow"
# 早盘任务写出的调仓回执目录（按快照交易日索引），与 job_scripts._base.REBALANCE_DIR 一致。
REBALANCE_DIR = Path(__file__).resolve().parents[3] / "web" / "backend" / "job_scripts" / "output" / "rebalance"

_GRADE_LABEL = {"red": "红灯（防守）", "yellow": "黄灯（中性）", "green": "绿灯（进攻）"}
_STATE_LABEL = {"defense": "防守", "attack": "进攻", "neutral": "中性", "balance": "均衡"}
_REGIME_LABEL = {
    "reversal": "反转",
    "trend": "趋势",
    "shock": "震荡",
    "sideway": "横盘",
    "momentum": "动量",
    "neutral": "中性",
}


def _label(value: Any, table: Dict[str, str]) -> str:
    key = str(value or "").strip()
    return table.get(key, key or "—")


def _load_receipt(trade_date: str) -> Optional[Dict[str, Any]]:
    """读某个快照交易日的调仓回执；不存在或损坏返回 None。"""
    if not trade_date or not REBALANCE_DIR.is_dir():
        return None
    path = REBALANCE_DIR / f"{trade_date}.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else None
    except Exception:
        return None


def _load_snapshot(path: Path) -> Dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    trade_date = str(payload.get("trade_date") or path.stem)
    receipt = _load_receipt(trade_date)
    by_code = {
        str(k).split(".")[0]: str(v)
        for k, v in ((receipt or {}).get("by_code") or {}).items()
    }

    holdings: List[Dict[str, Any]] = []
    for h in payload.get("holdings") or []:
        code = str(h.get("code") or "")
        if not code:
            continue
        try:
            weight = float(h.get("weight") or 0.0)
        except (TypeError, ValueError):
            weight = 0.0
        holdings.append({
            "code": code,
            "name": _CODE_NAMES.get(code, code),
            "weight": weight,
            # 无回执=尚未到执行日/还没执行；有回执按早盘结果标注。
            "rebalance_status": by_code.get(code.split(".")[0], "pending"),
        })
    holdings.sort(key=lambda x: x["weight"], reverse=True)

    executed = receipt is not None
    return {
        "trade_date": trade_date,
        "market_grade": payload.get("market_grade"),
        "market_grade_label": _label(payload.get("market_grade"), _GRADE_LABEL),
        "book_state": payload.get("book_state"),
        "book_state_label": _label(payload.get("book_state"), _STATE_LABEL),
        "regime": payload.get("regime"),
        "regime_label": _label(payload.get("regime"), _REGIME_LABEL),
        # 整批调仓情况；前端主要用每行的 rebalance_status。
        "rebalance": {
            "executed": executed,
            "status": (receipt or {}).get("status") if executed else None,
            "executed_at": (receipt or {}).get("executed_at") if executed else None,
            "execution_date": (receipt or {}).get("execution_date") if executed else None,
        },
        "holdings": holdings,
    }


def load_shadow_snapshots() -> Dict[str, Any]:
    """读取全部影子账快照，按交易日倒序（最新在前）。"""
    result: Dict[str, Any] = {"available": False, "latest": None, "history": [], "error": None}
    if not SHADOW_DIR.is_dir():
        result["error"] = f"影子账目录不存在: {SHADOW_DIR}"
        return result
    files = sorted(SHADOW_DIR.glob("*.json"), key=lambda p: p.stem, reverse=True)
    if not files:
        result["error"] = "影子账目录没有快照"
        return result
    history: List[Dict[str, Any]] = []
    errors: List[str] = []
    for path in files:
        try:
            history.append(_load_snapshot(path))
        except Exception as e:
            errors.append(f"{path.name}: {e}")
    if not history:
        result["error"] = "影子账快照全部读取失败：" + "；".join(errors[:3])
        return result
    result["available"] = True
    result["history"] = history
    result["latest"] = history[0]
    if errors:
        result["error"] = "部分快照读取失败：" + "；".join(errors[:3])
    return result


@router.get("")
async def get_shadow_snapshots() -> Dict[str, Any]:
    return load_shadow_snapshots()
