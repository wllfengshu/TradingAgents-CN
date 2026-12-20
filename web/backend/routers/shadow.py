"""影子账户：夜跑算出的目标持仓快照（只读展示）。

2026-12-19 起数据存 MongoDB（zstock_shadow_snapshots / zstock_shadow_receipts），
由 zstock.data_management.shadow_store 统一读写。夜跑在 T 日晚执行时：按库内最新
行情日算策略，落库标签 trade_date 为 T 的下一工作日（见 live_target.write_shadow_snapshot
与 payload.signal_trade_date）。盘前/早盘读「当天」标签快照。

流水线日志仍为 logs/nightly_pipeline/<执行当晚>.log，与影子账交易日无关。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter

from web.backend.stock_names import KNOWN_DISPLAY_NAMES as _CODE_NAMES
from zstock.common.config.strategy_config import load_strategy_params
from zstock.strategy_management.market_book import (
    VOLATILITY_REGIME_LABELS,
    normalize_volatility_regime,
)

router = APIRouter(prefix="/api/trade/shadow", tags=["shadow"])

_GRADE_LABEL = {"red": "红灯（防守）", "yellow": "黄灯（中性）", "green": "绿灯（进攻）"}
_STATE_LABEL = {"defense": "防守", "attack": "进攻", "neutral": "中性", "balance": "均衡"}


def _label(value: Any, table: Dict[str, str]) -> str:
    key = str(value or "").strip()
    return table.get(key, key or "—")


def _volatility_brake_cfg() -> Dict[str, Any]:
    params = load_strategy_params()
    return (params.get("book_regime") or {}).get("volatility_brake") or {}


def _load_receipt(trade_date: str) -> Optional[Dict[str, Any]]:
    """从 MongoDB 读某个快照交易日的调仓回执；不存在返回 None。"""
    from zstock.data_management import shadow_store

    payload = shadow_store.load_receipt(trade_date)
    return payload if isinstance(payload, dict) and payload else None


def _load_snapshot(payload: Dict[str, Any]) -> Dict[str, Any]:
    """把一份影子账快照 payload 转成前端展示结构（配回执、标注调仓状态）。"""
    trade_date = str(payload.get("trade_date") or "")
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
            "rebalance_status": by_code.get(code.split(".")[0], "pending"),
        })
    holdings.sort(key=lambda x: x["weight"], reverse=True)

    executed = receipt is not None
    brake = _volatility_brake_cfg()
    vol_regime = normalize_volatility_regime(payload, brake)
    return {
        "trade_date": trade_date,
        "market_grade": payload.get("market_grade"),
        "market_grade_label": _label(payload.get("market_grade"), _GRADE_LABEL),
        "book_state": payload.get("book_state"),
        "book_state_label": _label(payload.get("book_state"), _STATE_LABEL),
        "volatility_regime": vol_regime,
        "volatility_regime_label": VOLATILITY_REGIME_LABELS.get(vol_regime, vol_regime),
        "rebalance": {
            "executed": executed,
            "status": (receipt or {}).get("status") if executed else None,
            "executed_at": (receipt or {}).get("executed_at") if executed else None,
            "execution_date": (receipt or {}).get("execution_date") if executed else None,
        },
        "holdings": holdings,
    }


def load_shadow_snapshots() -> Dict[str, Any]:
    """从 MongoDB 读取全部影子账快照，按交易日倒序（最新在前）。"""
    from zstock.data_management import shadow_store

    result: Dict[str, Any] = {"available": False, "latest": None, "history": [], "error": None}
    docs = shadow_store.list_snapshots()
    if not docs:
        result["error"] = "影子账（MongoDB）里没有快照"
        return result
    history: List[Dict[str, Any]] = []
    errors: List[str] = []
    for payload in reversed(docs):
        try:
            history.append(_load_snapshot(payload))
        except Exception as e:
            errors.append(f"{payload.get('trade_date')}: {e}")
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
