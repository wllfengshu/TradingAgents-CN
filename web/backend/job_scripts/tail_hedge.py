"""盘尾避险内核：撤销全部未成交委托，用全部可用现金现价买入 30 年国债 ETF（511090）。

买单同样走 submit_order，跌停不买由执行层统一拦截。

生产链路：已并入 ``intraday_0930`` 的 14:55~14:59 盘尾避险窗口拍（原 14:56 独立任务不再是
常驻调度），每天至多成功/正常跳过收口一次，见 ``should_run_tail_hedge`` 的
done_day 守卫；error 时窗口内下一分钟拍重试。本模块只提供纯 async 执行体，executor 由调用方传入——盘中任务
自己已经 poll 过券商回报并跑完当拍风控，这里不要再 poll、不要再开独立 DB 会话。
手工调试入口在 ``tail_1456.py``。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, time as time_obj
from typing import Any, Dict, List, Optional

from ._base import (
    _now,
    _rows_from_docs,
    classify_submit,
    gate_cancels_before_next_action,
    parse_available_cash,
    write_task_report,
)

logger = logging.getLogger(__name__)


def should_run_tail_hedge(now: datetime, *, done_day: str) -> bool:
    """当天盘尾避险窗口（14:55~15:00）内且尚未跑过盘尾避险。

    盘中任务在 14:55~14:59 每分钟有一拍（调度按分钟轮询），窗口留到 15:00 前
    是为了容忍调度延迟（poll_seconds）与手动「立即跑」，同时避免收盘后误触发
    真实下单。done_day 由调用方在成功 / no_orders 正常收口后写入；error 时不
    收口，窗口内 14:56~14:59 的下一拍继续重试（撤单/买国债都幂等）。
    """
    day = now.strftime("%Y-%m-%d")
    if done_day == day:
        return False
    t = now.time()
    return time_obj(14, 55) <= t < time_obj(15, 0)


def _format_tail_detail(i: int, d: Dict[str, Any]) -> str:
    """报告里的一行撤单明细（日志打印格式保持不变，便于对照）。"""
    def _v(key: str):
        val = d.get(key)
        return "-" if val is None or val == "" else val

    return (
        f"  #{i:02d} result={_v('result')} order_id={_v('order_id')} "
        f"code={_v('code')} side={_v('side')} vol={_v('volume')} "
        f"xt={_v('xt_order_id')} status={_v('status')} reason={_v('reason')}"
    )


def _tail_report_text(
    now: datetime,
    result: Dict[str, Any],
    cancel_details: List[Dict[str, Any]],
    flow_stats: Dict[str, int],
) -> str:
    """「最近一份盘尾报告」正文：撤单逐笔 + 现金/现价/国债买单判定。"""
    lines = [
        f"# 14:55 盘尾避险报告（已并入盘中任务） · {now.strftime('%Y-%m-%d')}",
        "",
        f"生成时间：{now.strftime('%Y-%m-%d %H:%M:%S')}",
        f"执行状态：{result.get('status')}",
        "",
        "## 撤单收口",
        f"撤单请求 {int(result.get('cancelled') or 0)} / "
        f"撤单失败 {int(result.get('cancel_failed') or 0)} / "
        f"撤单在途跳过 {int(result.get('cancel_flow_skipped') or 0)}",
    ]
    if flow_stats:
        lines.append(
            "撤单在途状态统计："
            + json.dumps(flow_stats, ensure_ascii=False, sort_keys=True)
        )
    lines += ["", f"## 撤单明细（共 {len(cancel_details)} 笔）"]
    if cancel_details:
        lines += [_format_tail_detail(i, d) for i, d in enumerate(cancel_details, 1)]
    else:
        lines.append("（本轮无撤单）")
    lines += [
        "",
        "## 资金与国债买单",
        f"避险标的：{result.get('bond_code')}",
        f"可用现金：{float(result.get('cash') or 0.0):.2f} 元",
        f"国债现价：{float(result.get('bond_price') or 0.0):.3f} 元/份",
        f"委托数量：{int(result.get('bond_volume') or 0)} 份",
    ]
    if result.get("message"):
        lines.append(f"说明：{result['message']}")
    if result.get("error"):
        lines.append(f"错误：{result['error']}")
    return "\n".join(lines) + "\n"


def _write_tail_report(
    now: datetime,
    result: Dict[str, Any],
    cancel_details: List[Dict[str, Any]],
    flow_stats: Dict[str, int],
) -> None:
    """no_cash / no_price / 成功 / 异常各分支都要有报告，统一放在 finally。"""
    try:
        path = write_task_report(
            "tail", now.strftime("%Y-%m-%d"),
            _tail_report_text(now, result, cancel_details, flow_stats),
        )
        if path:
            logger.info("盘尾避险报告已写入 %s", path)
    except Exception:
        logger.exception("盘尾避险报告生成失败（不影响任务结果）")


async def run_tail_hedge_async(
    executor,
    *,
    now: Optional[datetime] = None,
    write_report: bool = True,
    poll_reports: bool = False,
) -> Dict[str, Any]:
    """执行盘尾避险；executor 由调用方（盘中任务或调试 CLI）传入。

    poll_reports 默认 False：盘中任务在当拍开头已经轮询过券商回报。调试 CLI
    单独跑时传 True，保持与原独立任务一致。
    """
    from zstock.common.book_codes import BOND30
    from zstock.common.entity.order_entity import Order
    from zstock.common.utils.common_utils import buy_shares, normalize_code

    now = now or _now()
    day = now.strftime("%Y-%m-%d")
    result: Dict[str, Any] = {
        "task": "tail", "trade_date": day, "status": "error",
        # cancelled 记的是"撤单请求已发送"，最终是否撤掉由 confirm_order_cancels 确认。
        "cancelled": 0, "cancel_failed": 0, "cancel_unconfirmed": 0,
        "cancel_flow_skipped": 0,
        "bond_code": normalize_code(BOND30), "bond_volume": 0, "bond_price": 0.0,
        "cash": 0.0, "error": None, "message": None,
    }
    # 报告素材在 try 外初始化：中途抛错、无现金、无现价等提前 return 的
    # 分支都会在 finally 里落同一份报告，页面不会出现「暂无报告」。
    cancel_details: List[Dict[str, Any]] = []
    flow_stats: Dict[str, int] = {}
    skipped_rows: List[Dict[str, Any]] = []
    try:
        if poll_reports:
            try:
                await executor.poll_broker_reports()
            except Exception:
                logger.exception("盘尾避险轮询券商回报失败，按旧状态继续")

        docs = await executor.query_all_orders()
        rows = _rows_from_docs(docs, today_only=True, stats=flow_stats,
                               skipped_rows=skipped_rows)
        result["cancel_flow_skipped"] = len(skipped_rows)
        cancel_details = [
            {"result": "skip", **r,
             "reason": f"{r.get('status')}，撤单回执未到，本轮不重复撤单"}
            for r in skipped_rows
        ]
        if result["cancel_flow_skipped"]:
            logger.info(
                "盘尾避险：另有 %d 笔撤单在途/失败待回执，本轮不重复撤单 %s",
                result["cancel_flow_skipped"], flow_stats,
            )
        logger.info("盘尾避险：%d 笔未成交委托待撤销", len(rows))
        cancel_sent_ids = []
        for row in rows:
            order_id = str(row.get("order_id") or "")
            if not order_id:
                continue
            ok = await executor.cancel_order(order_id)
            cancel_details.append({
                "result": "cancel_requested" if ok else "cancel_failed",
                "order_id": order_id, "code": row.get("code"),
                "side": row.get("side"), "volume": row.get("volume"),
                "xt_order_id": row.get("xt_order_id"),
                "status": row.get("status"),
                "reason": None if ok else "撤单请求失败",
            })
            if ok:
                result["cancelled"] += 1
                cancel_sent_ids.append(order_id)
            else:
                result["cancel_failed"] += 1
                logger.error("盘尾撤单失败 %s", order_id)
        if cancel_details:
            for i, d in enumerate(cancel_details, 1):
                logger.info(
                    "盘尾撤单明细 #%02d result=%s order_id=%s code=%s side=%s "
                    "vol=%s xt=%s status=%s reason=%s",
                    i, d["result"], d.get("order_id") or "-", d.get("code") or "-",
                    d.get("side") or "-", d.get("volume"),
                    d.get("xt_order_id") or "-", d.get("status") or "-",
                    d.get("reason") or "-",
                )

        # 2026-12-21 修复（1）：撤单是异步的，cancel_order 返回 True 只代表请求
        # 已发到桥。必须等回报确认旧委托已撤/成交/拒绝，才能用现金买国债；
        # 撤单失败或未确认时禁止继续下单并明确报 error（不能当"撤单成功"用）。
        gate_err, unconfirmed, statuses = await gate_cancels_before_next_action(
            executor,
            cancel_sent_ids=cancel_sent_ids,
            cancel_failed_count=result["cancel_failed"],
            blocked_action_label="国债买入",
        )
        result["cancel_unconfirmed"] = len(unconfirmed)
        if gate_err:
            if unconfirmed:
                for d in cancel_details:
                    if d.get("order_id") in unconfirmed:
                        d["result"] = "cancel_unconfirmed"
                        d["status"] = statuses.get(d.get("order_id")) or d.get("status")
                        d["reason"] = "撤单请求已发但未确认落地，暂停国债买入"
            result["status"] = "error"
            result["error"] = gate_err
            logger.error("盘尾避险：%s", result["error"])
            return result

        account = executor.get_account_info()
        cash, cash_err = parse_available_cash(account)
        if cash_err:
            result["status"] = "error"
            result["error"] = f"{cash_err}，未买入"
            logger.error("盘尾避险：%s", result["error"])
            return result
        result["cash"] = cash
        price_map = executor.get_price_map([normalize_code(BOND30)]) or {}
        px = float(price_map.get(normalize_code(BOND30), 0.0) or 0.0)
        result["bond_price"] = px
        # 盘尾是"把剩余现金扫成国债"的现金管理动作。没钱 / 钱不够一手
        # 都是账户的正常终态，不是任务故障；只有拿不到行情才算异常。
        # 逐条给出判定变量、实取值和所需条件，避免"或"式文案把有效现价
        # 也列成未买入的原因。
        bond = normalize_code(BOND30)
        if cash <= 0:
            result["status"] = "no_orders"
            result["message"] = (
                f"账户可用现金 {cash:.2f} 元（资金已全部在持仓/冻结中），"
                f"无需买入 {bond}，跳过"
            )
            logger.info("盘尾避险：%s", result["message"])
            return result
        if px <= 0:
            result["status"] = "error"
            result["error"] = (
                f"未取得国债现价（{bond} 实时报价 lastPrice={px:.3f}，"
                f"QMT get_realtime_quote 无有效 tick），可用现金 {cash:.2f} 元，"
                f"无法计算可买手数，未买入"
            )
            logger.error("盘尾避险：%s", result["error"])
            return result
        volume = buy_shares(bond, int(cash / px))
        if volume <= 0:
            need = px * 100  # ETF 一手 = 100 份
            result["status"] = "no_orders"
            result["message"] = (
                f"可用现金 {cash:.2f} 元，不足买入 1 手 {bond}"
                f"（现价 {px:.3f} 元/份 × 100 份 = {need:,.2f} 元），跳过买入"
            )
            logger.info("盘尾避险：%s", result["message"])
            return result
        order = Order(
            order_id=f"TAIL-{day}-{normalize_code(BOND30)}",
            stock_code=normalize_code(BOND30),
            direction="buy",
            volume=volume,
            price_type="limit",
            price=px,
        )
        kind = classify_submit(await executor.submit_order(order))
        result["status"] = "ok" if kind in ("submitted", "reused") else "error"
        result["error"] = None if result["status"] == "ok" else "国债买单提交失败"
        if kind == "submitted":
            result["bond_volume"] = volume
            detail = "新委托已提交"
        elif kind == "reused":
            # 同日 TAIL 单号固定，重跑命中幂等守卫：券商侧已有一笔同样的
            # 国债买单，不应再报一笔，也不该把"跳过重发"虚报成新买入。
            detail = "复用已有国债委托（跳过重发）"
        else:
            detail = "提交失败"
        logger.info("盘尾避险：全部现金 %.2f 买入 511090 x%d @ %.3f status=%s %s",
                    cash, volume, px, result["status"], detail)
    except Exception as e:
        result["status"] = "error"
        result["error"] = str(e)[:400]
        logger.exception("盘尾避险执行失败")
    finally:
        if write_report:
            _write_tail_report(now, result, cancel_details, flow_stats)
    return result
