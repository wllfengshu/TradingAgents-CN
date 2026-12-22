"""9:25 起补发 9:15 早盘分支C（现金不足）推迟的买单。

9:15 集合竞价时，自有现金按涨停价不足以覆盖的买单只落库为 created、不提交。
集合竞价 9:25 撮合成交后卖出资金当日即可用于买入（T+1 仅限制提现），所以回款
在 9:25 就已到位；但成交回报推送到柜台/QMT 有秒级延迟，首拍实时现金可能还没刷新。
补发分两批：9:25 起在静默期柜台预埋第一批（partial/error 下一拍继续试，成功后收口）；
9:30 交易所开收单、回款确定到账，再补第二批并兜底；两批都用 min(开盘价, 现价)
封顶不追高。随后在 09:25~11:30 窗口内按权重从大到小每拍继续重试：

- 每次补发前实时重算限价（min(开盘价, 现价)，封顶不追高）与现金需求；
- 现金只够部分时，按影子账权重从大到小报单，报成功的移出候选，其余保持 created；
- 每拍重试并累计 deferred_attempts，供硬失败上限判定；
- 硬失败（涨跌停拒单/无行情等）累计到上限即告警退出，不再无限重试；
- 窗口结束仍有 created 的，明确告警列出 order_id，绝不静默悬挂。

只处理当天 YYYYMMDD- 前缀的调仓单，排除 INTRADAY/NOON/TAIL；跳过带 _B 的
TWAP 子单记录（由父单重新拆分提交，子单 order_id 幂等复用）。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from ._base import log_payload

logger = logging.getLogger(__name__)

_OTHER_TASK_PREFIXES = ("INTRADAY-", "NOON-", "TAIL-")

# 补发窗口 09:25~11:30（分钟数，含 09:25、不含 11:30）。
# 09:25 首拍在静默期柜台预埋第一批；09:30 开盘后再补第二批。
_RESUBMIT_START_MIN = 9 * 60 + 25
_RESUBMIT_END_MIN = 11 * 60 + 30
# 9:25~9:30 静默期首批批次：首拍预埋 partial 时下一拍继续，成功/无候选才收口；
# 离开窗口后交给 9:30 批次继续。
_PREOPEN_BATCH_START_MIN = 9 * 60 + 25
_PREOPEN_BATCH_END_MIN = 9 * 60 + 30
# 硬失败重试上限：同一买单累计失败达此值即告警退出，不再重试。
_MAX_HARD_FAILURES = 3
# 硬失败达上限的企微告警按日只发一次（窗口内每拍重试，逐拍告警会刷屏）。
_hard_failure_alert_day: str = ""
# 资金腿失败导致买单无回款来源的告警，同样按日只发一次。
_unfunded_alert_day: str = ""

# 当日卖单状态分类：在途仍可能回款 / 已成交但现金可能还没刷新 / 确定不会回款。
# submitting/submit_unknown：已发往/可能已发往 QMT，即使没有 xt_order_id 也可能成交；
# cancel_failed：撤单请求失败，原卖单可能仍在场内继续成交回款；
# 这些都不能算「确定不会回款」，否则会把补发买单错误地永久标 failed。
_SELL_LIVE_STATUSES = frozenset(
    {
        "pending",
        "submitted",
        "partial",
        "partial_filled",
        "pending_cancel",
        "submitting",
        "submit_unknown",
        "cancel_failed",
    }
)
_SELL_FILLED_STATUSES = frozenset({"filled"})
_SELL_DEAD_STATUSES = frozenset({"rejected", "cancelled", "failed", "error"})
# 未提交/空状态不参与回款判定（既不算在途也不算已死）。
_SELL_NEUTRAL_STATUSES = frozenset({"", "created"})


def _doc_belongs_to_day(doc: Dict[str, Any], day: str) -> bool:
    d = str(day or "").strip()[:10]
    if not d:
        return False
    for key in ("trade_date", "submitted_at", "created_at"):
        val = doc.get(key)
        if val and str(val)[:10] == d:
            return True
    compact = d.replace("-", "")
    return bool(compact) and compact in str(doc.get("order_id") or "")


def _sell_doc_statuses(doc: Dict[str, Any]) -> List[str]:
    """顶层订单状态 + commissions 台账里每条委托状态（去空）。"""
    statuses: List[str] = []
    raw = [doc] + [c for c in (doc.get("commissions") or []) if isinstance(c, dict)]
    for entry in raw:
        st = str(entry.get("status") or "").strip().lower()
        if st:
            statuses.append(st)
    return statuses


def _sell_doc_filled_volume(doc: Dict[str, Any]) -> int:
    """顶层与各委托台账里的最大已成交数量（部分成交也可能是回款来源）。"""
    filled = 0
    raw = [doc] + [c for c in (doc.get("commissions") or []) if isinstance(c, dict)]
    for entry in raw:
        try:
            filled = max(filled, int(entry.get("filled_volume") or 0))
        except (TypeError, ValueError):
            continue
    return filled


def funding_source_state(docs: Optional[List[Dict[str, Any]]], day: str) -> str:
    """判定当日卖单是否还可能给推迟买单回款。

    返回 live / filled / dead / none：
    - live：有在途/不确定卖单（含部分成交、撤单在途/撤单失败、提交中/提交结果未知），
      可能回款，继续等现金；
    - filled：已有成交卖单（含部分成交后撤单/拒单）但实时现金没刷新（回报/清算延迟），
      再等等；
    - dead：当日卖单全部拒单/撤单/失败且无任何成交 → 回款不会再来，继续补发是空转；
    - none：当日没有卖单记录（或状态无法判断），保持原有等待逻辑。
    """
    live = filled = dead = False
    for doc in docs or []:
        if not isinstance(doc, dict):
            continue
        direction = str(doc.get("direction") or doc.get("side") or "").strip().lower()
        if direction != "sell":
            continue
        if not _doc_belongs_to_day(doc, day):
            continue
        statuses = _sell_doc_statuses(doc)
        active = [st for st in statuses if st not in _SELL_NEUTRAL_STATUSES]
        if not active:
            continue
        if any(st in _SELL_LIVE_STATUSES for st in active):
            live = True
            continue
        if _sell_doc_filled_volume(doc) > 0 or any(
            st in _SELL_FILLED_STATUSES for st in active
        ):
            filled = True
        elif all(st in _SELL_DEAD_STATUSES for st in active):
            dead = True
    if live:
        return "live"
    if filled:
        return "filled"
    if dead:
        return "dead"
    return "none"


def is_morning_rebalance_order_id(order_id: Any, day: str) -> bool:
    """是否为当天早盘调仓业务单（非盘中/午盘/盘尾任务）。"""
    oid = str(order_id or "").strip()
    if not oid or any(oid.startswith(p) for p in _OTHER_TASK_PREFIXES):
        return False
    prefix = str(day).replace("-", "") + "-"
    if not oid.startswith(prefix):
        return False
    if "_B" in oid:
        return False
    return True


def _is_buy_doc(doc: Dict[str, Any]) -> bool:
    direction = str(doc.get("direction") or "").strip().lower()
    if direction == "buy":
        return True
    oid = str(doc.get("order_id") or "")
    return oid.endswith("-B")


def order_from_mongo_doc(doc: Dict[str, Any]):
    from zstock.common.entity.order_entity import Order

    direction = "buy" if _is_buy_doc(doc) else str(doc.get("direction") or "buy")
    o = Order(
        order_id=str(doc["order_id"]),
        stock_code=str(doc.get("stock_code") or ""),
        direction=direction,
        volume=int(doc.get("volume") or 0),
        price_type=str(doc.get("price_type") or "limit"),
        price=doc.get("price"),
    )
    return o


_REISSUABLE_BUY_STATUSES = frozenset({"created", "cancel_failed", "failed", "error"})


def in_resubmit_window(now: Optional[datetime]) -> bool:
    """是否处于买单补发窗口 09:25~11:30（分钟精度）。"""
    if now is None:
        return False
    minutes = now.hour * 60 + now.minute
    return _RESUBMIT_START_MIN <= minutes < _RESUBMIT_END_MIN


def in_preopen_batch(now: Optional[datetime]) -> bool:
    """是否处于 9:25~9:30 静默期首批预埋窗口（不含 9:30）。"""
    if now is None:
        return False
    minutes = now.hour * 60 + now.minute
    return _PREOPEN_BATCH_START_MIN <= minutes < _PREOPEN_BATCH_END_MIN


def resubmit_window_ended(now: Optional[datetime]) -> bool:
    """补发窗口是否已结束（≥11:30），用于终局告警。"""
    if now is None:
        return False
    return now.hour * 60 + now.minute >= _RESUBMIT_END_MIN


def load_shadow_weights(day: str) -> Dict[str, float]:
    """从当天影子账读 code→weight，供部分现金时按权重从大到小报单。

    影子账缺失/权重异常时返回空 dict，调用方退化为按订单金额排序。
    """
    try:
        from ._base import load_shadow_for_calendar_day

        snapshot, err = load_shadow_for_calendar_day(day)
        if err or not snapshot:
            logger.error("补发买单读影子账权重失败：%s", err)
            return {}
        weights: Dict[str, float] = {}
        for h in snapshot.get("holdings") or []:
            code = str(h.get("code") or "").strip().split(".")[0]
            try:
                weights[code] = float(h.get("weight") or 0.0)
            except (TypeError, ValueError):
                continue
        return weights
    except Exception as e:
        logger.error("补发买单读影子账权重异常：%s", e)
        return {}


def _order_cost(doc: Dict[str, Any]) -> float:
    """订单估算金额（volume × 限价），权重缺失时的退化排序键。"""
    try:
        return int(doc.get("volume") or 0) * float(doc.get("price") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def sort_pending_by_weight(
    pending: List[Dict[str, Any]], weights: Dict[str, float]
) -> List[Dict[str, Any]]:
    """按权重从大到小排序；无权重的标的使用订单金额作为代理键。"""
    def key(doc: Dict[str, Any]):
        code = str(doc.get("stock_code") or "").strip().split(".")[0]
        w = weights.get(code)
        if w is None:
            return (0.0, _order_cost(doc))
        return (1.0, w)

    return sorted(pending, key=key, reverse=True)


def exhausted_hard_failures(doc: Dict[str, Any]) -> bool:
    """硬失败次数是否达上限（只统计无 xt_order_id 的真实硬失败）。

    2026-12-21 修复：补发链路里失败买单状态始终保持 created（没提交成功就
    不会推进到 failed），旧逻辑只认 cancel_failed/failed/error，导致上限永不
    触发、9:30~11:30 每拍无限重试。现在：
    - 只按 last_hard_failure（真硬失败次数）计数，不再把等回款的 deferred 次数
      当硬失败；旧文档没有该字段时，终态失败沿用 deferred_attempts 兼容。
    - created 且已有硬失败累计的订单同样受上限约束。
    """
    if doc.get("xt_order_id") not in (None, "", 0):
        return False
    if doc.get("funding_failed"):
        return True
    st = str(doc.get("status") or "").lower()
    if st == "created":
        try:
            return int(doc.get("last_hard_failure") or 0) >= _MAX_HARD_FAILURES
        except (TypeError, ValueError):
            return False
    if st not in ("cancel_failed", "failed", "error"):
        return False
    raw = doc.get("last_hard_failure")
    if raw is None:
        raw = doc.get("deferred_attempts")
    try:
        return int(raw or 0) >= _MAX_HARD_FAILURES
    except (TypeError, ValueError):
        return False


def list_pending_morning_buy_orders(docs: Optional[List[Dict]], day: str) -> List[Dict[str, Any]]:
    """待补发的早盘买单父单：created，或从未真正进柜台的 cancel_failed/failed（无 xt）。"""
    out: List[Dict[str, Any]] = []
    for doc in docs or []:
        if not isinstance(doc, dict):
            continue
        if doc.get("funding_failed"):
            continue
        st = str(doc.get("status") or "").strip().lower()
        if st not in _REISSUABLE_BUY_STATUSES:
            continue
        if not is_morning_rebalance_order_id(doc.get("order_id"), day):
            continue
        if not _is_buy_doc(doc):
            continue
        xt = doc.get("xt_order_id")
        if st != "created" and xt not in (None, "", 0):
            continue
        out.append(doc)
    return out


async def reset_deferred_buy_for_resubmit(executor: Any, order_id: str) -> bool:
    """补发前把 cancel_failed/failed 父单重置为 created，否则幂等守卫拦死。"""
    oid = str(order_id or "").strip()
    if not oid:
        return False
    try:
        db = executor._db()
    except Exception:
        return False
    from zstock.order_management.orders import ORDER_COLLECTION_NAME

    doc = await db.query_one(ORDER_COLLECTION_NAME, {"order_id": oid})
    if not doc:
        return False
    st = str(doc.get("status") or "").lower()
    if st == "created":
        return True
    if st not in ("cancel_failed", "failed", "error"):
        return False
    await db.update_one(
        ORDER_COLLECTION_NAME,
        {"order_id": oid},
        {
            "$set": {"status": "created", "xt_order_id": None},
            "$unset": {"claimed_at": ""},
        },
    )
    return True


async def _mark_funding_failed(executor: Any, order_id: str, reason: str) -> bool:
    """资金腿（卖单）已失败、买单不会再有回款时，把买单标记 failed 并停止补发。

    补发窗口内每拍都会重试 created 买单；若无在途卖单可回款，继续等现金只是
    空转（例如 2026-12-21 卖单被拒后买单 58 次卡在现金检查）。标记 failed +
    funding_failed 后 list_pending_morning_buy_orders 不再捞它，等资金腿真的
    回款时也不会再补发——由人工处理（告警里列出 order_id）。
    """
    oid = str(order_id or "").strip()
    if not oid:
        return False
    try:
        db = executor._db()
        from zstock.common.utils.common_utils import shanghai_now_iso
        from zstock.order_management.orders import ORDER_COLLECTION_NAME

        doc = await db.query_one(ORDER_COLLECTION_NAME, {"order_id": oid})
        if not doc:
            return False
        try:
            n = int(doc.get("deferred_attempts") or 0) + 1
        except (TypeError, ValueError):
            n = 1
        await db.update_one(
            ORDER_COLLECTION_NAME,
            {"order_id": oid},
            {"$set": {
                "status": "failed",
                "deferred_attempts": n,
                "funding_failed": True,
                "rejection_reason": reason,
                "updated_at": shanghai_now_iso(),
            }},
        )
        return True
    except Exception as e:
        logger.error("标记买单资金腿失败状态异常 %s: %s", oid, e)
        return False


async def _bump_deferred_attempt(executor: Any, order_id: str, *, failed: bool = False) -> None:
    """给未成功补发的买单累计次数。落库失败只记日志。

    2026-12-21 修复（3）：deferred_attempts（等回款/推迟次数）与 last_hard_failure
    （真实硬失败次数）必须各自独立 +1。旧逻辑把 deferred_attempts 的新值直接赋给
    last_hard_failure，等回款推迟过 2 次的买单第一次真硬失败就变成"3 次"触发上限，
    与「只按真实硬失败次数」矛盾。
    """
    oid = str(order_id or "").strip()
    if not oid:
        return
    try:
        db = executor._db()
        from zstock.order_management.orders import ORDER_COLLECTION_NAME

        doc = await db.query_one(ORDER_COLLECTION_NAME, {"order_id": oid})
        if not doc:
            return
        try:
            n = int(doc.get("deferred_attempts") or 0) + 1
        except (TypeError, ValueError):
            n = 1
        update: Dict[str, Any] = {"$set": {"deferred_attempts": n}}
        if failed:
            try:
                hard = int(doc.get("last_hard_failure") or 0) + 1
            except (TypeError, ValueError):
                hard = 1
            update["$set"]["last_hard_failure"] = hard
        await db.update_one(ORDER_COLLECTION_NAME, {"order_id": oid}, update)
    except Exception as e:
        logger.error("累计买单补发次数失败 %s: %s", oid, e)


def _is_hard_failure_text(detail: str) -> bool:
    """失败详情是否为硬失败（拒单/废单/无行情）；等回款推迟返回 False。"""
    text = str(detail or "")
    if not text:
        return False
    if "推迟" in text or "回款" in text or "等待" in text:
        return False
    # 旧口径把现金不足写成"买单未提交：…账户可用现金仅…"——这是资金不足等待，
    # 不是柜台拒单，不能计入硬失败上限。
    if "可用现金" in text and "未提交" in text:
        return False
    return any(k in text for k in ("未提交", "拒绝", "失败", "不足"))


async def _alert_resubmit_issue(content: str) -> None:
    """补发异常告警；发送失败不影响主流程。"""
    try:
        from zstock.monitor_management.alerts import send_alert_async

        await send_alert_async(content)
    except Exception as e:
        logger.error("补发告警发送失败: %s", e)


async def submit_deferred_morning_buys(
    executor: Any, day: str, *, now: Optional[datetime] = None
) -> Dict[str, Any]:
    """补发早盘分支C买单；任何异常收敛为 result，不向外抛。

    窗口 09:25~11:30；窗口外不提交（返回 skipped），由调用方决定是否终局告警。
    窗口内按影子账权重从大到小排序，实时重算限价与现金；失败/推迟累计次数。
    """
    global _hard_failure_alert_day, _unfunded_alert_day

    result: Dict[str, Any] = {
        "status": "error",
        "trade_date": str(day),
        "pending_buys": 0,
        "submitted": 0,
        "reused": 0,
        "deferred": 0,
        "failed": 0,
        "error": None,
        "failure_details": [],
        "order_ids": [],
        "exhausted_order_ids": [],
        "in_window": in_resubmit_window(now) if now is not None else True,
    }
    try:
        docs = await executor.query_all_orders()
    except Exception as e:
        result["error"] = f"读取本地订单失败: {e}"[:240]
        logger.error("早盘推迟买单补发：%s", result["error"])
        log_payload("早盘推迟买单补发", result)
        return result

    all_pending = list_pending_morning_buy_orders(docs, day)
    result["pending_buys"] = len(all_pending)
    result["order_ids"] = [str(d.get("order_id") or "") for d in all_pending]

    # 窗口外不提交，但窗口结束仍 created 的要明确告警（终局兜底）。
    if not result["in_window"]:
        if resubmit_window_ended(now) and all_pending:
            oids = [str(d.get("order_id") or "") for d in all_pending]
            result["status"] = "unresolved"
            result["error"] = f"补发窗口已结束仍有 {len(oids)} 笔买单未成交，需人工处理"
            result["order_ids"] = oids
            logger.error("早盘买单补发终局告警：%s %s", result["error"], oids)
            await _alert_resubmit_issue(
                f"【早盘买单补发未了结】{day} 11:30 后仍有 {len(oids)} 笔 created 买单：{oids}"
            )
        else:
            result["status"] = "skipped"
            result["error"] = "不在 09:25~11:30 补发窗口内"
        log_payload("早盘推迟买单补发", result)
        return result

    if not all_pending:
        result["status"] = "skipped"
        result["error"] = "无 status=created 的早盘买单待补发"
        logger.info("早盘推迟买单补发：%s", result["error"])
        log_payload("早盘推迟买单补发", result)
        return result

    # 硬失败达上限的剔除并告警，不再无限重试。
    exhausted = [d for d in all_pending if exhausted_hard_failures(d)]
    pending = [d for d in all_pending if not exhausted_hard_failures(d)]
    result["exhausted_order_ids"] = [str(d.get("order_id") or "") for d in exhausted]
    if exhausted:
        oids = result["exhausted_order_ids"]
        logger.error("早盘买单硬失败达上限，停止重试：%s", oids)
        if _hard_failure_alert_day != day:
            _hard_failure_alert_day = day
            await _alert_resubmit_issue(
                f"【早盘买单补发硬失败】{day} 有 {len(oids)} 笔重试达 {_MAX_HARD_FAILURES} 次仍失败：{oids}"
            )
    if not pending:
        result["status"] = "unresolved" if exhausted else "skipped"
        result["error"] = "所有待补买单均已硬失败达上限" if exhausted else "无补发候选"
        log_payload("早盘推迟买单补发", result)
        return result

    # 权重从大到小排序（现金只够部分时优先核心标的）。
    weights = load_shadow_weights(day)
    pending = sort_pending_by_weight(pending, weights)
    result["order_ids"] = [str(d.get("order_id") or "") for d in pending]

    for d in pending:
        oid = str(d.get("order_id") or "")
        if str(d.get("status") or "").lower() != "created":
            ok = await reset_deferred_buy_for_resubmit(executor, oid)
            if not ok:
                logger.error("早盘推迟买单补发：无法重置 %s 为 created", oid)

    try:
        orders = [order_from_mongo_doc(d) for d in pending]
        from ._base import execution_strategy_for_shadow_live

        # 补发不追高：买单限价封顶为 min(开盘价, 现价)，实时重算。
        strategy = execution_strategy_for_shadow_live(
            open_auction_mode=False,
            buy_cap_at_open=True,
            cash_shortage_deferred=True,
        )
        report = await strategy.execute_with_strategy(
            orders, executor, strategy="twap_buy"
        )
    except Exception as e:
        result["error"] = f"补发执行失败: {e}"[:240]
        logger.exception("早盘推迟买单补发失败")
        log_payload("早盘推迟买单补发", result)
        return result

    submitted = int(report.get("submitted") or 0)
    reused = int(report.get("reused") or 0)
    deferred = int(report.get("deferred") or 0)
    failed = int(report.get("failed") or 0)
    result["submitted"] = submitted
    result["reused"] = reused
    result["deferred"] = deferred
    result["failed"] = failed
    result["failure_details"] = list(report.get("failure_details") or [])

    # 按 code 汇总本轮结果，给未成功/失败的订单累计次数（供退避与硬失败上限）。
    pending_by_code: Dict[str, Dict[str, Any]] = {}
    for d in pending:
        pending_by_code.setdefault(str(d.get("stock_code") or ""), d)
    failures = [str(x) for x in (result.get("failure_details") or [])]
    funding_state = funding_source_state(docs, day)
    unfunded_ids: List[str] = []
    for code, doc in pending_by_code.items():
        code_details = [p for p in failures if code and code in p]
        if not code_details:
            continue
        # 只有真硬失败（拒单/废单/参数无效等）才记 last_hard_failure；
        # "买单推迟/等待卖单回款/可用现金暂不够"是正常等待，只累计 deferred_attempts。
        is_hard = any(_is_hard_failure_text(p) for p in code_details)
        is_cash_wait = (
            not is_hard
            and any(("推迟" in p) or ("可用现金" in p) for p in code_details)
        )
        oid = str(doc.get("order_id") or "")
        # 资金腿已全部失败（卖单拒单/撤单/失败）→ 回款永远不会来：继续每拍等
        # 现金只会空转，午盘还会把从未提交的单当“未成交委托”去撤单。直接标
        # failed + funding_failed 收口，并给出需人工处理的告警。
        if is_cash_wait and funding_state == "dead":
            reason = (
                "可用现金不足且当日卖单已拒单/失败（无在途卖单回款），"
                "无法补发，已停止重试；需人工处理"
            )
            if await _mark_funding_failed(executor, oid, reason):
                unfunded_ids.append(oid)
        else:
            await _bump_deferred_attempt(executor, oid, failed=is_hard)

    result["unfunded_order_ids"] = unfunded_ids
    if unfunded_ids:
        result["exhausted_order_ids"] = list(dict.fromkeys(
            list(result.get("exhausted_order_ids") or []) + unfunded_ids
        ))
    pending_oids = [str(d.get("order_id") or "") for d in pending]
    all_unfunded = bool(unfunded_ids) and all(
        oid in unfunded_ids for oid in pending_oids
    )
    if all_unfunded:
        result["status"] = "unresolved"
        result["error"] = (
            f"可用现金不足且资金腿已失败（无在途卖单回款），{len(unfunded_ids)} 笔"
            f"买单无法补发并已标记失败，需人工处理：{unfunded_ids}"
        )
        logger.error("早盘买单无回款来源，停止补发并标记失败：%s", unfunded_ids)
        if _unfunded_alert_day != day:
            _unfunded_alert_day = day
            await _alert_resubmit_issue(
                f"【早盘买单无资金补发】{day} 卖单已拒单/失败、无在途回款，"
                f"{len(unfunded_ids)} 笔买单无法补发：{unfunded_ids}，需人工处理"
            )
    elif unfunded_ids:
        result["status"] = "partial" if (submitted or reused) else "error"
        result["error"] = (
            f"补发完成但 {len(unfunded_ids)} 笔买单因资金腿已失败（无回款来源）"
            f"无法补发并已标记失败：{unfunded_ids}"
        )
    elif failed > 0:
        result["status"] = "partial" if (submitted or reused) else "error"
        result["error"] = (
            f"补发完成但有 {failed} 只未成功；新提交 {submitted}、复用 {reused}、"
            f"仍推迟 {deferred}"
        )
    elif deferred > 0:
        result["status"] = "partial"
        result["error"] = f"仍有 {deferred} 笔推迟未提交"
    else:
        result["status"] = "ok"
        result["error"] = None

    logger.info(
        "早盘推迟买单补发 status=%s 待补=%d 新提交=%d 复用=%d 推迟=%d 失败=%d",
        result["status"],
        result["pending_buys"],
        submitted,
        reused,
        deferred,
        failed,
    )
    log_payload("早盘推迟买单补发", result)
    return result
