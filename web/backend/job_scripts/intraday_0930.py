"""09:15~14:55 盘中任务：每分钟一拍，早盘集合竞价报单 + 日内浮盈保护。

原独立 9:15 早盘任务与 14:56 盘尾任务均已并入本任务；目标仓统一从 MongoDB 读影子账快照。

每拍按时间分段执行（每天各自的守卫保证至多成功一次，error 时窗口内下一拍重试）：
- 9:15~9:25 首拍：集合竞价宽价报单（卖报跌停、买报涨停，按开盘价成交；morning_auction.py
  → morning_0927.py）。此时段不跑浮盈保护，避免与早盘卖单重复报同一标的。
- 9:25 起静默期：补发分支C现金不足买单第一批（柜台预埋）。集合竞价 9:25 已成交、
  卖出资金当日可用，但成交回报推送有延迟，首拍 cash 可能还没刷新；partial 时在
  9:26~9:29 下一拍继续预埋，直到成功/无候选才收口（morning_deferred_buys.py）。
  静默期逐拍不发企微；9:30 批次的未完成告警按日一次，11:30 终局告警收口。
- 9:30 首拍：核对 9:15 委托是否进券商柜台（morning_broker_check.py）+ 补发第二批。
- 9:30~11:30：窗口内每拍按权重从大到小补发（created 父单、实时重算限价、退避重试、终局告警）。
- 9:30~14:55：浮盈保护卖出（on_prices → 卖出），IntradayBook 进程内持久、跨分钟保留峰值。
- 14:00~14:55 首拍：午盘撤挂（未成交单撤销后限价±0.2%重挂，noon_resubmit.py）。
- 14:55 最后一拍：盘尾避险（撤销全部未成交委托 + 全部可用现金买 511090，tail_hedge.py）。
所有卖出/买入均经 XtQuantExecutor：跌停不买、涨停不卖。

独立运行：
    python -m web.backend.job_scripts.intraday_0930 --run-once
    python -m web.backend.job_scripts.intraday_0930 --time 09:15
    python -m web.backend.job_scripts.intraday_0930          # 常驻，交易时段每分钟
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any, Dict, List, Optional

from ._base import (
    _load_env,
    load_shadow_for_calendar_day,
    log_payload,
    _new_executor,
    _now,
    JobScheduler,
    default_hhmm,
    run_async_with_isolated_db,
    run_standalone,
    write_task_report,
)
from .morning_auction import run_morning_auction_async, should_run_morning_auction
from .morning_broker_check import (
    check_morning_orders_reached_broker,
    should_check_morning_orders,
)
from .morning_deferred_buys import submit_deferred_morning_buys
from .tail_hedge import run_tail_hedge_async, should_run_tail_hedge

logger = logging.getLogger(__name__)

# 进程内持久的 IntradayBook（浮盈峰值要跨分钟保留），按自然日重置。
_intraday_book = None
_intraday_book_day: str = ""
# 串行化两次 run()（定时 tick 与手动补跑在同一 Web 进程的不同线程里），
# 避免共享的 _guards / _intraday_book 被并发读写互相覆盖。
_RUN_LOCK = threading.Lock()
_RUN_LOCK_TIMEOUT_SECONDS = 60.0


@dataclass
class _IntradayDayGuards:
    """各子步骤「当天只成功收口一次」的进程内守卫（按自然日字段，非单例跨日不清）。"""

    morning_auction_day: str = ""
    morning_check_day: str = ""
    morning_buy_925_day: str = ""
    morning_buy_complete_day: str = ""
    morning_buy_incomplete_alert_day: str = ""
    morning_buy_unresolved_alert_day: str = ""
    noon_resubmit_day: str = ""
    tail_hedge_day: str = ""


_guards = _IntradayDayGuards()

def _morning_buy_complete_alert(
    day: str, buy: Dict[str, Any], batch: str
) -> Optional[str]:
    """补发失败/部分失败时企微文案；成功或无可补则不打。批次由调用方标注。"""
    if buy.get("status") in ("ok", "skipped"):
        return None
    if buy.get("status") == "error":
        return (
            f"【早盘买单补发失败】{day} {batch}未能补发推迟的买单："
            f"{buy.get('error') or '未知'}"
        )
    if buy.get("failed", 0) > 0 or buy.get("status") == "partial":
        detail = "、".join((buy.get("order_ids") or [])[:6])
        return (
            f"【早盘买单补发未完成】{day} {batch}：待补 {buy.get('pending_buys')} 只，"
            f"新提交 {buy.get('submitted')}、复用 {buy.get('reused')}、"
            f"仍失败 {buy.get('failed')}。order_id：{detail}"
        )
    return None


def _morning_check_alert(day: str, check: Dict[str, Any]) -> str:
    """核对异常时的告警文案；走 alert_session 聚合，一次任务最多一条企微。"""
    if check.get("status") == "error":
        return (
            f"【9:15 委托核对失败】{day} 首拍无法确认早盘委托是否进柜台："
            f"{check.get('error')}。请人工核对 D:\\GJZQqmt\\http_bridge.log 的 "
            f"ORDER_QUEUED / order_shares 与 9:30 后 query_stock_orders。"
        )
    missing = check.get("missing") or []
    detail = "、".join(missing[:8]) + ("…" if len(missing) > 8 else "")
    return (
        f"【9:15 委托未进柜台】{day} 早盘 {check.get('morning_orders')} 笔委托中 "
        f"{len(missing)} 笔在 9:30 券商委托列表里找不到（券商当日委托 "
        f"{check.get('broker_orders')} 笔，查了 {check.get('attempts')} 次），"
        f"可能柜台未暂存 9:15 委托或已被判废单。未进柜台：{detail}。"
        f"请核对 D:\\GJZQqmt\\http_bridge.log 的 ORDER_QUEUED / order_shares "
        f"与 9:30 后 query_stock_orders；14:00 本任务内午盘撤挂只处理未成交委托，看不到废单。"
    )


def _intraday_report_text(
    now: datetime,
    result: Dict[str, Any],
    targets: List[str],
) -> str:
    """「最近一份盘中报告」正文：最近一拍的输入、决策与委托明细。

    盘中任务每分钟一次，所以同日重跑覆盖（与其它 6 个任务同一规则），
    展示的是最新一拍而不是全天汇总；全天记录仍在调度日志预览里。
    """
    orders = result.get("orders") or []
    lines = [
        f"# 9:30~14:55 盘中任务报告 · {result.get('trade_date') or now.strftime('%Y-%m-%d')}",
        "",
        f"本拍时间：{now.strftime('%Y-%m-%d %H:%M:%S')}",
        f"执行状态：{result.get('status')}",
        "",
        "## 本拍收口",
        f"风控卖出动作 {len(result.get('actions') or [])} / "
        f"提交委托 {int(result.get('orders_submitted') or 0)}",
        f"影子账目标代码：{', '.join(targets) if targets else '-'}",
    ]
    auction = result.get("morning_auction")
    if isinstance(auction, dict):
        lines.append(
            "9:15 集合竞价报单："
            f"status={auction.get('status')} 目标={auction.get('target_count')} "
            f"新提交={auction.get('orders_submitted')} 复用={auction.get('orders_reused')} "
            f"推迟={auction.get('orders_deferred')} "
            f"生成={auction.get('orders_generated', 0)}"
        )
        if auction.get("submission_skipped"):
            lines.append(
                "  补跑模式：订单已生成并以 created 落库（qmt_submitted=false），"
                "未向 QMT 报单；" + str(auction.get("qmt_skip_note") or "")
            )
        if auction.get("error"):
            lines.append(f"  说明：{auction['error']}")
    check = result.get("morning_broker_check")
    if isinstance(check, dict):
        lines.append(
            "9:15 委托进柜台核对："
            f"status={check.get('status')} 早盘委托={check.get('morning_orders')} "
            f"落柜台={len(check.get('landed') or [])} 缺口={len(check.get('missing') or [])} "
            f"券商委托={check.get('broker_orders')} 查询次数={check.get('attempts')}"
        )
    buy_fill = result.get("morning_deferred_buys")
    if isinstance(buy_fill, dict):
        batch = result.get("morning_deferred_batch") or ""
        lines.append(
            f"早盘推迟买单补发（{batch or '9:25~11:30'}）："
            f"status={buy_fill.get('status')} 待补={buy_fill.get('pending_buys')} "
            f"新提交={buy_fill.get('submitted')} 复用={buy_fill.get('reused')} "
            f"失败={buy_fill.get('failed')}"
        )
    noon = result.get("noon_resubmit")
    if isinstance(noon, dict):
        lines.append(
            "14:00 午盘撤挂："
            f"status={noon.get('status')} 撤单={noon.get('cancelled')} "
            f"新挂={noon.get('resubmitted')} 挂单失败={noon.get('resubmit_failed')} "
            f"缺现价跳过={noon.get('resubmit_skipped')}"
        )
    tail = result.get("tail_hedge")
    if isinstance(tail, dict):
        lines.append(
            "14:55 盘尾避险："
            f"status={tail.get('status')} 撤单={tail.get('cancelled')} "
            f"撤单失败={tail.get('cancel_failed')} 在途跳过={tail.get('cancel_flow_skipped')} "
            f"可用现金={float(tail.get('cash') or 0):.2f} "
            f"{tail.get('bond_code')} x{tail.get('bond_volume')}"
        )
        if tail.get("message"):
            lines.append(f"  说明：{tail['message']}")
        if tail.get("error"):
            lines.append(f"  错误：{tail['error']}")
    if result.get("error"):
        lines.append(f"错误：{result['error']}")
    lines += ["", f"## 本拍风控卖出订单（{len(orders)} 笔）"]
    if orders:
        for i, d in enumerate(orders, 1):
            lines.append(
                f"  #{i:02d} order_id={d.get('order_id') or '-'} "
                f"code={d.get('stock_code') or '-'} side={d.get('direction') or '-'} "
                f"vol={d.get('volume')} price={d.get('price')} "
                f"xt={d.get('xt_order_id') or '-'} "
                f"reason={d.get('reason') or '-'}"
                + (f" submit_error={d['submit_error']}" if d.get("submit_error") else "")
            )
    else:
        lines.append("  （本拍无风控卖出订单）")
    lines += [
        "",
        "说明：盘中任务每分钟执行一拍，本报告为最近一拍的结果（同日覆盖）；"
        "全天完整记录见「调度日志预览」。",
    ]
    return "\n".join(lines) + "\n"


def _write_intraday_report(
    now: datetime, result: Dict[str, Any], targets: List[str]
) -> None:
    """报告写入失败不影响风控主流程；影子账缺失等提前 return 也要落报告。"""
    try:
        path = write_task_report(
            "intraday", str(result.get("trade_date") or now.strftime("%Y-%m-%d")),
            _intraday_report_text(now, result, targets),
        )
        if path:
            logger.info("盘中任务报告已写入 %s", path)
    except Exception:
        logger.exception("盘中任务报告生成失败（不影响任务结果）")


# 2026-12-21 新增：按日守卫持久化。这些标志原先只在进程内存，Web 重启后
# 「每天至多一次」全部失效（重复告警、重复核对/补发、浮盈峰值丢失）。
# 只落 JSON 轻量状态（不含 IntradayBook 对象本身，峰值仍为进程内）。
_GUARD_FIELDS = (
    "morning_auction_day",
    "morning_check_day",
    "morning_buy_925_day",
    "morning_buy_complete_day",
    "morning_buy_incomplete_alert_day",
    "morning_buy_unresolved_alert_day",
    "noon_resubmit_day",
    "tail_hedge_day",
)


def _guard_state_path(day: str):
    from ._base import OUTPUT_ROOT

    return OUTPUT_ROOT / "intraday" / f"guards_{day}.json"


def _load_guard_state(day: str) -> None:
    """恢复当天已收口的守卫；文件不存在/损坏不影响执行。"""
    import json

    global _guards
    day = str(day or "").strip()[:10]
    if not day:
        return
    stale = any(
        (v := str(getattr(_guards, field, "") or "").strip()[:10]) and v != day
        for field in _GUARD_FIELDS
    )
    if stale:
        _guards = _IntradayDayGuards()
    try:
        data = json.loads(_guard_state_path(day).read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(data, dict):
        return
    for field in _GUARD_FIELDS:
        val = str(data.get(field) or data.get(f"_guards.{field}") or "")
        if val:
            setattr(_guards, field, val)


def _save_guard_state(day: str) -> None:
    """保存当天守卫状态（写失败只告警，不影响主流程）。"""
    import json

    try:
        path = _guard_state_path(day)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {}
        for field in _GUARD_FIELDS:
            val = str(getattr(_guards, field, "") or "")
            payload[field] = val if val == day else ""
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        logger.error("盘中任务守卫状态保存失败（不影响执行）", exc_info=True)


def _finalize_intraday_status(
    result: Dict[str, Any], *, now: Optional[datetime] = None
) -> None:
    """各子步骤失败汇总到顶层；午盘 partial 抬升为 status=partial（job_result 会带 message）。

    14:55 是盘中最后一拍：此后没有下一拍可重试，午盘撤挂仍是 partial 时按
    error 收口，避免调度器把「已无机会重试的未完成」记成 ok 且不发告警。
    """
    sub_errors: List[str] = []
    auction_r = result.get("morning_auction")
    if isinstance(auction_r, dict) and auction_r.get("status") == "error":
        sub_errors.append(
            f"9:15 集合竞价报单失败：{auction_r.get('error') or '未知原因'}"
        )
    check_r = result.get("morning_broker_check")
    if isinstance(check_r, dict):
        if check_r.get("status") == "error":
            sub_errors.append(
                f"9:30 委托进柜台核对失败：{check_r.get('error') or '未知原因'}"
            )
        elif check_r.get("missing"):
            miss = ",".join(str(x) for x in list(check_r.get("missing") or [])[:5])
            sub_errors.append(f"9:15 委托未进柜台：{miss}")
    buy_result = result.get("morning_deferred_buys")
    if isinstance(buy_result, dict) and buy_result.get("status") in ("error", "unresolved"):
        sub_errors.append(str(buy_result.get("error") or "早盘推迟买单补发失败"))
    noon_r = result.get("noon_resubmit")
    if isinstance(noon_r, dict) and noon_r.get("status") == "error":
        sub_errors.append(f"14:00 午盘撤挂失败：{noon_r.get('error') or '未知原因'}")
    tail_r = result.get("tail_hedge")
    if isinstance(tail_r, dict) and tail_r.get("status") == "error":
        sub_errors.append(f"14:55 盘尾避险失败：{tail_r.get('error') or '未知原因'}")
    noon_partial = isinstance(noon_r, dict) and noon_r.get("status") == "partial"
    at_last_tick = (
        now is not None and (now.hour * 60 + now.minute) >= 14 * 60 + 55
    )
    if noon_partial and at_last_tick:
        sub_errors.append(
            "14:00 午盘撤挂未完全落地且已无后续拍次："
            + str(noon_r.get("error") or "未知原因")
        )
    if sub_errors:
        result["status"] = "error"
        result["error"] = "；".join(sub_errors)[:400]
        return
    if noon_partial:
        result["status"] = "partial"
        result["error"] = str(noon_r.get("error") or "14:00 午盘撤挂未完全落地")[:400]
        return
    result["status"] = "ok"
    result["error"] = None


def run(*, now: Optional[datetime] = None,
        skip_qmt_orders: bool = False) -> Dict[str, Any]:
    """skip_qmt_orders 只由「按结束日期补跑」传入，跳过全部 QMT 报单/撤单步骤。

    定时调度器（scheduler.executor）与定时任务模块的「立即跑」都无参调用本函数，
    因此默认 False 时行为与改动前完全一致。

    并发与状态隔离：
    - 模块级 ``_RUN_LOCK`` 串行化所有 run()（定时 tick 与手动补跑可能在不同线程）；
    - 补跑（skip_qmt_orders=True）使用独立的守卫与账本，结束后恢复原对象，
      绝不把实盘正在使用的 ``_guards`` / ``_intraday_book`` 覆盖成历史日状态。
    """
    from zstock.monitor_management.event_log import event_source

    global _guards, _intraday_book, _intraday_book_day

    day = (now or datetime.now()).strftime("%Y-%m-%d")
    if not _RUN_LOCK.acquire(timeout=_RUN_LOCK_TIMEOUT_SECONDS):
        logger.error(
            "盘中任务已有实例在执行，本次%s跳过", "补跑" if skip_qmt_orders else "tick"
        )
        return {
            "task": "intraday",
            "trade_date": day,
            "status": "skipped",
            "error": "盘中任务已有实例在执行，本次跳过",
            "qmt_orders_skipped": bool(skip_qmt_orders),
        }
    saved_state = None
    try:
        if skip_qmt_orders:
            # 补跑用全新的守卫/账本，不读也不写当天的守卫文件，结束后原样恢复。
            saved_state = (_guards, _intraday_book, _intraday_book_day)
            _guards = _IntradayDayGuards()
            _intraday_book = None
            _intraday_book_day = ""
        else:
            _load_guard_state(day)
        _load_env()
        try:
            with event_source("trading_intraday"):
                result = run_async_with_isolated_db(
                    lambda: _run_async(now=now, skip_qmt_orders=skip_qmt_orders)
                )
        finally:
            if not skip_qmt_orders:
                _save_guard_state(day)
    finally:
        if saved_state is not None:
            _guards, _intraday_book, _intraday_book_day = saved_state
        _RUN_LOCK.release()
    return result


async def _run_async(*, now: Optional[datetime] = None,
                     skip_qmt_orders: bool = False) -> Dict[str, Any]:
    from zstock.common.utils.common_utils import normalize_code

    from .intraday_book import IntradayBook

    global _intraday_book, _intraday_book_day, _guards

    now = now or datetime.now()
    day = now.strftime("%Y-%m-%d")
    result: Dict[str, Any] = {
        "task": "intraday", "trade_date": day, "status": "error",
        "sells": 0, "orders_submitted": 0, "actions": [], "orders": [],
        "morning_auction": None,
        "morning_broker_check": None,
        "morning_deferred_buys": None,
        "noon_resubmit": None,
        "tail_hedge": None,
        "error": None,
        # 补跑模式标记：报告与 job.result 可据此区分「没单」是设计如此还是故障。
        "qmt_orders_skipped": skip_qmt_orders,
    }
    # 报告素材提到 try 外：影子账缺失、早盘核对失败、异常各分支都在
    # finally 里落一份报告，卡片不会出现「暂无报告」。
    targets: List[str] = []
    try:
        executor = _new_executor()
        if _intraday_book is None or _intraday_book_day != day:
            _intraday_book = IntradayBook()
            _intraday_book_day = day
            logger.info("盘中任务：新交易日 %s，重置 IntradayBook", day)

        book: IntradayBook = _intraday_book

        snapshot, shadow_err = load_shadow_for_calendar_day(day)
        if shadow_err:
            result["error"] = shadow_err
            logger.error("盘中任务：%s，本 tick 不沿用其它日期的影子账", shadow_err)
            return result
        log_payload(f"盘中使用影子账快照 {day}", snapshot)
        holdings = snapshot.get("holdings") or []
        # 目标代码（今天策略想持有的，盘中卖掉后 14:56 会避险，不再买回个股）
        targets = [str(h.get("code") or "") for h in holdings if str(h.get("code") or "").strip()]
        book.note_targets(targets)

        # 券商持仓同步到账本
        positions = executor.get_positions() or []
        codes = [normalize_code(str(p.get("code") or "")) for p in positions]
        codes += [normalize_code(c) for c in targets]
        codes = sorted({c for c in codes if c})
        prices = executor.get_price_map(codes)
        # 每次 tick 的输入完整落日志：影子账目标、券商持仓、行情快照都看得到，
        # 才能判断后面的卖出决策是基于什么数据算出来的。
        log_payload("盘中 tick 输入（影子账目标/持仓/行情）", {
            "trade_date": day, "targets": targets, "codes": codes,
            "positions": positions, "prices": prices,
        })
        for pos in positions:
            code = normalize_code(str(pos.get("code") or ""))
            cost = float(pos.get("cost_price") or prices.get(code) or 0.0)
            book.sync(
                code,
                int(pos.get("volume") or 0),
                int(pos.get("can_use_volume") or 0),
                cost,
            )
        if not getattr(book, "_day", ""):
            book.on_open(prices, day)

        # 先推进订单状态机，避免按过期的委托状态判断
        try:
            await executor.poll_broker_reports()
        except Exception:
            logger.exception("盘中 tick 轮询券商回报失败，按旧状态继续")

        # 9:15 集合竞价报单（并入盘中首拍，原独立 9:15 早盘任务已撤销）：
        # 9:15~9:25 窗口内首拍读影子账 → 校验 → 集合竞价宽价报单 → 回执/报告/企微。
        # 复用本拍 executor（已 poll），不再重复建连/poll；每天至多成功一次，
        # error 时窗口内下一拍重试。9:30 前不跑浮盈保护（见下方 on_prices 守卫）。
        if skip_qmt_orders and should_run_morning_auction(now, done_day=_guards.morning_auction_day):
            # 补跑历史日：照常读影子账 → 生成集合竞价调仓订单 → created 落库（带
            # qmt_submitted=False/backfill 标记），但绝不向 QMT 桥报单。这样 MongoDB
            # 里当天有订单数据，供订单列表 / 18:00 盘后对账 / 影子跟踪使用；真实委托
            # 一步都不做。dry-run 在 pipeline 的 persist 之后收口（见 _base 工厂）。
            logger.info("补跑模式：9:15 集合竞价只生成订单并落库（created），跳过 QMT 真实下单")
            auction_result = await run_morning_auction_async(
                day, executor=executor, now=now, submit_to_broker=False
            )
            result["morning_auction"] = auction_result
            if auction_result.get("status") == "ok":
                _guards.morning_auction_day = day
        elif should_run_morning_auction(now, done_day=_guards.morning_auction_day):
            logger.info("步骤：9:15 集合竞价报单（并入盘中首拍）")
            auction_result = await run_morning_auction_async(day, executor=executor, now=now)
            result["morning_auction"] = auction_result
            if auction_result.get("status") == "ok":
                _guards.morning_auction_day = day
            else:
                logger.error(
                    "9:15 集合竞价报单失败（窗口内下一拍重试）：%s",
                    auction_result.get("error"),
                )

        # 09:30 起首次可核对拍：核对 9:15 早盘委托是否真的进了券商柜台。
        # 9:25-9:30 交易所主机不接收申报，靠国金 QMT 柜台暂存；暂存失败会变废单。
        # 2026-12-21 修复：不再限制在 9:30~9:36 窗口（错过/重启会整天漏查），
        # 9:30 后当天第一拍只要未核对过就补做一次，失败则下一拍重试。
        # 核对失败不抛异常，不影响下面的浮盈保护。
        # 补跑时不核对「9:15 委托是否进柜台」：既没有报单，也不该发核对告警。
        if not skip_qmt_orders and should_check_morning_orders(now, done_day=_guards.morning_check_day):
            check = await check_morning_orders_reached_broker(executor, day)
            result["morning_broker_check"] = check
            if check.get("status") in ("ok", "skipped"):
                _guards.morning_check_day = day
            if check.get("status") == "error" or check.get("missing"):
                from zstock.monitor_management.alerts import send_alert_async

                await send_alert_async(_morning_check_alert(day, check))

        # 补发买单会向 QMT 报单，补跑时整段跳过（也不发窗口内告警）。
        if not skip_qmt_orders and _guards.morning_buy_complete_day != day:
            # list_pending_morning_buy_orders 在此局部导入：它只被本段用到；
            # submit_deferred_morning_buys 用模块顶层绑定（勿重导入，会绕过 monkeypatch 桩）。
            from .morning_deferred_buys import (
                in_preopen_batch,
                in_resubmit_window,
                list_pending_morning_buy_orders,
                resubmit_window_ended,
            )

            try:
                all_docs = await executor.query_all_orders()
            except Exception as e:
                all_docs = []
                result["morning_deferred_buys"] = {
                    "status": "error",
                    "error": f"读取本地订单失败: {e}"[:200],
                }
                logger.error("盘中任务读取订单失败，跳过补发: %s", e)
            else:
                pending_docs = list_pending_morning_buy_orders(all_docs, day)
                # 补发两批：9:25~9:30 静默期首批预埋（回款当日已可用，但成交回报推送
                # 有秒级延迟，partial/error 不收口，下一拍继续，成功/无候选才收口）；
                # 9:30~11:30 开盘后第二批 + 每拍重试（partial 同样留到下一拍）。
                # 窗口外仅在手动「立即跑」且有 pending 时尝试；≥11:30 终局告警每天一次。
                window_ended = resubmit_window_ended(now)
                preopen = in_preopen_batch(now)
                in_window = in_resubmit_window(now)
                # 窗口结束后本拍仍要跑一次终局告警，但收口标志必须等执行成功
                # 返回后再置位（2026-12-21 修复：旧逻辑先置 complete_day，补发/
                # 告警若抛异常整段跳过，当天再没机会重试终局告警）。
                if window_ended:
                    should_try = bool(pending_docs) and _guards.morning_buy_unresolved_alert_day != day
                    if not should_try:
                        _guards.morning_buy_complete_day = day
                elif preopen:
                    should_try = _guards.morning_buy_925_day != day
                elif in_window:
                    should_try = True
                else:
                    should_try = bool(pending_docs)
                if should_try:
                    batch_label = "9:25 首批预埋" if preopen else (
                        "9:30 第二批" if in_window and (now.hour, now.minute) == (9, 30) else (
                            "9:30 批次续补" if in_window else "手动补发"
                        )
                    )
                    logger.info("步骤：%s早盘推迟买单（待补 %d 笔）", batch_label, len(pending_docs))
                    # now= 是补发窗口控制的唯一入口：生产代码始终传当拍时间，
                    # 不再为测试桩留无 now 的兜底调用（那会绕过 09:25~11:30 窗口）。
                    buy_fill = await submit_deferred_morning_buys(executor, day, now=now)
                    result["morning_deferred_buys"] = buy_fill
                    result["morning_deferred_batch"] = batch_label
                    if preopen:
                        # 静默期首批：回款当日已可用，但成交回报有秒级延迟，
                        # 首拍 partial/error 不收口，9:26~9:29 下一拍继续预埋；
                        # 只有成功/无候选/全部硬失败才收口。离开窗口交 9:30 批次继续。
                        if buy_fill.get("status") in ("ok", "skipped", "unresolved"):
                            _guards.morning_buy_925_day = day
                    elif in_window and (
                        buy_fill.get("status") in ("ok", "skipped")
                        or (buy_fill.get("status") == "unresolved"
                            and buy_fill.get("exhausted_order_ids"))
                    ):
                        # 全部成功/无候选，或候选已全部硬失败达上限（告警一次后退出）
                        # 才收口；partial 留到下一拍。
                        _guards.morning_buy_complete_day = day
                    if window_ended:
                        _guards.morning_buy_unresolved_alert_day = day
                        _guards.morning_buy_complete_day = day
                    # 静默期逐拍重试不发企微；9:30 批次的未完成告警按日只发一次
                    # （窗口内 120 拍每拍都发会刷屏），未了结的由 11:30 终局告警收口。
                    if preopen and buy_fill.get("status") in ("partial", "error"):
                        alert_buy = None
                    elif in_window and _guards.morning_buy_incomplete_alert_day == day:
                        alert_buy = None
                    else:
                        alert_buy = _morning_buy_complete_alert(day, buy_fill, batch_label)
                    if alert_buy:
                        if in_window:
                            _guards.morning_buy_incomplete_alert_day = day
                        from zstock.monitor_management.alerts import send_alert_async

                        await send_alert_async(alert_buy)

        from .noon_resubmit import run_noon_resubmit_async, should_run_noon_resubmit

        if not skip_qmt_orders and should_run_noon_resubmit(now, done_day=_guards.noon_resubmit_day):
            logger.info("步骤：14:00 午盘撤挂（并入盘中任务）")
            noon_result = await run_noon_resubmit_async(
                executor, now=now, poll_reports=False,
            )
            result["noon_resubmit"] = noon_result
            if noon_result.get("status") == "ok":
                _guards.noon_resubmit_day = day
            elif noon_result.get("status") == "error":
                logger.error(
                    "午盘撤挂失败（下一拍将重试直至成功或离开 14:00~14:55）：%s",
                    noon_result.get("error"),
                )

        # 9:30 前是集合竞价/静默期：只做早盘报单与补发，不跑浮盈保护卖出，
        # 避免与早盘集合竞价的卖单重复报同一标的。9:30 连续竞价开始才恢复。
        if now.time() < time(9, 30):
            actions = []
            logger.info("盘中本 tick 在 9:30 前（集合竞价/静默期），跳过浮盈保护卖出")
        else:
            actions = book.on_prices(now, prices)
        log_payload("盘中 on_prices 决策动作", actions)
        if not actions:
            logger.info("盘中本 tick 无风控卖出动作（on_prices 返回空），不生成订单")

        if skip_qmt_orders and actions:
            # 决策日志已在上面 log_payload 留痕；这里只不落订单、不调 submit_order。
            logger.info("补跑模式：跳过 %d 个风控卖出动作的 QMT 报单，仅保留决策日志", len(actions))
        applied: List[dict] = []
        orders_detail: List[dict] = []
        for action in ([] if skip_qmt_orders else actions):
            code = str(action.get("code") or "")
            volume = int(action.get("volume") or 0)
            price = float(action.get("price") or 0.0)
            if not code or volume <= 0 or price <= 0:
                logger.info("盘中决策动作无效，跳过生成订单: %s", action)
                continue
            from zstock.common.entity.order_entity import Order

            seq = int(getattr(book, "_intraday_seq", 0)) + 1
            book._intraday_seq = seq  # type: ignore[attr-defined]
            order = Order(
                order_id=f"INTRADAY-{day}-{seq:04d}-{normalize_code(code)}",
                stock_code=code,
                direction="sell",
                volume=volume,
                price_type="limit",
                price=price,
            )
            # 生成的每一笔订单完整落日志（order_id/代码/方向/数量/价格类型/
            # 限价/触发原因），这是核对"盘中风控到底卖了什么"的唯一依据。
            detail = {**order.to_dict(), "reason": action.get("reason"), "action": action}
            orders_detail.append(detail)
            log_payload(f"盘中生成订单 {order.order_id}", detail)
            logger.info(
                "  订单 %s %s %s x%d %s价 %s（%s）",
                order.order_id, order.stock_code, order.direction,
                order.volume, order.price_type,
                f"{order.price:.3f}" if isinstance(order.price, (int, float)) else "None",
                action.get("reason"),
            )
            try:
                xt_order_id = await executor.submit_order(order)
            except Exception as e:
                detail["submit_error"] = str(e)[:200]
                logger.exception("盘中订单 %s 提交失败", order.order_id)
                raise
            detail["xt_order_id"] = xt_order_id
            applied.append(action)
            logger.info("盘中订单提交完成 order_id=%s xt_order_id=%s", order.order_id, xt_order_id)
            logger.info("盘中风控卖出 %s x%d @ %.3f（%s）",
                        code, volume, price, action.get("reason"))

        # 14:55 最后一拍：原 14:56 独立盘尾任务已并入本任务。放在当拍风控卖出提交之后，
        # 才能把刚提交的未成交卖单一并撤销，再用全部可用现金买国债避险。executor 复用
        # 本拍的（开头已 poll 过回报），不另开 DB 会话、不重复 poll。
        if not skip_qmt_orders and should_run_tail_hedge(now, done_day=_guards.tail_hedge_day):
            logger.info("步骤：14:55 盘尾避险（并入盘中最后一拍）")
            tail_result = await run_tail_hedge_async(executor, now=now, poll_reports=False)
            result["tail_hedge"] = tail_result
            tstatus = tail_result.get("status")
            if tstatus in ("ok", "no_orders"):
                _guards.tail_hedge_day = day
            elif tstatus == "error":
                logger.error("盘尾避险失败（当日不再重试）：%s", tail_result.get("error"))
            # 概要提到顶层，让调度状态栏（JobScheduler._summarize）也看得到盘尾结果。
            result["bond_volume"] = tail_result.get("bond_volume") or 0
            result["cancelled"] = tail_result.get("cancelled") or 0
            result["cancel_flow_skipped"] = tail_result.get("cancel_flow_skipped") or 0
            if tail_result.get("message"):
                result["message"] = tail_result["message"]
            elif tstatus == "error":
                result["message"] = f"盘尾避险失败：{str(tail_result.get('error'))[:120]}"

        if skip_qmt_orders:
            auction = result.get("morning_auction") or {}
            gen = int(auction.get("orders_generated") or 0)
            result["orders_generated"] = gen
            result["message"] = (
                "补跑模式：9:15 集合竞价已生成并落库 "
                f"{gen} 笔订单（created，qmt_submitted=false）；"
                "已跳过全部 QMT 报单/撤单步骤（9:15 报单、9:25 补发买单、14:00 撤挂、"
                "风控卖出、14:55 盘尾避险），不产生真实委托"
            )
        result["sells"] = len(applied)
        result["orders_submitted"] = len(applied)
        result["actions"] = applied
        result["orders"] = orders_detail
        _finalize_intraday_status(result, now=now)
        log_payload("盘中 tick 执行汇总", result)
    except Exception as e:
        result["status"] = "error"
        result["error"] = str(e)[:400]
        logger.exception("盘中任务执行失败")
    finally:
        _write_intraday_report(now, result, targets)
    return result


_DEFAULT_HHMM = default_hhmm("intraday", (9, 15))

scheduler = JobScheduler(
    key="intraday",
    task_name="ZStockIntradayRisk",
    cn_name="9:15~14:55盘中任务",
    hour=_DEFAULT_HHMM[0], minute=_DEFAULT_HHMM[1],
    log_name="trading_intraday",
    executor=run,
    interval_minutes=True,
    poll_seconds=5,
)


def main(argv=None) -> int:
    return run_standalone(scheduler, description="ZStock 09:15~14:55 盘中任务（9:15 早盘集合竞价报单 + 9:25 补发 + 每分钟浮盈保护 + 14:00 撤挂 + 14:55 盘尾避险）", argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
