"""14:00 午盘撤挂内核：撤今日未成交单 → 限价重挂（±0.2%）。

由 intraday_0930 在 14:00~14:55 首拍触发（每天一次）；也可经 noon_1400 CLI 单独调试。
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, time as time_obj
from typing import Any, Dict, List, Optional

from ._base import (
    _rows_from_docs,
    classify_submit,
    log_payload,
    write_task_report,
)

logger = logging.getLogger(__name__)

_NOON_PRICE_OFFSET = 0.002

_NOON_DETAIL_LABELS = {
    "cancel_flow_skipped": "撤单在途跳过",
    "cancel_requested": "撤单请求",
    "cancel_failed": "撤单失败",
    "resubmitted": "新挂",
    "reused": "复用已有委托",
    "submit_failed": "挂单失败",
    "no_quote": "缺现价跳过",
}

_NOON_COUNT_LABELS = {
    "cancelled": "撤单请求",
    "cancel_failed": "撤单失败",
    "resubmitted": "新挂",
    "resubmitted_reused": "复用",
    "resubmit_failed": "挂单失败",
    "resubmit_skipped": "缺现价跳过",
    "cancel_flow_skipped": "撤单在途跳过",
}


def should_run_noon_resubmit(now: datetime, *, done_day: str) -> bool:
    """当天 14:00~14:55 且尚未成功跑过午盘撤挂。"""
    day = now.strftime("%Y-%m-%d")
    if done_day == day:
        return False
    t = now.time()
    return time_obj(14, 0) <= t < time_obj(14, 56)


def _format_noon_detail(i: int, d: Dict[str, Any]) -> str:
    def _v(key: str):
        val = d.get(key)
        return "-" if val is None or val == "" else val

    return (
        f"  #{i:02d} order_id={_v('order_id')} code={_v('code')} "
        f"side={_v('side')} vol={_v('volume')} filled={_v('filled_volume')} "
        f"price={_v('price')} last={_v('last_price')} xt={_v('xt_order_id')} "
        f"status={_v('status')} reason={_v('reason')}"
    )


def _log_noon_details(details: List[Dict[str, Any]]) -> None:
    for action, label in _NOON_DETAIL_LABELS.items():
        group = [d for d in details if d.get("action") == action]
        if not group:
            continue
        logger.info("午盘收口明细[%s] %d 笔：", label, len(group))
        for i, d in enumerate(group, 1):
            logger.info("%s", _format_noon_detail(i, d))
    try:
        body = json.dumps(details, ensure_ascii=False, default=str)
    except Exception:
        body = repr(details)
    logger.info("午盘收口明细JSON: %s", body)


def _noon_report_text(
    now: datetime,
    result: Dict[str, Any],
    details: List[Dict[str, Any]],
    flow_stats: Dict[str, int],
    seq_start: int,
) -> str:
    lines = [
        f"# 14:00 午盘撤挂报告 · {now.strftime('%Y-%m-%d')}",
        "",
        f"生成时间：{now.strftime('%Y-%m-%d %H:%M:%S')}",
        f"执行状态：{result.get('status')}",
        "说明：午盘逻辑已并入 9:30~14:55 盘中任务，本报告由盘中 14:00 一拍或 CLI 触发。",
    ]
    if result.get("error"):
        lines.append(f"错误：{result['error']}")
    lines += ["", "## 收口汇总"]
    lines.append(
        " / ".join(
            f"{label} {int(result.get(k) or 0)}" for k, label in _NOON_COUNT_LABELS.items()
        )
    )
    lines.append(f"重挂单号起始：{seq_start:04d}")
    if flow_stats:
        lines.append(
            "撤单在途状态统计：" + json.dumps(flow_stats, ensure_ascii=False, sort_keys=True)
        )
    lines += ["", f"## 逐笔明细（共 {len(details)} 笔）"]
    for action, label in _NOON_DETAIL_LABELS.items():
        group = [d for d in details if d.get("action") == action]
        if not group:
            continue
        lines += ["", f"### {label}（{len(group)} 笔）"]
        lines += [_format_noon_detail(i, d) for i, d in enumerate(group, 1)]
    if not details:
        lines.append("（本轮无明细）")
    return "\n".join(lines) + "\n"


def _write_noon_report(
    now: datetime,
    result: Dict[str, Any],
    details: List[Dict[str, Any]],
    flow_stats: Dict[str, int],
    seq_start: int,
) -> None:
    try:
        path = write_task_report(
            "noon", now.strftime("%Y-%m-%d"),
            _noon_report_text(now, result, details, flow_stats, seq_start),
        )
        if path:
            logger.info("午盘撤挂报告已写入 %s", path)
    except Exception:
        logger.exception("午盘报告生成失败（不影响任务结果）")


def _noon_limit_price(
    side: str,
    last_px: float,
    *,
    high_limit: float = 0.0,
    low_limit: float = 0.0,
) -> float:
    from zstock.common.utils.common_utils import clamp_price_to_limits

    side = str(side or "buy").lower()
    if side == "buy":
        px = last_px * (1.0 - _NOON_PRICE_OFFSET)
    else:
        px = last_px * (1.0 + _NOON_PRICE_OFFSET)
    px = round(px, 3)
    clamped = clamp_price_to_limits(px, high_limit=high_limit, low_limit=low_limit)
    return round(clamped, 3) if clamped == clamped else px


def _next_noon_seq(docs: Optional[List[Dict[str, Any]]], day: str) -> int:
    prefix = f"NOON-{day}-"
    pattern = re.compile(r"^NOON-\d{4}-\d{2}-\d{2}-(\d{4})-")
    mx = 0
    for doc in docs or []:
        oid = str(doc.get("order_id") or "")
        if not oid.startswith(prefix):
            continue
        m = pattern.match(oid)
        if m:
            mx = max(mx, int(m.group(1)))
    return mx + 1


async def run_noon_resubmit_async(
    executor,
    *,
    now: Optional[datetime] = None,
    write_report: bool = True,
    poll_reports: bool = True,
) -> Dict[str, Any]:
    from zstock.common.entity.order_entity import Order
    from zstock.common.utils.common_utils import normalize_code

    now = now or datetime.now()
    day = now.strftime("%Y-%m-%d")
    result: Dict[str, Any] = {
        "task": "noon", "trade_date": day, "status": "error",
        "cancelled": 0, "resubmitted": 0, "resubmitted_reused": 0,
        "resubmit_failed": 0, "resubmit_skipped": 0,
        "cancel_flow_skipped": 0, "cancel_failed": 0, "error": None,
    }
    details: List[Dict[str, Any]] = []
    flow_stats: Dict[str, int] = {}
    skipped_rows: List[Dict[str, Any]] = []
    seq_start = 1
    try:
        if poll_reports:
            try:
                await executor.poll_broker_reports()
            except Exception:
                logger.exception("午盘撤挂轮询券商回报失败，按旧状态继续")

        docs = await executor.query_all_orders()
        rows = _rows_from_docs(docs, today_only=True, stats=flow_stats, skipped_rows=skipped_rows)
        result["cancel_flow_skipped"] = len(skipped_rows)
        details = [
            {
                "action": "cancel_flow_skipped",
                **r,
                "reason": f"{r.get('status')}，撤单回执未到，本轮不重复撤挂",
            }
            for r in skipped_rows
        ]
        if result["cancel_flow_skipped"]:
            logger.info(
                "午盘撤挂：另有 %d 笔撤单在途/失败待回执，本轮不重复撤挂 %s",
                result["cancel_flow_skipped"], flow_stats,
            )
        logger.info("步骤：14:00 午盘撤挂 — %d 笔未成交委托待撤挂", len(rows))
        seq_start = _next_noon_seq(docs, day)
        if seq_start > 1:
            logger.info("午盘重挂单号从 %04d 起续号（当天最大序号 %04d）", seq_start, seq_start - 1)

        resubmit_tasks: List[Dict[str, Any]] = []
        for row in rows:
            order_id = str(row.get("order_id") or "")
            if order_id:
                ok = await executor.cancel_order(order_id)
                details.append({
                    "action": "cancel_requested" if ok else "cancel_failed",
                    "order_id": order_id,
                    "code": row.get("code"), "side": row.get("side"),
                    "volume": row.get("volume"),
                    "filled_volume": row.get("filled_volume"),
                    "price": row.get("price"),
                    "xt_order_id": row.get("xt_order_id"),
                    "status": row.get("status"),
                    "reason": None if ok else "撤单请求失败，跳过其重挂避免新旧并存",
                })
                if ok:
                    result["cancelled"] += 1
                else:
                    result["cancel_failed"] += 1
                    logger.error("午盘撤单失败 %s，跳过其重挂避免新旧并存", order_id)
                    continue
            volume = int(row.get("volume") or 0) - int(row.get("filled_volume") or 0)
            code = normalize_code(str(row.get("code") or ""))
            side = str(row.get("side") or "buy")
            if volume <= 0 or not code:
                continue
            resubmit_tasks.append({"code": code, "volume": volume, "side": side})

        get_quotes = getattr(executor, "get_quote_map", None)
        if callable(get_quotes):
            quote_map = get_quotes([t["code"] for t in resubmit_tasks])
        else:
            quote_map = {}
            for c, px in (executor.get_price_map([t["code"] for t in resubmit_tasks]) or {}).items():
                quote_map[c] = {"lastPrice": px, "highLimit": 0.0, "lowLimit": 0.0}
        for i, task in enumerate(resubmit_tasks, 1):
            q = quote_map.get(task["code"]) or {}
            last_px = float(q.get("lastPrice") or 0.0)
            if last_px <= 0:
                result["resubmit_skipped"] += 1
                details.append({
                    "action": "no_quote", "code": task["code"],
                    "side": task["side"], "volume": task["volume"],
                    "reason": "无有效现价，无法计算限价",
                })
                logger.error("午盘重挂缺现价，跳过 %s", task["code"])
                continue
            high_lim = float(q.get("highLimit") or 0.0)
            low_lim = float(q.get("lowLimit") or 0.0)
            px = _noon_limit_price(
                task["side"], last_px, high_limit=high_lim, low_limit=low_lim
            )
            seq = seq_start + i - 1
            order = Order(
                order_id=f"NOON-{day}-{seq:04d}-{task['code']}",
                stock_code=task["code"],
                direction=task["side"],
                volume=task["volume"],
                price_type="limit",
                price=px,
            )
            xt_id = await executor.submit_order(order)
            kind = classify_submit(xt_id)
            details.append({
                "action": {
                    "submitted": "resubmitted",
                    "reused": "reused",
                    "failed": "submit_failed",
                }[kind],
                "order_id": order.order_id,
                "code": task["code"], "side": task["side"],
                "volume": task["volume"], "price": px,
                "last_price": last_px, "xt_order_id": xt_id,
                "reason": {
                    "submitted": None,
                    "reused": "同 order_id 已有桥序号，跳过重发",
                    "failed": "submit_order 返回空/异常",
                }[kind],
            })
            if kind == "submitted":
                result["resubmitted"] += 1
                logger.info(
                    "午盘重挂 %s %s %s x%d @ %.3f（现价 %.3f，%s偏 %.2f%%）",
                    order.order_id, task["code"], task["side"], task["volume"], px,
                    last_px,
                    "低" if str(task["side"]).lower() == "buy" else "高",
                    _NOON_PRICE_OFFSET * 100,
                )
            elif kind == "reused":
                result["resubmitted_reused"] += 1
                logger.info("午盘重挂 %s 复用已有委托，跳过重发", order.order_id)
            else:
                result["resubmit_failed"] += 1
                logger.error("午盘重挂提交失败 %s %s x%d", order.order_id, task["code"], task["volume"])
        _log_noon_details(details)
        log_payload("午盘撤挂收口汇总", {
            "trade_date": day,
            "seq_start": seq_start,
            "cancel_flow_stats": flow_stats,
            "counts": {k: result[k] for k in (
                "cancelled", "cancel_failed", "resubmitted",
                "resubmitted_reused", "resubmit_failed", "resubmit_skipped",
                "cancel_flow_skipped",
            )},
            "detail_count": len(details),
        })
        logger.info(
            "午盘撤挂收口：撤单请求 %d / 撤单失败 %d / 新挂 %d / 复用 %d / 挂单失败 %d / "
            "缺现价跳过 %d / 撤单在途跳过 %d（明细 %d 笔）",
            result["cancelled"], result["cancel_failed"], result["resubmitted"],
            result["resubmitted_reused"], result["resubmit_failed"],
            result["resubmit_skipped"], result["cancel_flow_skipped"], len(details),
        )
        result["status"] = "ok"
    except Exception as e:
        result["status"] = "error"
        result["error"] = str(e)[:400]
        logger.exception("午盘撤挂执行失败")
    finally:
        if write_report:
            _write_noon_report(now, result, details, flow_stats, seq_start)
    return result
