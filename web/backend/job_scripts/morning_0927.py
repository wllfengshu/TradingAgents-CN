"""早盘集合竞价内核 + 调试 CLI（原独立 9:15 早盘任务，已并入盘中任务）。

生产链路：intraday_0930 在 9:15~9:25 首拍经 morning_auction.py 调用本模块的
_run_async；不再作为独立常驻调度注册（不在 TRADING_KEYS / ALL_SCHEDULERS）。
本文件保留 scheduler 对象仅供 --run-once 手工调试，Web 进程不会启动它。

09:15~09:25 开盘集合竞价：统一价撮合，报价只决定能否成交、不决定成交价。
用宽价报价（卖报跌停、买报涨停）保证以开盘价成交；9:20 前完成提交以保留撤单窗口。
影子账由前一自然日 20:00 夜跑写入 MongoDB（trade_date 为今天）。当天快照缺失则拒绝真实下单。
与「订单」页走同一 pipeline_for_shadow_live_submit：只生成订单并提交委托。
涨跌停硬风控在 XtQuantExecutor._ensure_limit_price 统一生效：跌停不买、涨停不卖。
每次收口推送企微摘要；引用当日 8:00 盘前 risk/规则（仅标注，不因 high 拒绝下单）。

集合竞价三分支：
  A 需要卖 → 报跌停价，9:25 按开盘价成交；
  B 需要买且自有现金按涨停价覆盖买盘 → 报涨停价，9:25 按开盘价成交；
  C 需要买但现金不足 → 只落库 created 不提交，9:25/9:30 盘中任务按权重从大到小补发
  （见 morning_deferred_buys.py，补发限价封顶 min(开盘价, 现价)，不追高）。

文件名 morning_0927.py 为历史命名，改动牵扯 CLI / 路由 / state 路径，暂不重命名。

独立调试运行：
    python -m web.backend.job_scripts.morning_0927 --run-once
    python -m web.backend.job_scripts.morning_0927 --time 09:15
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from ._base import (
    SHADOW_LIVE_SUBMIT_STRATEGY,
    _load_env,
    _new_executor,
    _now,
    JobScheduler,
    default_hhmm,
    log_payload,
    pipeline_for_shadow_live_submit,
    run_async_with_isolated_db,
    run_standalone,
    write_task_report,
    MORNING_AUCTION_WIDE_PRICE,
)

logger = logging.getLogger(__name__)

# 委托终态里代表「这家标的的调仓已经真正落地」的状态。
_DONE_STATUSES = {"pending", "submitted", "partial", "filled", "partial_filled"}
_FAILED_STATUSES = {"failed", "rejected", "cancelled", "error"}
# 撤单在途/失败：不能算 submitted，也不能简单标 failed（卖单可能仍挂在柜台）。
_CANCEL_FLOW_STATUSES = frozenset({"pending_cancel", "cancel_failed"})


def _code_key(value: Any) -> str:
    """归一代码，容忍 511090 / 511090.SH 两种写法。"""
    return str(value or "").strip().split(".")[0]


def _codes_in_failure_details(
    details: List[Any],
    prefix_codes: List[str],
    *,
    defer_markers: tuple = ("推迟", "暂缓"),
) -> set:
    """从 failure_details 文本里识别标的代码（仅限定在本次生成的标的集合内）。"""
    found: set = set()
    for raw in details:
        text = str(raw or "")
        if not any(m in text for m in defer_markers):
            continue
        for code in prefix_codes:
            if text.startswith(code) or f"{code} " in text:
                found.add(code)
    return found


def build_rebalance_by_code(execution: Dict[str, Any], holdings: List[Dict[str, Any]]) -> Dict[str, str]:
    """从执行结果推导每个目标标的的调仓状态。

    状态：submitted / deferred / failed / unchanged。
    只按本次目标 code 输出；管道 failed 时不再把未生成订单的标的一律标失败。
    """
    target_codes = [_code_key(h.get("code")) for h in holdings if _code_key(h.get("code"))]
    by_code: Dict[str, str] = {code: "unchanged" for code in target_codes}

    exec_status = str(execution.get("status") or "")
    results = execution.get("results") or {}

    if exec_status == "no_orders":
        return by_code

    if execution.get("submission_skipped"):
        # 补跑只落库不报单：订单已生成（created），但没有委托可核对。标 pending
        # （待执行/未报单），不能走下面的 pending→failed 兜底被误判成调仓失败。
        for order in (results.get("orders") or []):
            code = _code_key(getattr(order, "stock_code", None))
            if code in by_code:
                by_code[code] = "pending"
        return by_code

    generated = results.get("orders") or []
    gen_codes: List[str] = []
    gen_direction: Dict[str, str] = {}
    for order in generated:
        code = _code_key(getattr(order, "stock_code", None))
        if code not in by_code:
            continue
        gen_codes.append(code)
        gen_direction[code] = str(getattr(order, "direction", "buy") or "buy").lower()
        by_code[code] = "pending"

    exec_report = results.get("execution_report") or {}
    details = list(exec_report.get("failure_details") or [])
    deferred_codes = _codes_in_failure_details(details, gen_codes)
    gen_order_ids = {
        str(getattr(o, "order_id", "") or "").strip()
        for o in generated
        if getattr(o, "order_id", None)
    }

    # 先根据本轮 failure_details 标记推迟买单（避免被库里其它旧单干扰）
    for code in gen_codes:
        if code in deferred_codes:
            by_code[code] = "deferred"

    submitted = results.get("submitted_orders") or []
    for doc in submitted:
        oid = str(doc.get("order_id") or "").strip()
        if gen_order_ids and oid not in gen_order_ids:
            continue
        code = _code_key(doc.get("stock_code"))
        if code not in by_code or code in deferred_codes:
            continue
        st = str(doc.get("status") or "").strip().lower()
        if st in _CANCEL_FLOW_STATUSES:
            by_code[code] = "cancel_pending"
        elif st in _DONE_STATUSES:
            by_code[code] = "submitted"
        elif st in _FAILED_STATUSES:
            by_code[code] = "failed"

    deferred_count = int(exec_report.get("deferred") or 0)
    for code in gen_codes:
        if by_code[code] in ("submitted", "failed", "deferred", "cancel_pending"):
            continue
        if code in deferred_codes:
            by_code[code] = "deferred"
            continue
        if by_code[code] == "pending":
            if exec_status == "partial" and gen_direction.get(code) == "buy" and deferred_count > 0:
                by_code[code] = "deferred"
            elif gen_direction.get(code) == "sell" and int(exec_report.get("reused") or 0) > 0:
                by_code[code] = "cancel_pending"
            else:
                by_code[code] = "failed"

    for code, state in list(by_code.items()):
        if state == "pending":
            by_code[code] = "failed"
    return by_code


def write_rebalance_receipt(
    snapshot_date: str,
    execution_date: str,
    execution: Dict[str, Any],
    by_code: Dict[str, str],
) -> Optional[str]:
    """按快照交易日写调仓回执；失败只记日志，不影响早盘任务结果。"""
    if not snapshot_date:
        logger.error("早盘回执未写：快照无 trade_date")
        return None
    payload = {
        "snapshot_date": snapshot_date,
        "execution_date": execution_date,
        "executed_at": datetime.now().isoformat(sep=" ", timespec="seconds"),
        "status": execution.get("status"),
        "orders_submitted": int((execution.get("statistics") or {}).get("orders_submitted") or 0),
        "by_code": by_code,
    }
    from zstock.data_management import shadow_store

    try:
        if shadow_store.save_receipt(payload):
            return f"mongodb://{shadow_store.COL_RECEIPTS}/{snapshot_date}"
        logger.error("写调仓回执失败: 存储层返回 False")
        return None
    except Exception as e:
        logger.error("写调仓回执失败: %s", e)
        return None


def _morning_report_text(
    now: datetime,
    result: Dict[str, Any],
    snapshot: Dict[str, Any],
    by_code: Dict[str, str],
    market_day: str,
) -> str:
    """「最近一份早盘报告」正文：早盘任务自己的执行收口，不是盘前体检报告。

    8:00 盘前体检报告（影子账/行情/风控结论）由盘前卡片展示；这里只记录
    9:15 早盘读到的下单目标、生成并提交了多少委托、各标的调仓结果。
    """
    lines = [
        f"# 9:15 早盘任务报告 · {result.get('trade_date') or now.strftime('%Y-%m-%d')}",
        "",
        f"生成时间：{now.strftime('%Y-%m-%d %H:%M:%S')}",
        f"执行状态：{result.get('status')}",
        "",
        "## 执行收口（只判定订单生成 + 委托提交）",
        f"目标标的 {int(result.get('target_count') or 0)} / "
        f"新提交委托 {int(result.get('orders_submitted') or 0)} / "
        f"复用已有委托 {int(result.get('orders_reused') or 0)} / "
        f"推迟 {int(result.get('orders_deferred') or 0)} 笔",
        f"执行管道状态：{result.get('execution_status') or '-'}",
    ]
    if result.get("snapshot_date"):
        lines.append(f"影子账快照日：{result['snapshot_date']}")
    if market_day:
        lines.append(f"全市场最新行情日：{market_day}")
    signal_day = str((snapshot or {}).get("signal_trade_date") or "")
    if signal_day:
        lines.append(f"影子账 signal_trade_date：{signal_day}")
    if result.get("rebalance_receipt"):
        lines.append(f"调仓回执：{result['rebalance_receipt']}")
    note = result.get("defer_note") or result.get("error")
    if note:
        tag = "推迟说明" if result.get("defer_note") and not result.get("error") else "说明"
        lines.append(f"{tag}：{note}")
    detail_lines = list(result.get("failure_details") or [])
    if detail_lines:
        lines += ["", "## 提交明细/推迟原因（节选）"]
        lines.extend(f"  - {d}" for d in detail_lines[:12])

    holdings = (snapshot or {}).get("holdings") or []
    lines += ["", f"## 本轮下单目标（读自影子账，共 {len(holdings)} 只）"]
    for h in holdings:
        w = float(h.get("weight") or 0.0)
        pct = w * 100 if w <= 1 else w
        lines.append(f"  - {str(h.get('code') or '-')} {pct:.2f}%")
    if (snapshot or {}).get("market_grade"):
        from zstock.common.config.strategy_config import load_strategy_params
        from zstock.strategy_management.market_book import (
            VOLATILITY_REGIME_LABELS,
            normalize_volatility_regime,
        )

        brake = (load_strategy_params().get("book_regime") or {}).get("volatility_brake") or {}
        vol_regime = normalize_volatility_regime(dict(snapshot), brake)
        vol_label = VOLATILITY_REGIME_LABELS.get(vol_regime, vol_regime)
        lines.append(
            f"影子账灯色：{snapshot.get('market_grade')} / "
            f"仓位状态：{snapshot.get('book_state')} / "
            f"市场波动：{vol_label}"
        )
    lines += ["", "## 各标的调仓结果"]
    if by_code:
        lines += [f"  - {code}: {state}" for code, state in by_code.items()]
    else:
        lines.append("  （本轮无目标标的结果）")
    lines += [
        "",
        "说明：本报告只记录 9:15 早盘任务自身执行结果；"
        "8:00 盘前体检报告请在盘前体检任务卡片查看。",
    ]
    return "\n".join(lines) + "\n"


def _write_morning_report(
    result: Dict[str, Any],
    snapshot: Dict[str, Any],
    by_code: Dict[str, str],
    market_day: str,
    *,
    now: Optional[datetime] = None,
) -> None:
    """报告写入失败不影响下单主流程；缺影子账/行情过旧等提前 return 也要落报告。"""
    now = now or datetime.now()
    try:
        path = write_task_report(
            "morning", str(result.get("trade_date") or now.strftime("%Y-%m-%d")),
            _morning_report_text(now, result, snapshot, by_code, market_day),
        )
        if path:
            logger.info("早盘任务报告已写入 %s", path)
    except Exception:
        logger.exception("早盘任务报告生成失败（不影响任务结果）")


async def _latest_market_day(before: str = "") -> str:
    """全市场最新行情日（OHLCV 最大 trade_date），用于校验影子账 signal 是否过旧。

    影子账 JSON 的 trade_date 是「今天要执行的自然日标签」；signal_trade_date 才是
    夜跑选股用的行情截止日。若 signal_trade_date 落后于 market_day，说明目标基于旧行情。

    ``before`` 传执行日标签时，只取**严格早于该执行日**的行情日：补跑过去某天时
    行情库往往已经同步进了执行日当天乃至之后的行情，拿"库里最新的一天"去比昨晚
    选股的 signal，必然判成过旧并拒绝下单。执行日开盘前真正可得的最新行情日只能是
    前一交易日。实时定时跑/立即跑/CLI 不传 before（等价空串），仍按原口径取全库
    最大行情日，下单决策与改动前完全一致；只有补跑路径才传执行日。
    """
    from zstock.common.utils.db_utils import get_database

    query = {"period": "D"}
    if before:
        query = {"period": "D", "trade_date": {"$lt": before}}
    doc = await get_database()["zstock_ohlcv"].find_one(
        query, {"trade_date": 1}, sort=[("trade_date", -1)]
    )
    return str(doc.get("trade_date") or "")[:10] if doc else ""


def run(*, trade_date: Optional[str] = None) -> Dict[str, Any]:
    """从 MongoDB 读当天影子账快照 → 生成订单 → 提交委托（同步入口，供调度器线程池调用）。"""
    from zstock.monitor_management.event_log import event_source

    _load_env()
    day = trade_date or _now().strftime("%Y-%m-%d")
    with event_source("trading_morning"):
        return run_async_with_isolated_db(lambda: _run_async(day))


async def _run_async(
    day: str,
    *,
    executor: Any = None,
    poll_reports: bool = True,
    submit_to_broker: bool = True,
    push_wecom: bool = True,
    auction_wide_price: Optional[bool] = None,
    buy_cap_at_open: bool = False,
) -> Dict[str, Any]:
    """早盘集合竞价执行体。

    executor/poll_reports 供并入盘中任务首拍时复用：盘中已建好执行器并 poll 过回报，
    这里不再重复建连与 poll。独立 CLI 调用时不传，行为与原来完全一致。
    submit_to_broker=False 是补跑专用：走完整读影子账 → 生成订单 → created 落库，
    但在报单前收口（pipeline 只落库不报单），不向 QMT 发真实委托；企微也跳过。
    """
    import pandas as pd

    from ._base import load_shadow_for_calendar_day

    label_day = str(day or "").strip()[:10]
    if not label_day:
        label_day = _now().strftime("%Y-%m-%d")
    result: Dict[str, Any] = {
        "task": "morning", "trade_date": label_day, "status": "error",
        "target_count": 0, "orders_submitted": 0, "error": None,
        "snapshot_date": None, "rebalance_receipt": None,
    }
    # 报告素材在 try 外初始化：影子账缺失、行情日落后等提前 return 的分支
    # 也会在 finally 里落成一份带原因的报告，卡片不会出现「暂无报告」。
    snapshot: Dict[str, Any] = {}
    by_code: Dict[str, str] = {}
    market_day = ""
    try:
        logger.info("9:15 集合竞价·从 MongoDB 读取影子账快照 trade_date=%s", label_day)
        snapshot, shadow_err = load_shadow_for_calendar_day(
            label_day, require_non_empty_holdings=True,
        )
        if shadow_err:
            result["error"] = f"{shadow_err}，拒绝真实下单"
            logger.error("早盘任务：%s", result["error"])
            return result
        snapshot_date = str(snapshot.get("trade_date") or "").strip()[:10]
        result["snapshot_date"] = snapshot_date
        log_payload(f"9:15 集合竞价·影子账快照 {label_day}", snapshot)
        holdings = snapshot.get("holdings") or []
        result["target_count"] = len(holdings)
        signal_day = str(snapshot.get("signal_trade_date") or "").strip()[:10]
        logger.info("9:15 集合竞价·校验 signal_trade_date（影子账 %s，行情库最新待查）", signal_day or "-")
        # 口径收紧：只有补跑（submit_to_broker=False）才按「严格早于执行日」取行情日，
        # 避免历史日已入库当日行情导致 signal 被误判过旧；实时定时跑/立即跑/CLI 一律
        # 传空串走原来的「全库最大行情日」口径，下单决策与改动前完全一致。
        market_day = await _latest_market_day(
            label_day if not submit_to_broker else ""
        )
        if market_day and signal_day and signal_day < market_day:
            result["error"] = (
                f"影子账 signal_trade_date={signal_day} 落后于全市场最新行情日 "
                f"{market_day}（夜跑可能未用最新行情重算），拒绝真实下单"
            )
            logger.error("早盘任务：%s", result["error"])
            return result
        logger.info(
            "9:15 集合竞价·signal 校验完成 signal=%s 全市场最新行情日=%s",
            signal_day or "-",
            market_day or "-",
        )
        frame = pd.DataFrame(
            [{"code": str(h.get("code") or ""), "weight": float(h.get("weight") or 0.0)}
             for h in holdings if str(h.get("code") or "").strip()]
        )
        # 小资金单笔提交（twap_slices=1）；09:15 落在开盘集合竞价窗口，
        # 显式 strategy 绕过 closed 判定。集合竞价统一价撮合：卖报跌停、买报涨停，
        # 按开盘价成交。自有现金按涨停价覆盖的买单本拍一并报出，只有现金不足、
        # 依赖卖单回款的才落 created 留到 9:30 后按权重补发。
        wide_price = (
            MORNING_AUCTION_WIDE_PRICE if auction_wide_price is None else bool(auction_wide_price)
        )
        price_mode_text = (
            "集合竞价宽价报价（卖报跌停/买报涨停）"
            if wide_price
            else ("现价限价、买单封顶 min(开盘价,现价)" if buy_cap_at_open else "现价限价")
        )
        logger.info(
            "9:15 集合竞价·执行层生成订单并提交（strategy=%s，%s、现金够的买单本拍报）",
            SHADOW_LIVE_SUBMIT_STRATEGY, price_mode_text,
        )
        # 并入盘中首拍时传入盘中已建好的 executor（已 poll 过回报）；独立 CLI
        # 自建 executor 时在此 poll 一次，保持与盘中一致的委托状态起点。
        if executor is None:
            executor = _new_executor()
            if poll_reports:
                try:
                    await executor.poll_broker_reports()
                except Exception:
                    logger.exception("早盘 CLI 轮询券商回报失败，按下单路径继续")
        pipe = pipeline_for_shadow_live_submit(
            auction_wide_price=wide_price, buy_cap_at_open=buy_cap_at_open,
            xtquant_executor=executor, submit_to_broker=submit_to_broker,
        )
        execution = await pipe.execute_full_pipeline(
            target_positions=frame,
            trade_date=label_day,
            strategy=SHADOW_LIVE_SUBMIT_STRATEGY,
        )
        stats = execution.get("statistics") or {}
        exec_results = execution.get("results") or {}
        exec_report = exec_results.get("execution_report") or {}
        result["status"] = "ok" if execution.get("status") in ("success", "no_orders", "partial") \
            else "error"
        result["orders_submitted"] = int(stats.get("orders_submitted") or 0)
        result["orders_reused"] = int(stats.get("orders_reused") or 0)
        result["orders_deferred"] = int(stats.get("orders_deferred") or 0)
        result["orders_generated"] = int(stats.get("orders_generated") or 0)
        result["execution_status"] = execution.get("status")
        # 补跑只落库不报单：把「已生成 N 单、未报单」的口径带出去，供报告/job.result
        # 区分「生成了订单」与「报了单」，避免 orders_submitted=0 被误读成没订单。
        if execution.get("submission_skipped"):
            result["submission_skipped"] = True
            result["qmt_submitted"] = False
            result["qmt_skip_note"] = execution.get("message") or "补跑模式：订单已落库，跳过 QMT 报单"
        pipe_err = execution.get("error")
        result["failure_details"] = list(exec_report.get("failure_details") or [])
        # partial 且仅有推迟、无提交失败：不把管道说明塞进 error/last_message（企微勿称「失败」）
        defer_only = (
            execution.get("status") == "partial"
            and int(result["orders_deferred"] or 0) > 0
            and int(stats.get("orders_failed") or 0) == 0
        )
        sell_fail_buy_defer = (
            execution.get("status") == "failed"
            and int(result["orders_deferred"] or 0) > 0
            and int(stats.get("orders_failed") or 0) > 0
        )
        if defer_only:
            # partial 且仅推迟（等卖单回款）：不是失败，说明留在 defer_note，不报 error。
            result["defer_note"] = pipe_err
            result["error"] = None
        elif sell_fail_buy_defer:
            # 2026-12-21 修复（4）：卖单/其它单提交失败（orders_failed>0、管道 failed）
            # 是真实业务失败，必须保持 status=error 并带错误文案，不能强改 ok 掩盖。
            result["defer_note"] = pipe_err
            result["error"] = pipe_err or (
                f"早盘报单失败 {int(stats.get('orders_failed') or 0)} 笔"
                f"（另有 {int(result['orders_deferred'] or 0)} 笔买单推迟）"
            )
        else:
            result["error"] = pipe_err
        logger.info(
            "9:15 集合竞价·执行层完成 管道 status=%s 新提交=%d 复用=%d 推迟=%d",
            execution.get("status"),
            result["orders_submitted"],
            result["orders_reused"],
            result["orders_deferred"],
        )
        logger.info("9:15 集合竞价·写调仓回执与早盘报告")
        # 影子账页面「调仓状态」列的数据源：按快照交易日记录每个目标标的结果。
        by_code = build_rebalance_by_code(execution, holdings)
        result["rebalance_receipt"] = write_rebalance_receipt(
            snapshot_date, label_day, execution, by_code,
        )
        logger.info("早盘任务结束 status=%s 新提交=%d 复用=%d 回执=%s",
                    result["status"], result["orders_submitted"],
                    result["orders_reused"], result["rebalance_receipt"])
    except Exception as e:
        result["status"] = "error"
        result["error"] = str(e)[:400]
        logger.exception("早盘任务执行失败")
    finally:
        _write_morning_report(result, snapshot, by_code, market_day)
        if submit_to_broker and push_wecom:
            from .morning_wecom import push_morning_wecom

            pushed, skip = push_morning_wecom(
                result,
                snapshot,
                by_code,
                market_day,
                trade_date=label_day,
            )
            result["wecom_pushed"] = pushed
            result["wecom_skip_reason"] = skip
        elif not submit_to_broker:
            # 补跑历史日：不向企微推送「早盘完成」，避免把回放当成当日真实执行。
            result["wecom_pushed"] = False
            result["wecom_skip_reason"] = "补跑模式跳过企微推送"
        else:
            # 手动「重新生成订单并提交」：真实报单但不重复推早盘企微（盘中任务另有汇总）。
            result["wecom_pushed"] = False
            result["wecom_skip_reason"] = "手动重新生成订单跳过企微推送"
    return result


_DEFAULT_HHMM = default_hhmm("morning", (9, 15))

scheduler = JobScheduler(
    key="morning",
    task_name="ZStockMorningOrders",
    cn_name="9:15早盘任务",
    hour=_DEFAULT_HHMM[0], minute=_DEFAULT_HHMM[1],
    log_name="trading_morning",
    executor=run,
)


def main(argv=None) -> int:
    return run_standalone(scheduler, description="ZStock 09:15 早盘任务（影子账目标 → 集合竞价宽价报单）", argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
