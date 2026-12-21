"""影子账户：夜跑算出的目标持仓快照（只读展示）。

2026-12-19 起数据存 MongoDB（zstock_shadow_snapshots / zstock_shadow_receipts），
由 zstock.data_management.shadow_store 统一读写。夜跑在 T 日晚执行时：按库内最新
行情日算策略，落库标签 trade_date 为 T 的下一工作日（见 live_target.write_shadow_snapshot
与 payload.signal_trade_date）。盘前/早盘读「当天」标签快照。

流水线日志仍为 logs/nightly_pipeline/<执行当晚>.log，与影子账交易日无关。
"""
from __future__ import annotations

import logging
from bisect import bisect_right
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter

from web.backend.stock_names import KNOWN_DISPLAY_NAMES as _CODE_NAMES
from zstock.common.config.strategy_config import load_strategy_params
from zstock.strategy_management.market_book import (
    VOLATILITY_REGIME_LABELS,
    normalize_volatility_regime,
    replay_volatility_brake,
    resolve_volatility_brake,
)
from zstock.strategy_management.sentiment import score_market_from_closes

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/trade/shadow", tags=["shadow"])

_GRADE_LABEL = {"red": "红灯（防守）", "yellow": "黄灯（中性）", "green": "绿灯（进攻）"}
_STATE_LABEL = {"defense": "防守", "attack": "进攻", "neutral": "中性", "balance": "均衡"}

# 影子账「是否完成调仓」只展示最终结论，细节（拒单/涨跌停/撤单失败等）去订单页看。
# 盘后按订单终态收敛；没有盘后数据时（历史快照/未跑盘后）用早盘状态兜底。
_REBALANCE_RESULT_LABELS = {
    "completed": "完成调仓", "partial": "部分完成", "failed": "调仓失败",
    "unfilled": "未成交", "pending": "待执行", "unchanged": "无需调仓",
}
_POSTMARKET_TO_RESULT = {
    "filled": "completed", "partial": "partial", "unchanged": "unchanged",
    "rejected": "failed", "cancel_failed": "failed", "limit_blocked": "failed",
    "unfilled": "unfilled", "cancelled": "unfilled",
    "no_order": "pending",
}
_EARLY_TO_RESULT = {
    "submitted": "pending", "pending": "pending", "deferred": "pending",
    "cancel_pending": "pending", "failed": "pending", "unchanged": "unchanged",
}


def _conclude_rebalance(postmarket: Optional[str], early: Optional[str]) -> str:
    """盘后终态优先，回退早盘状态，收敛成粗粒度结论。"""
    if postmarket:
        return _POSTMARKET_TO_RESULT.get(postmarket, "pending")
    return _EARLY_TO_RESULT.get(early or "", "pending")


def _label(value: Any, table: Dict[str, str]) -> str:
    key = str(value or "").strip()
    return table.get(key, key or "—")


_INDEX_CODE = "399300"
_STATE_BY_GRADE = {"green": "attack", "yellow": "neutral", "red": "defense"}


def _volatility_brake_cfg() -> Dict[str, Any]:
    params = load_strategy_params()
    return (params.get("book_regime") or {}).get("volatility_brake") or {}


def _load_index_closes() -> Tuple[List[str], List[float]]:
    """读取沪深300日线收盘序列，供影子账按检测同口径重算灯色/波动档位。

    2026-12-21 修复：影子账快照里的 market_grade / volatility_regime 是夜跑当时
    写入的，历史快照（尤其迁库前生成的）可能缺 volatility_regime 或仍是旧口径；
    页面直接展示会与「任务与夜跑」手动检测结果不一致。这里按检测脚本同一数据
    源（zstock_ohlcv 399300 日线）和同一生产函数重算，检测结果与快照值一致时
    自然一致，字段缺失/过期时也不会退回「常态」。
    """
    from zstock.data_management.shadow_store import get_sync_database

    try:
        db = get_sync_database()
        coll = db["zstock_ohlcv"]
        query = {"code": _INDEX_CODE, "period": "D"}
        try:
            cursor = coll.find(query, {"_id": 0, "trade_date": 1, "close": 1})
        except TypeError:
            cursor = coll.find(query)
        rows = [
            r for r in cursor
            if isinstance(r, dict)
            and str(r.get("trade_date") or "")
            and r.get("close") not in (None, "")
        ]
    except Exception as exc:
        logger.warning("影子账重算市场状态：读取沪深300日线失败（回退快照字段）: %s", exc)
        return [], []
    rows.sort(key=lambda r: str(r.get("trade_date"))[:10])
    dates: List[str] = []
    closes: List[float] = []
    for r in rows:
        try:
            close = float(r.get("close"))
        except (TypeError, ValueError):
            continue
        if close <= 0:
            continue
        dates.append(str(r.get("trade_date"))[:10])
        closes.append(close)
    return dates, closes


def _build_vol_path(
    dates: List[str],
    closes: List[float],
    brake: Dict[str, Any],
) -> Optional[List[Any]]:
    """一次重放整条指数波动序列，供所有快照按 signal 日索引取档位。

    波动重放是前缀计算：完整序列在索引 idx 处的确认档位，与把序列截断到 idx
    再重放一次取最后一天完全一致。此前每份快照都截断后调用
    resolve_volatility_brake，6 份快照 = 6 次 O(n) 重放（6055 天 × 6 ≈ 0.8s），
    把影子账接口拖到 ~1s。这里只算一次，计算失败返回 None 让调用方回退。
    """
    if not dates or not closes:
        return None
    try:
        return replay_volatility_brake(closes, {**brake, "enabled": True})
    except Exception:
        logger.warning("影子账波动档位预计算失败（回退逐份重算）", exc_info=True)
        return None


def _compute_market_status(
    signal_day: str,
    dates: List[str],
    closes: List[float],
    brake: Dict[str, Any],
    vol_path: Optional[List[Any]] = None,
) -> Optional[Dict[str, str]]:
    """按与两个检测脚本完全相同的口径，算出某信号日的灯色与波动档位。

    - 灯色：score_market_from_closes(closes[:idx+1], params=None)
      （与 run_light_detector._run_detection 一致）
    - 波动：优先取 vol_path[idx]（一次重放后按日期索引，与逐份重放等价）；
      没有预计算结果时回退 resolve_volatility_brake(closes[:idx+1], enabled)
      （与 run_volatility_detector._run_detection 一致）
    数据不足/计算异常返回 None，调用方回退使用快照存储字段。
    """
    day = str(signal_day or "")[:10]
    if not day or not dates or not closes:
        return None
    idx = bisect_right(dates, day) - 1
    if idx < 0:
        return None
    closes_upto = closes[: idx + 1]
    try:
        res = score_market_from_closes(closes_upto, params=None)
        detail = res.get("detail") if isinstance(res, dict) else None
        if isinstance(detail, dict) and detail.get("reason") in (
            "data_insufficient", "trend_gap_nan"
        ):
            return None
        grade = str((res or {}).get("market_risk_level") or "").lower()
        if grade not in ("red", "yellow", "green"):
            return None
        enabled = {**brake, "enabled": True}
        vol_window = int(brake.get("vol_window", 20) or 20)
        confirm = max(1, int(brake.get("confirm_days", 5) or 5))
        if len(closes_upto) < vol_window + confirm + 2:
            return None
        if vol_path is not None and idx < len(vol_path):
            snap = vol_path[idx]
            if snap is None:
                return None
            regime = str(snap.confirmed_regime or "").lower()
        else:
            _, regime = resolve_volatility_brake(closes_upto, enabled)
            regime = str(regime or "").lower()
        if regime not in VOLATILITY_REGIME_LABELS:
            return None
    except Exception:
        logger.warning("影子账重算市场状态失败 %s（回退快照字段）", day, exc_info=True)
        return None
    return {"market_grade": grade, "volatility_regime": regime}


def _load_receipt(trade_date: str) -> Optional[Dict[str, Any]]:
    """从 MongoDB 读某个快照交易日的调仓回执；不存在返回 None。"""
    from zstock.data_management import shadow_store

    payload = shadow_store.load_receipt(trade_date)
    return payload if isinstance(payload, dict) and payload else None


def _load_snapshot(
    payload: Dict[str, Any],
    *,
    index_dates: Optional[List[str]] = None,
    index_closes: Optional[List[float]] = None,
    vol_path: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """把一份影子账快照 payload 转成前端展示结构（配回执、标注调仓状态）。"""
    trade_date = str(payload.get("trade_date") or "")
    receipt = _load_receipt(trade_date)
    by_code = {
        str(k).split(".")[0]: str(v)
        for k, v in ((receipt or {}).get("by_code") or {}).items()
    }
    # 18:00 盘后按订单终态生成的真实调仓结果（替代早盘 submitted 的误导展示）；
    # 只在回执写过该字段时才有，历史快照/未跑盘后则为 None。
    postmarket_by_code = {
        str(k).split(".")[0]: str(v)
        for k, v in ((receipt or {}).get("postmarket_by_code") or {}).items()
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
        code_key = code.split(".")[0]
        early_status = by_code.get(code_key, "pending")
        postmarket_status = postmarket_by_code.get(code_key)
        conclusion = _conclude_rebalance(postmarket_status, early_status)
        holdings.append({
            "code": code,
            "name": _CODE_NAMES.get(code, code),
            "weight": weight,
            "rebalance_status": conclusion,
            "rebalance_result_label": _REBALANCE_RESULT_LABELS.get(conclusion, "待执行"),
            "rebalance_detail": {
                "early": early_status,
                "postmarket": postmarket_status,
            },
        })
    holdings.sort(key=lambda x: x["weight"], reverse=True)

    executed = receipt is not None
    brake = _volatility_brake_cfg()
    grade = str(payload.get("market_grade") or "").lower() or None
    book_state = payload.get("book_state")
    vol_regime = normalize_volatility_regime(payload, brake)
    # 2026-12-21：市场灯色 / 市场波动按检测脚本同一口径重算，优先于快照存储值，
    # 保证影子账页与「任务与夜跑」手动检测结果一致（含历史快照字段缺失的场景）。
    computed = _compute_market_status(
        str(payload.get("signal_trade_date") or trade_date),
        index_dates or [],
        index_closes or [],
        brake,
        vol_path=vol_path,
    )
    if computed:
        grade = computed["market_grade"]
        vol_regime = computed["volatility_regime"]
        book_state = _STATE_BY_GRADE.get(grade, book_state)
    return {
        "trade_date": trade_date,
        "market_grade": grade,
        "market_grade_label": _label(grade, _GRADE_LABEL),
        "book_state": book_state,
        "book_state_label": _label(book_state, _STATE_LABEL),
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
    try:
        index_dates, index_closes = _load_index_closes()
    except Exception:
        logger.warning("影子账读取指数数据失败，回退快照状态字段", exc_info=True)
        index_dates, index_closes = [], []
    vol_path = _build_vol_path(index_dates, index_closes, _volatility_brake_cfg())
    history: List[Dict[str, Any]] = []
    errors: List[str] = []
    for payload in reversed(docs):
        try:
            history.append(_load_snapshot(
                payload, index_dates=index_dates, index_closes=index_closes,
                vol_path=vol_path,
            ))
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
