"""09:30 首拍核对 09:15 早盘委托是否进了券商柜台。

背景：09:15 早盘把委托提交给 QMT 桥后，交易所主机 09:25-09:30 不接收
申报，是否受理取决于券商柜台是否暂存、9:30 再报进去。若柜台没暂存，这批
委托会变成废单。而 09:30~14:00 之间原本没有任何任务检查这件事：盘中任务
只做浮盈保护，14:00 午盘只处理「未成交委托」，根本看不到从未进柜台的委托。

判据：``broker.submit_order`` 下单时在 ``order_remark`` 里塞了
``Order:<order_id>``，券商侧 ``query_stock_orders`` 返回的行带同一个 remark
即视为「已进柜台」（柜台号可能变，remark 不变，见
``broker._resolve_xt_order_id``）。本地订单取 ``orders`` 表里当天
``YYYYMMDD-`` 前缀的早盘单，排除 INTRADAY-/NOON-/TAIL- 等其它任务前缀。

只做核对与告警，不自动补发：同日 order_id 幂等守卫会「跳过重发」，补发
既发不出去也可能与柜台暂存单重复。核对失败不抛异常，绝不拖垮盘中风控。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Set

from ._base import log_payload

logger = logging.getLogger(__name__)

# 首拍窗口：9:30 那一拍做；若桥暂不可用，9:31~9:35 每拍可重试一次。
_CHECK_START_MIN = 9 * 60 + 30
_CHECK_END_MIN = 9 * 60 + 36


def in_check_window(now) -> bool:
    """是否处于「9:30 首拍核对」窗口。"""
    minutes = now.hour * 60 + now.minute
    return _CHECK_START_MIN <= minutes < _CHECK_END_MIN


def should_check_morning_orders(now, *, done_day: str = "") -> bool:
    """当天是否还需要做 9:15 委托进柜台核对（补跑语义）。

    2026-12-21 修复：旧逻辑只在 9:30~9:36 窗口内跑，进程重启/任务停摆错过
    这 6 分钟就整天不再查，卖单未进柜台无人发现。改为：9:30 起当天任何一拍
    只要还没成功核对过（done_day 非当天）就补做一次，完成后由调用方收口。
    """
    day = now.strftime("%Y-%m-%d")
    if done_day == day:
        return False
    return now.hour * 60 + now.minute >= _CHECK_START_MIN


def _morning_order_ids(docs: Optional[List[Dict]], day: str) -> List[str]:
    """当天 9:15 应进柜台的早盘订单号：YYYYMMDD-<code>-<方向>[_B<n>]（保序去重）。

    2026-12-21 修复：现金不足被推迟的买单会以 status=created、无 claimed_at /
    xt_order_id 落库，它本来就没在 9:15 报出，不属于「应进柜台」的委托；
    旧逻辑把它一起算进去，导致 9:30 核对必然误报「委托未进柜台」。
    2026-12-22 修复：推迟买单在 9:25 被标为 failed 后旧判断（只排除 created）
    又会把它算进来。改为按「是否真的提交过桥」判断：从未有 claimed_at 且无
    xt_order_id 的记录一律不算早盘应进柜台委托。
    """
    prefix = str(day).replace("-", "") + "-"
    out: List[str] = []
    for doc in docs or []:
        if not isinstance(doc, dict):
            continue
        oid = str(doc.get("order_id") or "")
        if not oid.startswith(prefix) or oid in out:
            continue
        if not doc.get("claimed_at") and doc.get("xt_order_id") in (None, "", 0):
            continue  # 从未提交到桥（9:15 现金不足推迟 / 补发前失败）的买单
        out.append(oid)
    return out


def _broker_order_refs(rows: Optional[List[Dict]]) -> Set[str]:
    """券商委托列表里属于本系统的业务 order_id 集合。"""
    from zstock.order_management.broker import _extract_order_ref

    refs: Set[str] = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        ref = _extract_order_ref(row.get("order_remark") or row.get("remark"))
        if ref:
            refs.add(ref)
    return refs


async def _query_broker_orders(executor: Any) -> List[Dict]:
    qmt = getattr(executor, "_qmt_util", None)
    if qmt is None or not callable(getattr(qmt, "query_orders", None)):
        raise RuntimeError("执行器缺少 _qmt_util.query_orders，无法核对券商委托")
    return await asyncio.to_thread(qmt.query_orders) or []


async def check_morning_orders_reached_broker(
    executor: Any,
    day: str,
    *,
    retries: int = 3,
    interval_seconds: float = 2.0,
) -> Dict[str, Any]:
    """核对当天 9:15 早盘委托是否出现在券商委托列表里。

    有缺口时最多查 ``retries`` 次、每次间隔 ``interval_seconds``，给柜台
    把 9:15 集合竞价委托转成正式委托留一点时间；最后一次仍缺就如实报 missing。

    返回 dict：status=ok/skipped/error、morning_orders、broker_orders、
    landed、missing、attempts、error。任何异常都收敛成 status=error。
    """
    result: Dict[str, Any] = {
        "status": "error",
        "trade_date": str(day),
        "morning_orders": 0,
        "broker_orders": 0,
        "landed": [],
        "missing": [],
        "attempts": 0,
        "error": None,
    }
    try:
        docs = await executor.query_all_orders()
    except Exception as e:
        result["error"] = f"读取本地订单失败: {e}"[:240]
        logger.error("9:15 委托进柜台核对：%s", result["error"])
        log_payload("9:15 委托进柜台核对", result)
        return result

    morning = _morning_order_ids(docs, day)
    result["morning_orders"] = len(morning)
    if not morning:
        result["status"] = "skipped"
        result["error"] = "当天没有 9:15 早盘订单（夜跑/早盘未跑或订单号非当日前缀）"
        logger.info("9:15 委托进柜台核对：%s", result["error"])
        log_payload("9:15 委托进柜台核对", result)
        return result

    rounds = max(1, int(retries))
    seen: Set[str] = set()
    for attempt in range(1, rounds + 1):
        result["attempts"] = attempt
        try:
            rows = await _query_broker_orders(executor)
        except Exception as e:
            result["error"] = f"查询券商委托失败: {e}"[:240]
            logger.error("9:15 委托进柜台核对：%s", result["error"])
            log_payload("9:15 委托进柜台核对", result)
            return result
        seen = _broker_order_refs(rows)
        result["broker_orders"] = len(rows)
        missing = [oid for oid in morning if oid not in seen]
        if not missing or attempt >= rounds:
            break
        await asyncio.sleep(interval_seconds)

    result["landed"] = [oid for oid in morning if oid in seen]
    result["missing"] = [oid for oid in morning if oid not in seen]
    result["status"] = "error" if result["missing"] else "ok"
    if result["missing"]:
        result["error"] = "委托未进柜台: " + ",".join(result["missing"][:8])
    if result["missing"]:
        logger.error(
            "9:15 委托进柜台核对：早盘 %d 笔，%d 笔已进柜台，%d 笔未在券商委托列表中找到（券商当日委托 %d 笔，查了 %d 次）",
            len(morning), len(result["landed"]), len(result["missing"]),
            result["broker_orders"], result["attempts"],
        )
    else:
        logger.info(
            "9:15 委托进柜台核对：早盘 %d 笔全部已在券商委托列表（券商当日委托 %d 笔，查了 %d 次）",
            len(morning), result["broker_orders"], result["attempts"],
        )
    log_payload("9:15 委托进柜台核对", result)
    return result
