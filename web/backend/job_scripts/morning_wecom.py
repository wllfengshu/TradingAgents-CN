"""9:15 早盘任务企微：每次跑完必推一条摘要，并附带当日 8:00 盘前体检结论（仅提示，不阻断下单）。"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ._base import PROJECT_ROOT, log_payload

logger = logging.getLogger(__name__)

PREMARKET_JSON_DIR = (
    PROJECT_ROOT / "zstock" / "monitor_management" / "script" / "output" / "premarket"
)

_RISK_LABEL = {
    "none": "无/未判",
    "low": "低",
    "medium": "中",
    "high": "高",
}

_STATUS_HEAD = {
    "ok": "完成",
    "error": "失败",
    "no_orders": "无需下单",
}

_BY_CODE_LABEL = {
    "submitted": "已提交",
    "deferred": "推迟至9:30补发",
    "cancel_pending": "卖单撤单在途/未新挂",
    "failed": "失败",
    "unchanged": "无需调仓",
    "pending": "处理中",
}


def load_premarket_brief(trade_date: str) -> Dict[str, Any]:
    """读当天盘前 JSON；缺失时返回 available=False。"""
    day = str(trade_date or "").strip()[:10]
    if not day:
        return {"available": False, "error": "无交易日"}
    path = PREMARKET_JSON_DIR / f"{day}.json"
    if not path.is_file():
        return {
            "available": False,
            "error": f"未找到 {path.name}（可能未跑 8:00 体检）",
            "path": str(path),
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        return {"available": False, "error": f"读取失败: {e}", "path": str(path)}
    analysis = data.get("analysis") if isinstance(data.get("analysis"), dict) else {}
    rules = data.get("rules") if isinstance(data.get("rules"), dict) else {}
    return {
        "available": True,
        "path": str(path),
        "generated_at": data.get("generated_at"),
        "risk_level": str(analysis.get("risk_level") or "none").lower(),
        "summary": analysis.get("summary") or "",
        "llm_skipped": bool(data.get("llm_skipped")),
        "llm_skip_reason": data.get("llm_skip_reason"),
        "pass_count": int(rules.get("pass_count") or 0),
        "warn_count": int(rules.get("warn_count") or 0),
        "fail_count": int(rules.get("fail_count") or 0),
        "risk_floor": str(rules.get("risk_floor") or "").lower() or None,
        "pushed": data.get("pushed"),
    }


def _premarket_section(brief: Dict[str, Any]) -> List[str]:
    lines = ["**8:00 盘前参考（未阻断下单）**"]
    if not brief.get("available"):
        lines.append(f"- {brief.get('error') or '无盘前报告'}")
        return lines
    level = str(brief.get("risk_level") or "none")
    label = _RISK_LABEL.get(level, level)
    lines.append(f"- 风险等级：**{label}**（`{level}`）")
    if brief.get("risk_floor"):
        lines.append(f"- 规则 risk_floor：**{brief['risk_floor']}**")
    lines.append(
        f"- 规则引擎：通过 {brief.get('pass_count', 0)} / 警告 {brief.get('warn_count', 0)} / "
        f"失败 {brief.get('fail_count', 0)}"
    )
    if brief.get("summary"):
        lines.append(f"- 摘要：{brief['summary']}")
    if brief.get("llm_skipped"):
        lines.append(f"- AI 未出结论：{brief.get('llm_skip_reason') or '已降级'}")
    need_attention = level == "high" or int(brief.get("fail_count") or 0) > 0
    if need_attention:
        lines.append(
            "> ⚠️ 盘前风险偏高或规则有 **fail**：以下早盘仍按流程执行，请人工知悉。"
        )
    elif int(brief.get("warn_count") or 0) > 0:
        lines.append("> 盘前存在 **warn** 项：以下早盘仍按流程执行，请结合摘要人工确认。")
    return lines


def format_morning_wecom_message(
    result: Dict[str, Any],
    snapshot: Dict[str, Any],
    by_code: Dict[str, str],
    market_day: str,
    premarket: Dict[str, Any],
) -> str:
    status = str(result.get("status") or "error")
    head = _STATUS_HEAD.get(status, status)
    day = result.get("trade_date") or "-"
    lines = [f"### 9:15 早盘任务 · {head}", f"**交易日** {day}", ""]
    lines.extend(_premarket_section(premarket))
    lines.append("")
    lines.append("**执行收口**")
    lines.append(
        f"- 目标 {int(result.get('target_count') or 0)} 只 · "
        f"新提交 {int(result.get('orders_submitted') or 0)} · "
        f"复用 {int(result.get('orders_reused') or 0)}"
    )
    if result.get("execution_status"):
        lines.append(f"- 管道状态：`{result.get('execution_status')}`")
    signal_day = str((snapshot or {}).get("signal_trade_date") or "")
    if signal_day:
        lines.append(f"- signal_trade_date：`{signal_day}`")
    if market_day:
        lines.append(f"- 全市场最新行情日：`{market_day}`")
    mg = (snapshot or {}).get("market_grade")
    if mg:
        lines.append(
            f"- 影子灯色：`{mg}` / `{snapshot.get('book_state')}`"
        )
    from zstock.common.config.strategy_config import load_strategy_params
    from zstock.strategy_management.market_book import (
        VOLATILITY_REGIME_LABELS,
        normalize_volatility_regime,
    )

    brake = (load_strategy_params().get("book_regime") or {}).get("volatility_brake") or {}
    vol_regime = normalize_volatility_regime(dict(snapshot or {}), brake)
    lines.append(
        f"- 市场波动：{VOLATILITY_REGIME_LABELS.get(vol_regime, vol_regime)}"
    )
    if result.get("rebalance_receipt"):
        lines.append(f"- 调仓回执：`{Path(str(result['rebalance_receipt'])).name}`")
    deferred_n = int(result.get("orders_deferred") or 0)
    defer_note = result.get("defer_note") or result.get("error")
    if defer_note and deferred_n > 0 and not result.get("error"):
        lines.append(f"- **推迟说明**：{str(defer_note).strip()}")
    elif result.get("error"):
        err_text = str(result["error"]).strip()
        title = "**失败说明**" if str(result.get("execution_status") or "") == "failed" else "**说明**"
        if "\n" in err_text:
            lines.append(f"- {title}")
            for ln in err_text.splitlines():
                ln = ln.strip()
                if ln:
                    lines.append(f"  {ln}")
        else:
            lines.append(f"- {title}：{err_text}")
    if by_code:
        lines.append("")
        lines.append("**各标的调仓**")
        for code, state in by_code.items():
            label = _BY_CODE_LABEL.get(str(state), state)
            lines.append(f"- `{code}`: {label}")
    lines.append("")
    lines.append(
        "说明：成交对账在收盘后；9:30 盘中首拍会核对委托是否进柜台（缺口另发告警）。"
    )
    return "\n".join(lines)


def push_morning_wecom(
    result: Dict[str, Any],
    snapshot: Dict[str, Any],
    by_code: Dict[str, str],
    market_day: str,
    *,
    trade_date: str,
) -> Tuple[bool, Optional[str]]:
    """发送企微并记 monitor 事件；失败不抛异常。"""
    from zstock.monitor_management.event_log import record_event
    from zstock.monitor_management.wecom_sender import WeComUnavailable, send_markdown

    premarket = load_premarket_brief(trade_date)
    message = format_morning_wecom_message(
        result, snapshot, by_code, market_day, premarket
    )
    log_payload("早盘企微推送 message", message)
    try:
        send_markdown(message)
        record_event(
            "wecom",
            "ok",
            f"9:15早盘 {result.get('status')} risk_ref={premarket.get('risk_level')}",
            detail={"content": message[:2000]},
        )
        logger.info(
            "早盘企微已推送 status=%s premarket_risk=%s",
            result.get("status"),
            premarket.get("risk_level"),
        )
        return True, None
    except WeComUnavailable as e:
        reason = str(e)
        record_event("wecom", "skipped", reason, detail={"content": message[:500]})
        logger.warning("早盘企微未推送: %s", reason)
        return False, reason
    except Exception as e:
        reason = str(e)[:300]
        record_event("wecom", "error", reason, detail={"content": message[:500]})
        logger.exception("早盘企微推送失败")
        return False, reason

