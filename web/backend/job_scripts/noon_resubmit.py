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
    _now,
    _rows_from_docs,
    classify_submit,
    confirm_order_cancels,
    log_payload,
    write_task_report,
)

logger = logging.getLogger(__name__)

_NOON_PRICE_OFFSET = 0.002

_NOON_DETAIL_LABELS = {
    "cancel_flow_skipped": "撤单在途跳过",
    "cancel_requested": "撤单请求",
    "cancel_failed": "撤单失败",
    "cancel_unconfirmed": "撤单未确认",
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
    "cancel_unconfirmed": "撤单未确认",
    "resubmit_pending": "待重挂",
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


def _pending_state_path(day: str):
    from ._base import OUTPUT_ROOT

    return OUTPUT_ROOT / "noon" / f"resubmit_pending_{day}.json"


def _load_pending_state(day: str) -> List[Dict[str, Any]]:
    """读取当天上一拍遗留的「待撤单确认/待重挂」清单；损坏/不存在返回空。"""
    try:
        data = json.loads(_pending_state_path(day).read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug("读取待重挂清单失败，按空清单继续: %s", e)
        return []
    if not isinstance(data, list):
        return []
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        oid = str(item.get("order_id") or "").strip()
        if not oid or oid in seen:
            continue
        seen.add(oid)
        try:
            vol = int(item.get("volume") or 0)
        except (TypeError, ValueError):
            vol = 0
        out.append({
            "order_id": oid,
            "code": str(item.get("code") or ""),
            "side": str(item.get("side") or "buy"),
            "volume": vol,
        })
    return out


def _save_pending_state(day: str, items: List[Dict[str, Any]]) -> None:
    """持久化待重挂清单（下一拍继续确认/重挂用）；失败只告警不影响主流程。"""
    try:
        path = _pending_state_path(day)
        if not items:
            try:
                path.unlink()
            except OSError as e:
                logger.debug("待重挂清单文件不存在，无需删除: %s", e)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        logger.error("午盘撤挂待重挂状态保存失败（不影响本轮执行）", exc_info=True)


async def run_noon_resubmit_async(
    executor,
    *,
    now: Optional[datetime] = None,
    write_report: bool = True,
    poll_reports: bool = True,
) -> Dict[str, Any]:
    from zstock.common.entity.order_entity import Order
    from zstock.common.utils.common_utils import normalize_code

    now = now or _now()
    day = now.strftime("%Y-%m-%d")
    result: Dict[str, Any] = {
        "task": "noon", "trade_date": day, "status": "error",
        "cancelled": 0, "resubmitted": 0, "resubmitted_reused": 0,
        "resubmit_failed": 0, "resubmit_skipped": 0,
        "cancel_flow_skipped": 0, "cancel_failed": 0,
        "cancel_unconfirmed": 0, "resubmit_pending": 0, "error": None,
    }
    details: List[Dict[str, Any]] = []
    flow_stats: Dict[str, int] = {}
    skipped_rows: List[Dict[str, Any]] = []
    seq_start = 1
    pending_state = _load_pending_state(day)
    # 下一拍仍需处理（撤单未确认 / 确认后未挂出 / 缺现价）的清单；默认沿用上一拍。
    next_state: List[Dict[str, Any]] = [dict(x) for x in pending_state]

    def _set_pending(entry: Dict[str, Any]) -> None:
        oid = str(entry.get("order_id") or "")
        if not oid:
            return
        next_state[:] = [x for x in next_state if x.get("order_id") != oid]
        next_state.append(entry)

    def _drop_pending(oid: str) -> None:
        next_state[:] = [x for x in next_state if x.get("order_id") != oid]

    try:
        if poll_reports:
            try:
                await executor.poll_broker_reports()
            except Exception:
                logger.exception("午盘撤挂轮询券商回报失败，按旧状态继续")

        docs = await executor.query_all_orders()
        docs_by_id = {
            str(d.get("order_id") or ""): d
            for d in (docs or []) if isinstance(d, dict)
        }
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
        logger.info("14:00 午盘撤挂 — %d 笔未成交委托待撤挂", len(rows))
        seq_start = _next_noon_seq(docs, day)
        if seq_start > 1:
            logger.info("午盘重挂单号从 %04d 起续号（当天最大序号 %04d）", seq_start, seq_start - 1)

        # ---- 1) 先评估上一拍遗留的待确认/待重挂单（之前已发过撤单请求）----
        carry_ready: List[Dict[str, Any]] = []
        for item in list(next_state):
            oid = item["order_id"]
            doc = docs_by_id.get(oid)
            if doc is None:
                logger.error("午盘撤挂：待确认订单 %s 已不在订单表，放弃重挂", oid)
                _drop_pending(oid)
                continue
            st = str(doc.get("status") or "").strip().lower()
            if st == "cancelled":
                volume = int(doc.get("volume") or item.get("volume") or 0) - int(
                    doc.get("filled_volume") or 0
                )
                if volume <= 0:
                    _drop_pending(oid)
                    continue
                carry_ready.append({
                    "order_id": oid,
                    "code": normalize_code(str(
                        doc.get("stock_code") or doc.get("code") or item.get("code") or ""
                    )),
                    "side": str(
                        doc.get("direction") or doc.get("side") or item.get("side") or "buy"
                    ),
                    "volume": volume,
                })
            elif st in ("filled", "rejected"):
                _drop_pending(oid)
            elif st == "cancel_failed":
                result["cancel_failed"] += 1
                details.append({
                    "action": "cancel_failed", "order_id": oid,
                    "code": item.get("code"), "side": item.get("side"),
                    "volume": item.get("volume"), "status": st,
                    "reason": "券商侧撤单失败，旧委托仍可能有效，不再自动重挂",
                })
                _drop_pending(oid)
            # else: pending_cancel / 其他活跃状态，仍在等券商回执，原样保留到下一拍

        # ---- 2) 本拍新到的未成交委托：先算价，再发撤单 ----
        # 2026-12-21 修复（1）：行情/限价必须整批在撤单之前取到；旧逻辑先撤单再取
        # 行情，取行情抛异常时旧单已被撤却没有重挂，仓位直接丢失。
        row_tasks: List[Dict[str, Any]] = []
        for row in rows:
            volume = int(row.get("volume") or 0) - int(row.get("filled_volume") or 0)
            code = normalize_code(str(row.get("code") or ""))
            side = str(row.get("side") or "buy")
            if volume <= 0 or not code:
                continue
            row_tasks.append({
                "order_id": str(row.get("order_id") or ""),
                "code": code, "side": side, "volume": volume,
                "xt_order_id": row.get("xt_order_id"),
                "status": row.get("status"),
            })

        quote_codes = sorted(
            {t["code"] for t in row_tasks if t.get("code")}
            | {t["code"] for t in carry_ready if t.get("code")}
        )
        quote_map: Dict[str, Dict[str, Any]] = {}
        if quote_codes:
            get_quotes = getattr(executor, "get_quote_map", None)
            if callable(get_quotes):
                quote_map = get_quotes(quote_codes) or {}
            else:
                quote_map = {}
                for c, px in (executor.get_price_map(quote_codes) or {}).items():
                    quote_map[c] = {"lastPrice": px, "highLimit": 0.0, "lowLimit": 0.0}

        def _plan_price(task: Dict[str, Any]):
            q = quote_map.get(task["code"]) or {}
            try:
                last_px = float(q.get("lastPrice") or 0.0)
            except (TypeError, ValueError):
                last_px = 0.0
            if last_px <= 0:
                return None, 0.0
            try:
                high_lim = float(q.get("highLimit") or 0.0)
                low_lim = float(q.get("lowLimit") or 0.0)
            except (TypeError, ValueError):
                high_lim, low_lim = 0.0, 0.0
            px = _noon_limit_price(task["side"], last_px, high_limit=high_lim, low_limit=low_lim)
            return px, last_px

        just_cancelled: List[Dict[str, Any]] = []
        direct_tasks: List[Dict[str, Any]] = []  # 无 order_id 的旧行为兼容：无撤单直接重挂
        for task in row_tasks:
            oid = task["order_id"]
            px, last_px = _plan_price(task)
            if not px or px <= 0:
                result["resubmit_skipped"] += 1
                details.append({
                    "action": "no_quote", "order_id": oid or None, "code": task["code"],
                    "side": task["side"], "volume": task["volume"],
                    "reason": "无有效现价，本轮不撤单也不重挂（避免撤单后无法重挂）",
                })
                logger.error("午盘撤挂缺现价，本轮不撤不挂 %s", task["code"])
                continue
            task = {**task, "price": px, "last_px": last_px}
            if not oid:
                direct_tasks.append(task)
                continue
            ok = await executor.cancel_order(oid)
            details.append({
                "action": "cancel_requested" if ok else "cancel_failed",
                "order_id": oid, "code": task["code"], "side": task["side"],
                "volume": task["volume"], "xt_order_id": task.get("xt_order_id"),
                "status": task.get("status"),
                "reason": None if ok else "撤单请求失败，跳过其重挂避免新旧并存",
            })
            if ok:
                result["cancelled"] += 1
                # 先登记待确认：万一本轮确认/重挂中途异常，下一拍仍能按状态收口。
                _set_pending({
                    "order_id": oid, "code": task["code"],
                    "side": task["side"], "volume": task["volume"],
                })
                just_cancelled.append(task)
            else:
                result["cancel_failed"] += 1
                logger.error("午盘撤单失败 %s，跳过其重挂避免新旧并存", oid)
                # 不加入待重挂：撤单请求本身失败，旧单仍有效

        # ---- 3) 确认撤单已落地：只有 cancelled 才重挂，仍在途/失败禁止重挂 ----
        ready: List[Dict[str, Any]] = list(direct_tasks)
        if just_cancelled:
            statuses = await confirm_order_cancels(
                executor, [t["order_id"] for t in just_cancelled]
            )
            latest_docs = await executor.query_all_orders() or []
            latest_by_id = {
                str(d.get("order_id") or ""): d
                for d in latest_docs if isinstance(d, dict)
            }
            for task in just_cancelled:
                oid = task["order_id"]
                st = statuses.get(oid)
                if st == "cancelled":
                    doc = latest_by_id.get(oid) or {}
                    volume = int(doc.get("volume") or task["volume"] or 0) - int(
                        doc.get("filled_volume") or 0
                    )
                    if volume <= 0:
                        _drop_pending(oid)
                        continue
                    ready.append({**task, "volume": volume})
                elif st in ("filled", "rejected"):
                    _drop_pending(oid)
                else:
                    result["cancel_unconfirmed"] += 1
                    details.append({
                        "action": "cancel_unconfirmed", "order_id": oid,
                        "code": task["code"], "side": task["side"],
                        "volume": task["volume"], "status": st or "unknown",
                        "reason": "撤单回执未确认落地，保留待下一拍确认后再重挂",
                    })
                    logger.error(
                        "午盘撤单未确认 %s（status=%s），本拍不重挂，下一拍继续确认",
                        oid, st or "unknown",
                    )

        for task in carry_ready:
            oid = task["order_id"]
            px, last_px = _plan_price(task)
            if not px or px <= 0:
                result["resubmit_skipped"] += 1
                details.append({
                    "action": "no_quote", "order_id": oid, "code": task["code"],
                    "side": task["side"], "volume": task["volume"],
                    "reason": "已撤单但无有效现价，保留待下一拍继续重挂",
                })
                logger.error("午盘重挂缺现价，下一拍再试 %s", task["code"])
                continue
            ready.append({**task, "price": px, "last_px": last_px})

        # ---- 4) 重挂（仅对已确认撤掉/无需撤单的剩余量）----
        for i, task in enumerate(ready, 1):
            seq = seq_start + i - 1
            order = Order(
                order_id=f"NOON-{day}-{seq:04d}-{task['code']}",
                stock_code=task["code"],
                direction=task["side"],
                volume=task["volume"],
                price_type="limit",
                price=task["price"],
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
                "source_order_id": task.get("order_id"),
                "code": task["code"], "side": task["side"],
                "volume": task["volume"], "price": task["price"],
                "last_price": task["last_px"], "xt_order_id": xt_id,
                "reason": {
                    "submitted": None,
                    "reused": "同 order_id 已有桥序号，跳过重发",
                    "failed": "submit_order 返回空/异常",
                }[kind],
            })
            if kind == "submitted":
                result["resubmitted"] += 1
                _drop_pending(str(task.get("order_id") or ""))
                logger.info(
                    "午盘重挂 %s %s %s x%d @ %.3f（现价 %.3f，%s偏 %.2f%%）",
                    order.order_id, task["code"], task["side"], task["volume"],
                    task["price"], task["last_px"],
                    "低" if str(task["side"]).lower() == "buy" else "高",
                    _NOON_PRICE_OFFSET * 100,
                )
            elif kind == "reused":
                result["resubmitted_reused"] += 1
                _drop_pending(str(task.get("order_id") or ""))
                logger.info("午盘重挂 %s 复用已有委托，跳过重发", order.order_id)
            else:
                result["resubmit_failed"] += 1
                if task.get("order_id"):
                    _set_pending({
                        "order_id": str(task["order_id"]), "code": task["code"],
                        "side": task["side"], "volume": task["volume"],
                    })
                logger.error("午盘重挂提交失败 %s %s x%d", order.order_id, task["code"], task["volume"])

        result["resubmit_pending"] = len(next_state)
        _log_noon_details(details)
        log_payload("午盘撤挂收口汇总", {
            "trade_date": day,
            "seq_start": seq_start,
            "cancel_flow_stats": flow_stats,
            "counts": {k: result[k] for k in (
                "cancelled", "cancel_failed", "cancel_unconfirmed",
                "resubmitted", "resubmitted_reused", "resubmit_failed",
                "resubmit_skipped", "cancel_flow_skipped", "resubmit_pending",
            )},
            "detail_count": len(details),
        })
        logger.info(
            "午盘撤挂收口：撤单请求 %d / 撤单失败 %d / 撤单未确认 %d / 新挂 %d / 复用 %d / "
            "挂单失败 %d / 缺现价跳过 %d / 撤单在途跳过 %d / 待重挂 %d（明细 %d 笔）",
            result["cancelled"], result["cancel_failed"], result["cancel_unconfirmed"],
            result["resubmitted"], result["resubmitted_reused"], result["resubmit_failed"],
            result["resubmit_skipped"], result["cancel_flow_skipped"],
            result["resubmit_pending"], len(details),
        )
        if result["cancel_failed"] > 0:
            result["status"] = "error"
            result["error"] = (
                f"撤单失败 {result['cancel_failed']} 笔，旧委托仍可能有效，对应委托未重挂"
            )
        elif next_state:
            result["status"] = "partial"
            result["error"] = (
                f"仍有 {len(next_state)} 笔结果未最终落地（撤单未确认/待重挂），下一拍继续"
            )
        else:
            result["status"] = "ok"
            result["error"] = None
    except Exception as e:
        result["status"] = "error"
        result["error"] = str(e)[:400]
        logger.exception("午盘撤挂执行失败")
    finally:
        _save_pending_state(day, next_state)
        if write_report:
            _write_noon_report(now, result, details, flow_stats, seq_start)
    return result
