"""QMT 券商适配：HTTP 桥客户端 + 下单执行。"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from contextvars import ContextVar
from typing import Any, Dict, List, Optional
from datetime import datetime, timedelta, timezone

from zstock.common.entity.order_entity import Order
from zstock.common.utils.common_utils import (
    normalize_code,
    shanghai_now_iso,
    to_shanghai_iso,
)
from zstock.common.utils.qmt_util import to_qmt_code
from zstock.data_management.query_service import get_data_query_service

logger = logging.getLogger(__name__)

_ORDERS_COLLECTION = "zstock_orders"

_REMARK_ORDER_RE = re.compile(r"Order:(\S+)")

# 标记"本次 submit_order 是复用了已存在的桥序号、没有新提交委托"。
# 幂等守卫原本在"已有桥序号"时直接返回那个（负数的）队列序号，调用方用
# 真值判断会把它当成一次成功提交，重复触发任务就出现"提交 12 笔"的虚报。
# ContextVar 而非实例属性：多个协程/任务共用同一个 executor 时不会串状态。
_submit_reused: ContextVar[bool] = ContextVar("zstock_submit_reused", default=False)

# 桥返回的负数是入队序号（不是柜台委托号），正常应很快出现在
# query_stock_orders 的 order_remark 里并被换成柜台正号；超过该秒数仍查无此单
# 视为柜台未受理/废单，落 rejected 终态，避免 pending 永久悬挂（模拟盘不接单、
# 实盘被柜台/交易所拒单都走这条）。
_QUEUED_ORDER_TIMEOUT_SECONDS = 60.0


def last_submit_was_reused() -> bool:
    """供调用方（ExecutionStrategy）区分"新提交"与"复用已有委托"。"""
    return _submit_reused.get()


def _extract_order_ref(remark: Any) -> Optional[str]:
    """从我们自己下单时塞的 order_remark="Order:<order_id>" 里取回业务 order_id。"""
    if not remark:
        return None
    m = _REMARK_ORDER_RE.search(str(remark))
    return m.group(1) if m else None


def _first(row: Dict[str, Any], *keys: str, default: Any = None) -> Any:
    """按候选字段名顺序取第一个非 None 的值——QMT 桥的真实字段名没有在本仓库
    文档化过，用多个候选名兜底，而不是赌中一个具体命名。"""
    for k in keys:
        if k in row and row[k] is not None:
            return row[k]
    return default


def infer_batch(order_id: str, now_iso: str = "") -> str:
    """按 order_id 前缀 + 上海时间推断委托批次标签（订单页展开子表用）。

    调用方（早盘/补发/撤挂/风控/避险）目前不传来源，靠业务单号规则识别，
    避免为展示字段去改所有下单入口。
    """
    oid = str(order_id or "")
    if "_B" in oid:
        return "TWAP 子单"
    if oid.startswith("NOON-"):
        return "午盘撤挂重挂"
    if oid.startswith("INTRADAY-"):
        return "盘中风控卖出"
    if oid.startswith("TAIL-"):
        return "盘尾避险"
    if oid.startswith("MANUAL-"):
        return "手动报价"
    if re.match(r"^\d{8}-", oid):
        try:
            hh, mm = str(now_iso)[11:16].split(":")
            minutes = int(hh) * 60 + int(mm)
        except (ValueError, TypeError):
            return "早盘调仓"
        if minutes < 9 * 60 + 25:
            return "9:15 集合竞价"
        if minutes < 9 * 60 + 30:
            return "9:25 首批预埋"
        return "9:30 批次续补"
    return "其它"


def _commission_index(doc: Dict[str, Any], xt_order_id: Any):
    """按 xt_order_id 在 commissions 台账里定位委托，返回 (index, commission)。

    倒序扫描：桥入队队列号是负数（-1、-2…），同一父订单重提时可能重复出现，
    最新的一条才是当前活跃委托，不能被更早的历史委托抢占匹配。
    """
    if xt_order_id in (None, "", 0):
        return None, None
    commissions = doc.get("commissions") or []
    for i in range(len(commissions) - 1, -1, -1):
        comm = commissions[i]
        try:
            if int(comm.get("xt_order_id")) == int(xt_order_id):
                return i, comm
        except (TypeError, ValueError):
            continue
    return None, None


def _new_commission_entry(
    order: "Order",
    xt_order_id: Any,
    broker_code: str,
    submit_iso: str,
    seq: int,
) -> Dict[str, Any]:
    """构造一笔委托台账记录。

    QMT 桥的 order_id 负数（含 -1）也代表「已经发出去过一次委托」，
    必须照常落台账，否则订单页「委托台账」会漏掉被拒/未进柜台的委托。
    成功与否由后续回报或超时核对推进状态，不能在建台账时先过滤。
    """
    return {
        "commission_id": f"{order.order_id}#{seq:02d}",
        "xt_order_id": xt_order_id,
        "broker_code": broker_code,
        "direction": order.direction,
        "volume": order.volume,
        "price": order.price,
        "price_type": getattr(order, "price_type", "limit"),
        "status": "pending",
        "submitted_at": submit_iso,
        "batch": infer_batch(order.order_id, submit_iso),
        "source": getattr(order, "source", "") or "",
        "fills": [],
    }


def _all_trade_ids(doc: Dict[str, Any]) -> set:
    """顶层 fills 与各委托内 fills 的全部成交 id，用于跨委托幂等去重。"""
    ids: set = set()
    for f in doc.get("fills") or []:
        if f.get("broker_trade_id"):
            ids.add(str(f.get("broker_trade_id")))
    for comm in doc.get("commissions") or []:
        for f in comm.get("fills") or []:
            if f.get("broker_trade_id"):
                ids.add(str(f.get("broker_trade_id")))
    return ids


def _all_fills(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    """顶层 fills 为主；历史文档没有顶层 fills 时从各委托合并并去重。"""
    fills = [dict(f) for f in (doc.get("fills") or [])]
    if fills:
        return fills
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for comm in doc.get("commissions") or []:
        for f in comm.get("fills") or []:
            key = str(f.get("broker_trade_id") or "")
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            out.append({**f, "commission_id": comm.get("commission_id")})
    return out


# xtquant 标准订单状态码（xtquant.xtconstant）。2026-12-09 直接读过真实桥脚本
# （D:\GJZQqmt\1-脚本\HTTP桥_API.py，不在本仓库，靠用户贴路径读的）：它的
# `_map_order` 把 `order_status` 原样取自 QMT 原生订单对象的 `m_nOrderStatus`，
# 桥自己不做任何二次翻译，所以这张表对不对，就是这张表和 xtquant 真实枚举值
# 对不对——但当时账上没有挂单，没能拿到一笔真实 pending 单核实具体数值。
# 接模拟盘后第一笔真实订单务必核对日志里 poll_broker_reports 有没有打
# "未知订单状态"的警告——打了就说明这张表要按真实返回值改，不能想当然信它。
_XTQUANT_STATUS_CODE: Dict[int, str] = {
    48: "accepted",   # 未报
    49: "accepted",   # 待报
    50: "accepted",   # 已报
    51: "accepted",   # 已报待撤：真正的撤单结果由我们自己 cancel_order 落的
                        # pending_cancel 状态占着（见 on_order_status 的保护），
                        # 这里不覆盖，等终态（cancelled/filled）来了再推进。
    52: "partial",    # 部成待撤
    53: "cancelled",  # 部撤：剩余部分撤单，已成交部分由 on_trade 记录
    54: "cancelled",  # 已撤
    55: "partial",    # 部成
    56: "filled",     # 已成
    57: "rejected",   # 废单
}
_STATUS_STRING_ALIASES: Dict[str, str] = {
    "未报": "accepted", "待报": "accepted", "已报": "accepted", "已报待撤": "accepted",
    "部成待撤": "partial", "部撤": "cancelled", "已撤": "cancelled", "部成": "partial",
    "已成": "filled", "废单": "rejected",
    "accepted": "accepted", "reported": "accepted", "partial": "partial",
    "partial_filled": "partial", "filled": "filled", "traded": "filled",
    "cancelled": "cancelled", "canceled": "cancelled", "rejected": "rejected",
}


def _map_order_status(raw: Any) -> Optional[str]:
    """桥返回的原始订单状态 → on_order_status 认识的字符串。

    拿不准的状态码/字符串返回 None，调用方只记警告并跳过——绝不能把一个
    没见过的状态猜成某个已知终态（比如猜成 filled），那样会污染账本。
    """
    if raw is None:
        return None
    try:
        code = int(raw)
    except (TypeError, ValueError):
        code = None
    if code is not None and code in _XTQUANT_STATUS_CODE:
        return _XTQUANT_STATUS_CODE[code]
    text = str(raw).strip()
    return _STATUS_STRING_ALIASES.get(text) or _STATUS_STRING_ALIASES.get(text.lower())


def _quote_date_is_stale(tick_time) -> bool:
    """行情时间不是"上海今天"就视为陈旧，拒绝按这个报价下单。

    2026-12-09 对着真实桥核实过，`tick_time` 实际可能是两种形态：
      - epoch 毫秒整数，如 1796799349000（桥 get_full_tick 的 "time" 字段，
        `get_realtime_quote` 现在优先传这个）
      - "YYYYMMDD HH:MM:SS" 这类人类可读字符串（"timetag" 字段，"time" 拿不到
        时的备选）
    之前只按"从字符串里抠数字、当 YYYYMMDDHHMMSS 解析"处理，套在 13 位的毫秒
    时间戳上会把前两位数字（如 "17"）当成世纪前缀，永远通不过
    `startswith(("19","20"))`，导致这项检查对真实桥数据完全不生效（已用真实
    账户数据证实）。这里先按数值量级识别 epoch 毫秒，不是才退回原来的字符串
    解析，两种格式都要认。
    """
    if tick_time is None or tick_time == "":
        return False
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo("Asia/Shanghai")
    except Exception:
        return False
    today = datetime.now(tz).strftime("%Y%m%d")

    numeric: Optional[float] = None
    if isinstance(tick_time, (int, float)):
        numeric = float(tick_time)
    elif isinstance(tick_time, str) and tick_time.strip().isdigit():
        numeric = float(tick_time.strip())
    if numeric is not None and numeric >= 1e12:  # 13 位量级才是毫秒戳，别把 8 位日期数字也当毫秒
        try:
            day = datetime.fromtimestamp(numeric / 1000.0, tz=tz).strftime("%Y%m%d")
        except (OverflowError, OSError, ValueError):
            return False
        return day != today

    digits = "".join(ch for ch in str(tick_time or "") if ch.isdigit())
    if len(digits) < 12:
        return False
    day = digits[:8]
    if not day.startswith(("19", "20")):
        return False
    try:
        month = int(day[4:6])
        dom = int(day[6:8])
    except ValueError:
        return False
    if not (1 <= month <= 12 and 1 <= dom <= 31):
        return False
    return day != today


class QMTConnectionError(ConnectionError):
    """HTTP 桥不可用。"""


class QMTClientFactory:
    """创建已连接的 QMT 桥客户端。连不上就抛错。"""

    @staticmethod
    def create() -> Any:
        last_error: str | None = None
        try:
            from zstock.common.utils.qmt_util import QMTUtil

            client = QMTUtil()
            if client.connect():
                logger.info("已连接 QMT 桥")
                return client
            last_error = "QMTUtil.connect() 返回 False"
        except Exception as e:
            last_error = str(e)
        raise QMTConnectionError(f"QMT 桥不可用（{last_error}）")


class XtQuantExecutor:
    """XtQuant 执行器：提交/查询/撤单，代码统一转为 QMT 格式。"""

    def __init__(self, qmt_util=None):
        self._db_service = None

        if qmt_util is None:
            qmt_util = QMTClientFactory.create()

        self._qmt_util = qmt_util
        logger.info("XtQuantExecutor 初始化完成")

    def _db(self):
        if self._db_service is None:
            self._db_service = get_data_query_service()
        return self._db_service

    @staticmethod
    def _to_broker_code(stock_code: str) -> str:
        """6 位或任意格式 → QMT 代码（如 600000.SH）。"""
        return to_qmt_code(normalize_code(stock_code))

    def _ensure_limit_price(self, order: Order, broker_code: str) -> None:
        """所有申报都用限价。缺价时用最新价；价格裁剪到涨跌停区间。

        实盘风控（09:25 早盘 / 盘中 / 14:00 午盘 / 14:56 盘尾 / 控制台下单共用）：
        跌停不买（买）、涨停不卖（卖）。封板时拒绝申报并在 limit_blocks 留痕。
        """
        from zstock.common.utils.common_utils import clamp_price_to_limits

        order.price_type = "limit"
        quote: Dict = {}
        try:
            quotes = self._qmt_util.get_realtime_quote([broker_code]) or {}
            quote = quotes.get(broker_code) or {}
        except Exception as e:
            logger.error("❌ 获取 %s 行情失败: %s", broker_code, e)
        if _quote_date_is_stale(quote.get("time")):
            logger.error("❌ %s 行情时间 %s 不是今天，拒绝按这个价格下单", broker_code, quote.get("time"))
            order.price = None
            return
        if order.direction == "buy":
            from zstock.common.utils.common_utils import quote_at_limit_down_for_buy

            if quote_at_limit_down_for_buy(broker_code, quote):
                open_px = quote.get("open")
                last_px = quote.get("lastPrice")
                logger.error(
                    "❌ %s 开盘/现价在跌停（open=%s last=%s low=%s），拒绝买入",
                    broker_code,
                    open_px,
                    last_px,
                    quote.get("lowLimit"),
                )
                try:
                    from web.backend.limit_order_audit import record_limit_block

                    pure = normalize_code(order.stock_code or broker_code.split(".")[0])
                    record_limit_block(
                        code=pure,
                        side="buy",
                        reason="跌停不买",
                        extra={
                            "open": open_px,
                            "last": last_px,
                            "lowLimit": quote.get("lowLimit"),
                            "order_id": order.order_id,
                        },
                    )
                except Exception:
                    logger.debug("LIMIT_BLOCK 落盘失败", exc_info=True)
                order.price = None
                return
        elif order.direction == "sell":
            from zstock.common.utils.common_utils import quote_at_limit_up_for_sell

            if quote_at_limit_up_for_sell(broker_code, quote):
                open_px = quote.get("open")
                last_px = quote.get("lastPrice")
                logger.error(
                    "❌ %s 开盘/现价在涨停（open=%s last=%s high=%s），拒绝卖出",
                    broker_code,
                    open_px,
                    last_px,
                    quote.get("highLimit"),
                )
                try:
                    from web.backend.limit_order_audit import record_limit_block

                    pure = normalize_code(order.stock_code or broker_code.split(".")[0])
                    record_limit_block(
                        code=pure,
                        side="sell",
                        reason="涨停不卖",
                        extra={
                            "open": open_px,
                            "last": last_px,
                            "highLimit": quote.get("highLimit"),
                            "order_id": order.order_id,
                        },
                    )
                except Exception:
                    logger.debug("LIMIT_BLOCK 落盘失败", exc_info=True)
                order.price = None
                return
        try:
            last = float(quote.get("lastPrice") or 0.0)
        except (TypeError, ValueError):
            last = 0.0
        try:
            px = float(order.price) if order.price is not None else 0.0
        except (TypeError, ValueError):
            px = 0.0
        if px <= 0 and last > 0:
            order.price = last
            px = last
        try:
            high = float(quote.get("highLimit") or 0.0)
            low = float(quote.get("lowLimit") or 0.0)
        except (TypeError, ValueError):
            high = low = 0.0
        if px <= 0:
            order.price = None
            return
        clamped = clamp_price_to_limits(px, high_limit=high, low_limit=low)
        if not math.isfinite(clamped) or clamped <= 0:
            order.price = None
            return
        if high > 0 and px > high + 1e-6:
            logger.error(
                "⚠️ %s 买单价 %.3f 超涨停 %.3f，已裁剪", broker_code, px, high
            )
        if low > 0 and px < low - 1e-6:
            logger.error(
                "⚠️ %s 卖单价 %.3f 低于跌停 %.3f，已裁剪", broker_code, px, low
            )
        order.price = clamped

    # 允许推进为终态/流转态的状态图（防止 broker 回报把 filled 打回 pending）
    _TERMINAL_STATUSES = frozenset({"filled", "cancelled", "rejected"})

    # 处于这些状态的订单不能被重新抢占提交：已经在路上/已经进过桥/已终态。
    _CLAIMED_STATUSES = frozenset(
        {
            "submitting",
            "pending",
            "partial_filled",
            "filled",
            "cancelled",
            "rejected",
            "pending_cancel",
            # 2026-12-14 修复：撤单调用失败时订单会落到 cancel_failed，但券商
            # 侧那笔活委托仍然在场（非终态），之前它不在本集合里，重跑的下单
            # 会重新抢占并再次提交——旧单没撤掉、新单又发一笔，仓位翻倍/超卖。
            "cancel_failed",
        }
    )

    async def submit_order(self, order: Order) -> Optional[int]:
        """提交订单到券商，并将订单记录写入 MongoDB。

        幂等性守卫：先原子抢占把状态切到 "submitting"（配合 zstock_orders.order_id
        的唯一索引），只有抢占成功的那次调用才会真正去调 broker；没抢到就直接
        复用已有记录。这堵住了"先查后写"之间的竞态窗口——两次并发调用（调度与
        手动触发撞车、TWAP 重试等）不可能都认为自己可以下单。
        抢占成功后若没能走到"提交成功"（价格无效/未知方向/broker 拒绝/异常），
        finally 里会把状态释放回 created，否则这个 order_id 会卡在 submitting
        永远无法重试。
        """
        now_iso = shanghai_now_iso()
        # 每次调用都重设：同一协程内连续提交不会继承上一次的"复用"标记。
        _submit_reused.set(False)
        claim_filter = {
            "order_id": order.order_id,
            "status": {"$nin": list(self._CLAIMED_STATUSES)},
        }
        try:
            claimed = await self._db().update_one(
                _ORDERS_COLLECTION,
                claim_filter,
                {"$set": {"status": "submitting", "claimed_at": now_iso}},
                upsert=True,
            )
        except Exception as e:
            # 并发抢占冲突（撞唯一索引）或其它写入异常，都当"没抢到"处理，
            # 不能把这类异常当成"提交异常"直接吞掉返回 None——那样会掩盖
            # 真实的并发冲突信号。
            msg = str(e)
            if "duplicate key" in msg.lower() or "E11000" in msg:
                logger.info(
                    "订单 %s 当日记录已存在（幂等复用），按已被占用处理",
                    order.order_id,
                )
            else:
                logger.error(
                    "⚠️ 抢占订单 %s 失败，按已被占用处理: %s", order.order_id, e
                )
            claimed = 0

        if not claimed:
            existing = await self._db().query_one(
                _ORDERS_COLLECTION, {"order_id": order.order_id}
            )
            if existing:
                xt_id = existing.get("xt_order_id")
                existing_status = existing.get("status")
                if existing_status in ("pending_cancel", "cancel_failed"):
                    logger.error(
                        "订单 %s 状态为 %s，不可复用为有效委托",
                        order.order_id,
                        existing_status,
                    )
                    _submit_reused.set(False)
                    return None
                if existing_status in ("rejected", "cancelled"):
                    # 2026-12-22 修复：终态 rejected/cancelled 的旧记录（尤其桥队列号
                    # 超时被判 rejected 的 -1）不能当成「复用成功」返回 xt_order_id，
                    # 否则上层会把失败当成功、置当天守卫不再重试，还可能误报复盘。
                    logger.error(
                        "⚠️ 订单 %s 已是终态 %s（桥序号 %s），不再重发也不视为成功复用",
                        order.order_id, existing_status, xt_id,
                    )
                    _submit_reused.set(False)
                    return None
                if xt_id not in (None, "", 0):
                    logger.error(
                        "⚠️ 订单 %s 已有桥序号 %s (status=%s)，跳过重发",
                        order.order_id, xt_id, existing_status,
                    )
                    _submit_reused.set(True)
                    return int(xt_id)
                logger.error(
                    "⚠️ 订单 %s 正被另一次调用处理或已终态 (status=%s)，跳过重发",
                    order.order_id, existing_status,
                )
                _submit_reused.set(True)
            else:
                logger.error("❌ 抢占订单 %s 失败且查不到记录，放弃本次提交", order.order_id)
            return None

        succeeded_xt_id: Optional[int] = None
        commission_snapshot: Optional[List[Dict[str, Any]]] = None
        pre_commission_id: Optional[str] = None
        broker_code = ""
        try:
            broker_code = self._to_broker_code(order.stock_code)
            self._ensure_limit_price(order, broker_code)
            if order.price is None or float(order.price) <= 0:
                logger.error("❌ %s 没有有效限价，拒绝提交", order.order_id)
                try:
                    from web.backend.limit_order_audit import record_limit_block

                    record_limit_block(
                        code=normalize_code(order.stock_code),
                        side=str(order.direction or ""),
                        reason="无有效限价",
                        extra={"order_id": order.order_id},
                    )
                except Exception:
                    logger.debug("LIMIT_BLOCK 落盘失败", exc_info=True)
                return None
            if order.direction not in ("buy", "sell"):
                logger.error(f"❌ 未知的交易方向: {order.direction}")
                return None
            logger.info(
                f"📤 提交订单: {order.order_id} {broker_code} "
                f"{order.direction} x{order.volume}"
            )

            # 写前台账（2026-12-21）：只要调用 QMT 桥，就先把这条委托以
            # status=submitting 落库，再发单。这样即使桥调用中途进程退出、落库
            # 抛异常，或者稍后补写失败，「这次委托已经发出去过」在库里也有凭证；
            # 桥受理后把同一条记录推进为 pending + xt_order_id，桥明确拒收
            # （返回 0/None）再撤回预登记。每笔新提交都追加一条（commission_id
            # 序号区分），不再按 xt_order_id 去重——队列负号（-1 等）在重提时
            # 可能重复，按它去重会把真实发生的委托漏记。
            pre_iso = shanghai_now_iso()
            prev = await self._db().query_one(
                _ORDERS_COLLECTION, {"order_id": order.order_id}
            ) or {}
            commissions = [dict(c) for c in (prev.get("commissions") or [])]
            entry = _new_commission_entry(
                order, None, broker_code, pre_iso, len(commissions) + 1,
            )
            entry["status"] = "submitting"
            commissions.append(entry)
            commission_snapshot = commissions
            pre_commission_id = entry["commission_id"]
            # 预登记写库失败就不发单：记不下来宁可不报，避免出现「已提交但库里
            # 查不到」的幽灵委托。
            await self._db().update_one(
                _ORDERS_COLLECTION,
                {"order_id": order.order_id},
                {
                    "$set": {
                        "stock_code": normalize_code(order.stock_code),
                        "broker_code": broker_code,
                        "direction": order.direction,
                        "volume": order.volume,
                        "price": order.price,
                        "updated_at": pre_iso,
                        "created_at": prev.get("created_at") or pre_iso,
                        "commissions": commissions,
                    }
                },
                upsert=True,
            )

            if order.direction == "buy":
                xt_order_id = self._buy(order, broker_code)
            else:
                xt_order_id = self._qmt_util.sell(
                    code=broker_code,
                    volume=order.volume,
                    price=order.price,
                    remark=f"Order:{order.order_id}",
                )

            # 桥入队成功时 order_id 为负的队列序号；正数是柜台号。0 / None 才是失败。
            queued_id = None
            if xt_order_id is not None:
                try:
                    queued_id = int(xt_order_id)
                except (TypeError, ValueError):
                    queued_id = None
            if queued_id not in (None, 0):
                xt_order_id = queued_id
                # 2026-12-14 修复：桥已经受理（拿到了 xt_order_id），从这里开始
                # 这笔委托在券商侧就是真实存在的。必须先置 succeeded_xt_id，
                # 再做落库——否则下面 update_one 一旦抛异常，finally 会把状态
                # 退回 created 并丢掉 xt_order_id，下一轮同 order_id 会被重新
                # 抢占并再次提交，同一笔目标仓在券商下两次。
                succeeded_xt_id = xt_order_id
                # 与 OrderGenerator.persist_orders 共享同一 zstock_orders 集合，
                # 按 order_id 幂等——这里必须用 upsert 而不是 insert_one：
                # 1) generator 侧可能已经把该 order_id 写为 status="created"，
                #    再 insert_one 会 DuplicateKey；
                # 2) 抢占步骤已经把这条记录建好/占住了，这里只是把它推进到 pending。
                submit_iso = shanghai_now_iso()
                # 预登记的那条委托推进为已受理：补上 xt_order_id 与提交时间。
                for comm in commissions:
                    if comm.get("commission_id") == pre_commission_id:
                        comm["xt_order_id"] = xt_order_id
                        comm["status"] = "pending"
                        comm["submitted_at"] = submit_iso
                        break
                commission_snapshot = commissions
                await self._db().update_one(
                    _ORDERS_COLLECTION,
                    {"order_id": order.order_id},
                    {
                        "$set": {
                            "xt_order_id": xt_order_id,
                            "stock_code": normalize_code(order.stock_code),
                            "broker_code": broker_code,
                            "direction": order.direction,
                            "volume": order.volume,
                            "price": order.price,
                            "status": "pending",
                            "submitted_at": submit_iso,
                            "updated_at": submit_iso,
                            "commissions": commissions,
                            # 抢占步骤 upsert 出来的文档没有订单实体字段；
                            # 这里补齐（不覆盖已有值），否则订单列表拿不到
                            # 订单生成时间 / 成交数量 / 成交明细。
                            "created_at": prev.get("created_at") or submit_iso,
                            "filled_volume": prev.get("filled_volume") or 0,
                        },
                        # created_at 只能由 $set 写入一次（重提保留原值、首次为
                        # submit_iso）。2026-12-22 修复：此前这里同时放进 $setOnInsert，
                        # MongoDB 会报 "Updating the path 'created_at' would create a
                        # conflict"，导致桥已受理的委托提交被判失败。
                        "$setOnInsert": {
                            "order_id": order.order_id,
                            # 成交台账只在新建时初始化，绝不能用 $set 覆盖：
                            # 补发重提与回报轮询可能交错，覆盖会丢真实成交。
                            "fills": [],
                        },
                    },
                    upsert=True,
                )
                logger.info(f"✅ 订单提交成功: xt_order_id={xt_order_id}")
                succeeded_xt_id = xt_order_id
                return xt_order_id

            # 桥明确拒收（返回 0 / None / 非数字）：这次没有真正提交到券商，
            # 撤回预登记记录，订单由 finally 退回 created 等待下次重试。
            logger.error(f"❌ 订单提交失败: {order.order_id}")
            try:
                kept = [
                    c for c in commissions
                    if c.get("commission_id") != pre_commission_id
                ]
                commission_snapshot = kept
                await self._db().update_one(
                    _ORDERS_COLLECTION,
                    {"order_id": order.order_id},
                    {"$set": {"commissions": kept, "updated_at": shanghai_now_iso()}},
                )
            except Exception:
                logger.exception("撤回订单 %s 预登记委托记录失败", order.order_id)
            return None

        except Exception as e:
            logger.error(f"❌ 提交订单异常: {e}")
            if succeeded_xt_id is not None:
                # 桥已受理、但落库失败：尽最大努力把 xt_order_id 补写进去，
                # 让这笔真实委托在库里留下凭证；补写也失败时保持 submitting
                # （不可被重新抢占），宁可人工核对也不能重复下单。
                try:
                    fallback_iso = shanghai_now_iso()
                    if commission_snapshot is None:
                        # 主落库异常发生在预登记之前：兜底把这条委托追加到已有
                        # commissions 末尾（不能只写一条覆盖历史委托台账）。
                        latest = await self._db().query_one(
                            _ORDERS_COLLECTION, {"order_id": order.order_id}
                        ) or {}
                        kept = [dict(c) for c in (latest.get("commissions") or [])]
                        kept.append(_new_commission_entry(
                            order, succeeded_xt_id,
                            broker_code or self._to_broker_code(order.stock_code),
                            fallback_iso, len(kept) + 1,
                        ))
                        commission_snapshot = kept
                    await self._db().update_one(
                        _ORDERS_COLLECTION,
                        {"order_id": order.order_id},
                        {
                            "$set": {
                                "xt_order_id": succeeded_xt_id,
                                "status": "pending",
                                "submitted_at": fallback_iso,
                                "updated_at": fallback_iso,
                                "commissions": commission_snapshot,
                            }
                        },
                    )
                except Exception:
                    logger.critical(
                        "订单 %s 已被桥受理(broker id=%s)但落库失败，保持 submitting 状态待人工核对",
                        order.order_id,
                        succeeded_xt_id,
                    )
            elif pre_commission_id:
                # 桥调用抛异常（HTTP 超时/断连等）：委托可能已经发出去了，结果
                # 未知。预登记的记录必须留在台账并标 submit_unknown，不能悄悄
                # 丢掉；订单退回 created 后若下次重试会追加新的 commission，
                # 旧的这条仍可在订单页委托台账里核对。
                try:
                    for comm in (commission_snapshot or []):
                        if comm.get("commission_id") == pre_commission_id:
                            comm["status"] = "submit_unknown"
                            comm["rejection_reason"] = (
                                f"QMT 桥调用异常，提交结果未知：{str(e)[:200]}"
                            )
                            break
                    await self._db().update_one(
                        _ORDERS_COLLECTION,
                        {"order_id": order.order_id},
                        {
                            "$set": {
                                "commissions": commission_snapshot,
                                "updated_at": shanghai_now_iso(),
                            }
                        },
                    )
                except Exception:
                    logger.exception(
                        "标记订单 %s 预登记委托为提交结果未知失败", order.order_id
                    )
            return None
        finally:
            if succeeded_xt_id is None:
                try:
                    await self._db().update_one(
                        _ORDERS_COLLECTION,
                        {"order_id": order.order_id, "status": "submitting"},
                        {"$set": {"status": "created", "updated_at": shanghai_now_iso()}},
                    )
                except Exception:
                    logger.exception("释放订单 %s 的 submitting 占位失败", order.order_id)

    def _buy(self, order: Order, broker_code: str) -> Optional[int]:
        """按股数下单；qmt_util.buy 支持 volume 参数时优先使用。"""
        price = order.price
        if price is None:
            try:
                quote = self._qmt_util.get_realtime_quote([broker_code]) or {}
                tick = quote.get(broker_code, {})
                price = float(tick.get("lastPrice", 0.0) or 0.0)
            except Exception as e:
                logger.error(f"❌ 获取 {broker_code} 实时行情失败: {e}")

        if not price or price <= 0:
            logger.error(f"❌ {broker_code} 无法取得有效价格，跳过买入")
            return None

        buy_fn = self._qmt_util.buy
        if self._accepts_volume(buy_fn):
            return buy_fn(
                code=broker_code,
                amount=order.volume * price,
                price=price,
                remark=f"Order:{order.order_id}",
                volume=order.volume,
            )

        return buy_fn(
            code=broker_code,
            amount=order.volume * price,
            price=price,
            remark=f"Order:{order.order_id}",
        )

    async def query_order(self, order_id: str) -> Optional[Dict]:
        doc = await self._db().query_one(
            _ORDERS_COLLECTION, {"order_id": order_id}
        )
        if not doc:
            logger.error(f"❌ 订单不存在: {order_id}")
        return doc

    async def query_all_orders(self, status: Optional[str] = None) -> List[Dict]:
        query = {"status": status} if status else {}
        return await self._db().query(_ORDERS_COLLECTION, query)

    async def cancel_order(self, order_id: str) -> bool:
        """请求撤单（不立即改 status=cancelled）。

        真实 QMT 的撤单是**异步且可能失败**的：
          - 涨跌停锁死时不可撤
          - 集合竞价 09:20-09:25 段不可撤
          - 已成交/部分成交后剩余部分不可撤（需拆分）

        因此这里只做两件事：
          1) 把 broker 侧的 cancel 请求发出去
          2) 把 DB 状态置为 "pending_cancel"（"已请求撤单，等 broker 回执"）

        真正把状态推进到 "cancelled" 必须由 broker 回报驱动
        （见 on_order_status 回调）。原实现直接标 cancelled 会造成
        DB=cancelled 但券商侧仍在成交的账本发散事故。
        """
        logger.info(f"🚫 撤单请求: {order_id}")

        doc = await self._db().query_one(
            _ORDERS_COLLECTION, {"order_id": order_id}
        )
        if not doc:
            logger.error(f"❌ 订单不存在: {order_id}")
            return False

        # 已终态订单不再重复撤单
        if doc.get("status") in self._TERMINAL_STATUSES:
            logger.error(
                "订单 %s 已终态 (%s)，忽略撤单请求", order_id, doc.get("status")
            )
            return False

        xt_order_id = doc.get("xt_order_id")
        # created 且没有 xt_order_id：从未提交到券商（如现金不足被推迟的买单），
        # 券商侧没有委托可撤，也没有"撤单失败"可言；本地直接作废为 cancelled。
        if not xt_order_id and str(doc.get("status") or "").lower() == "created":
            note = doc.get("rejection_reason") or "订单未提交到券商（created 无委托号），本地撤销，无需券商撤单"
            await self._db().update_one(
                _ORDERS_COLLECTION,
                {"order_id": order_id},
                {"$set": {
                    "status": "cancelled",
                    "rejection_reason": note,
                    "updated_at": shanghai_now_iso(),
                }},
            )
            logger.info(
                "订单 %s 从未提交到券商（created 无 xt_order_id），本地标记 cancelled，不发券商撤单",
                order_id,
            )
            return True
        cancel_ok = False
        if xt_order_id:
            try:
                # cancel_order 底层可能返回 None / bool / int，各家 QMT 略有不同
                ret = self._qmt_util.cancel_order(xt_order_id)
                # 只要没有异常，就认为撤单请求已发到 broker，具体成败等回报
                cancel_ok = ret is not False
            except Exception as e:
                logger.error(f"❌ broker 撤单调用异常 {order_id}: {e}")
                cancel_ok = False

        # 只标 pending_cancel，等 on_order_status 回调把状态推到 cancelled/filled/partial
        # 同时把撤单在途状态落到"被撤的那笔委托"台账上，而不是只改顶层。
        commissions = [dict(c) for c in (doc.get("commissions") or [])]
        idx, _ = _commission_index(doc, xt_order_id)
        if idx is not None:
            commissions[idx]["status"] = "pending_cancel" if cancel_ok else "cancel_failed"
        await self._db().update_one(
            _ORDERS_COLLECTION,
            {"order_id": order_id},
            {
                "$set": {
                    "status": "pending_cancel" if cancel_ok else "cancel_failed",
                    "updated_at": shanghai_now_iso(),
                    "commissions": commissions,
                },
            },
        )
        logger.info(
            "撤单请求已发送: %s (broker_ret_ok=%s)，最终状态等 broker 回执",
            order_id, cancel_ok,
        )
        return cancel_ok

    # ============ 订单状态机推进 ============
    # 以下两个方法是 broker 回报的接入点。真正的 XtQuantTrader 支持注册
    # register_callback(...) 的 on_order / on_trade 推送，但这里走的是 HTTP
    # 桥（QMTUtil），桥没有暴露推送钩子，所以接的是轮询：poll_broker_reports()
    # 定期调 query_orders/query_trades，翻译后调这两个方法推进状态机。调用方
    # 是 order_management/pipeline.py 的 run_session（每个 intraday tick 前轮询
    # 一次），不是这两个方法自己的职责。

    async def _find_doc_by_xt(self, xt_order_id: int):
        """按 xt_order_id 找父订单：先查 commissions 台账（含历史委托），
        再退回顶层 xt_order_id（兼容改造前的旧文档）。"""
        try:
            doc = await self._db().query_one(
                _ORDERS_COLLECTION, {"commissions.xt_order_id": xt_order_id}
            )
        except Exception:
            doc = None
        if doc:
            return doc
        return await self._db().query_one(
            _ORDERS_COLLECTION, {"xt_order_id": xt_order_id}
        )

    @staticmethod
    def _is_active_commission(doc: Dict[str, Any], xt_order_id: int) -> bool:
        """回报是否对应"当前活跃委托"（顶层 xt_order_id 指向的那笔）。

        只有活跃委托的回报才推进顶层状态/成交量，历史委托的回报只记台账，
        否则旧委托的一条迟到的 accepted 会把补发重提后的状态打回去。
        """
        try:
            return int(doc.get("xt_order_id") or 0) == int(xt_order_id)
        except (TypeError, ValueError):
            return False

    async def on_order_status(
        self,
        xt_order_id: int,
        broker_status: str,
        filled_volume: int = 0,
        rejection_reason: Optional[str] = None,
    ) -> bool:
        """处理券商侧订单状态变更回报。

        broker_status: 直接来自 QMT 的字符串状态。常见值映射到我们内部状态：
            'accepted' / 'partial'  → pending / partial_filled
            'filled'                → filled
            'cancelled' / 'canceled'→ cancelled
            'rejected'              → rejected
        """
        s = (broker_status or "").strip().lower()
        mapping = {
            "accepted": "pending",
            "reported": "pending",
            "partial": "partial_filled",
            "partial_filled": "partial_filled",
            "filled": "filled",
            "traded": "filled",
            "cancelled": "cancelled",
            "canceled": "cancelled",
            "rejected": "rejected",
        }
        new_status = mapping.get(s)
        if not new_status:
            logger.error("未识别的 broker_status: %s (xt=%s)", broker_status, xt_order_id)
            return False

        doc = await self._find_doc_by_xt(xt_order_id)
        if not doc:
            logger.error("on_order_status: 未找到 xt_order_id=%s 对应订单", xt_order_id)
            return False

        # 1) 委托台账：不论是不是活跃委托，都推进这笔委托自己的状态。
        #    部分成交/撤单在途的保护同样作用在这一层，避免旧委托状态回退。
        commissions = [dict(c) for c in (doc.get("commissions") or [])]
        idx, comm = _commission_index(doc, xt_order_id)
        if idx is not None and comm is not None:
            cstatus = comm.get("status")
            if cstatus not in self._TERMINAL_STATUSES:
                cnew = new_status
                if cstatus == "partial_filled" and cnew == "pending":
                    cnew = "partial_filled"
                if cstatus == "pending_cancel" and cnew in ("pending", "partial_filled"):
                    cnew = "pending_cancel"
                commissions[idx]["status"] = cnew
                if filled_volume:
                    commissions[idx]["filled_volume"] = max(
                        int(comm.get("filled_volume") or 0), int(filled_volume)
                    )
                if rejection_reason:
                    commissions[idx]["rejection_reason"] = rejection_reason

        # 2) 顶层状态机：只由活跃委托驱动，语义与改造前完全一致。
        active = self._is_active_commission(doc, xt_order_id)
        if not active:
            if idx is not None:
                await self._db().update_one(
                    _ORDERS_COLLECTION,
                    {"order_id": doc.get("order_id")},
                    {"$set": {"commissions": commissions}},
                )
            logger.debug(
                "订单 %s 的历史委托 xt=%s 状态回报只记台账，不动顶层状态",
                doc.get("order_id"), xt_order_id,
            )
            return True
        if doc.get("status") in self._TERMINAL_STATUSES:
            logger.debug(
                "订单 %s 已在终态 %s，忽略状态更新 %s",
                doc.get("order_id"), doc.get("status"), new_status,
            )
            return False
        # 部分成交不能被 accepted 打回 pending
        if doc.get("status") == "partial_filled" and new_status == "pending":
            new_status = "partial_filled"
        # 撤单已经发出去了（pending_cancel），桥报的"已报待撤/部成待撤"这类
        # 中间状态会被映射成 accepted/partial，不能把本地状态拉回 pending/
        # partial_filled；轮询式接入会反复上报，没有这条保护会来回跳。
        if doc.get("status") == "pending_cancel" and new_status in ("pending", "partial_filled"):
            new_status = "pending_cancel"

        update: Dict = {
            "$set": {
                "status": new_status,
                "updated_at": shanghai_now_iso(),
                "commissions": commissions,
            }
        }
        if filled_volume:
            prev_filled = int(doc.get("filled_volume") or 0)
            # 状态回报里的数量是累计成交，不能覆盖成更小的数
            update["$set"]["filled_volume"] = max(prev_filled, int(filled_volume))
        if rejection_reason:
            update["$set"]["rejection_reason"] = rejection_reason
        await self._db().update_one(
            _ORDERS_COLLECTION,
            {"order_id": doc.get("order_id")},
            update,
        )
        return True

    async def on_trade(
        self,
        xt_order_id: int,
        filled_price: float,
        filled_volume: int,
        broker_trade_id: Optional[str] = None,
        trade_time: Optional[str] = None,
    ) -> bool:
        """处理券商成交回报——记录成交明细，并推进订单状态。

        broker_trade_id：券商侧唯一的 fill id（如 QMT 的 traded_id/business_id）。
        必须传入以支持幂等——QMT 在断线重连/轮询模式下会对同一成交回调多次，
        本地账本必须去重，否则 current_positions 会重复累加。
        """
        doc = await self._find_doc_by_xt(xt_order_id)
        if not doc:
            logger.error("on_trade: 未找到 xt_order_id=%s 对应订单", xt_order_id)
            return False

        if not broker_trade_id:
            logger.error("on_trade 缺少 broker_trade_id，拒绝入账以免同一笔成交被加两次")
            return False
        # 幂等：跨所有委托统一去重（顶层 fills ∪ 各 commission.fills）
        if str(broker_trade_id) in _all_trade_ids(doc):
            logger.debug(
                "on_trade: 重复回调忽略 (order=%s trade=%s)",
                doc.get("order_id"), broker_trade_id,
            )
            return False

        idx, comm = _commission_index(doc, xt_order_id)
        fill = {
            "broker_trade_id": broker_trade_id,
            "filled_price": float(filled_price),
            "filled_volume": int(filled_volume),
            "filled_amount": float(filled_price) * int(filled_volume),
            "trade_time": to_shanghai_iso(trade_time, fallback_original=False),
            "commission_id": comm.get("commission_id") if comm else None,
            "xt_order_id": xt_order_id,
        }
        # 成交既进父订单的全量台账（1:N 成交，供列表聚合），也归到具体委托。
        existing_fills = doc.get("fills") or []
        top_fills = [dict(f) for f in existing_fills] + [fill]
        commissions = [dict(c) for c in (doc.get("commissions") or [])]
        if idx is not None:
            c_fills = [dict(f) for f in (commissions[idx].get("fills") or [])] + [fill]
            commissions[idx]["fills"] = c_fills
            commissions[idx]["filled_volume"] = max(
                int(commissions[idx].get("filled_volume") or 0),
                sum(int(f.get("filled_volume") or 0) for f in c_fills),
            )

        # 顶层状态机只由活跃委托推进；历史委托的迟到成交只记台账。
        active = self._is_active_commission(doc, xt_order_id)
        watermark = int(doc.get("filled_volume") or 0)
        target_volume = int(doc.get("volume") or 0)
        if not active:
            new_status = doc.get("status")
            total_filled = watermark
        else:
            fills_sum = sum(int(f.get("filled_volume") or 0) for f in existing_fills) + int(filled_volume)
            # 状态回报已经记过的累计成交不要再被同一笔 trade 加一遍
            total_filled = max(watermark, fills_sum)
            if doc.get("status") in self._TERMINAL_STATUSES:
                new_status = doc.get("status")
            elif target_volume > 0 and total_filled >= target_volume:
                new_status = "filled"
            else:
                new_status = "partial_filled"

        await self._db().update_one(
            _ORDERS_COLLECTION,
            {"order_id": doc.get("order_id")},
            {
                "$set": {
                    "status": new_status,
                    "filled_volume": total_filled,
                    "updated_at": shanghai_now_iso(),
                    "fills": top_fills,
                    "commissions": commissions,
                },
            },
        )
        return True

    async def _resolve_xt_order_id(self, reported_xt_id: int, remark: Any) -> int:
        """桥报的 order_id 如果和我们入队时记的不一致（见 submit_order 里
        "桥入队成功时 order_id 为负的队列序号；正数是柜台号"——轮询到的订单
        可能已经从队列号换成了柜台号），按 order_remark 里我们自己塞的业务
        order_id 找回本地文档并纠正 xt_order_id，否则 on_order_status/
        on_trade 按旧的队列号去查 Mongo 会查不到，更新落空。

        两者一致、或找不到对应本地文档时原样返回 reported_xt_id。
        """
        order_ref = _extract_order_ref(remark)
        if not order_ref:
            return reported_xt_id
        try:
            doc = await self._db().query_one(_ORDERS_COLLECTION, {"order_id": order_ref})
        except Exception:
            return reported_xt_id
        if not doc:
            return reported_xt_id
        stored_xt_id = doc.get("xt_order_id")
        commissions = [dict(c) for c in (doc.get("commissions") or [])]
        try:
            known_ids = {
                int(c.get("xt_order_id")) for c in commissions
                if c.get("xt_order_id") not in (None, "", 0)
            }
        except (TypeError, ValueError):
            known_ids = set()
        # remark 只带业务 order_id，不带委托序号：同一父订单重提委托后，
        # 旧委托的回报无法靠 remark 区分。若 reported 已经是台账里某笔
        # 委托的号，说明是历史委托自己的回报，直接放行（由 commissions
        # 定位，不改活跃委托）；否则按"队列号→柜台号"换号纠正。
        # 残留歧义：旧委托恰好也换号时无法区分，靠 commissions 台账+告警核对。
        if reported_xt_id in known_ids:
            return reported_xt_id
        # 台账里那笔委托的桥序号也要一起纠正，否则下次轮询按 commissions
        # 定位历史委托时仍会用旧的队列号。
        idx, comm = _commission_index(doc, stored_xt_id)
        corrected = False
        if idx is not None and comm is not None and comm.get("xt_order_id") != reported_xt_id:
            commissions[idx]["xt_order_id"] = reported_xt_id
            corrected = True
        if stored_xt_id == reported_xt_id and not corrected:
            return reported_xt_id
        logger.info(
            "订单 %s 的 xt_order_id 从 %s 纠正为桥最新报告的 %s",
            order_ref, stored_xt_id, reported_xt_id,
        )
        patch: Dict[str, Any] = {
            "commissions": commissions,
            "updated_at": shanghai_now_iso(),
        }
        if stored_xt_id != reported_xt_id:
            patch["xt_order_id"] = reported_xt_id
        try:
            await self._db().update_one(
                _ORDERS_COLLECTION,
                {"order_id": order_ref},
                {"$set": patch},
            )
        except Exception:
            logger.exception("纠正 xt_order_id 失败: order_id=%s", order_ref)
        return reported_xt_id

    async def _is_managed_order(self, xt_order_id: int, remark: Any) -> bool:
        """回报里的单是不是本系统下的、需要推进状态机的单。

        QMT 桥上常挂着本系统之外下的单（手工单/其它策略单）：它们的
        ``order_remark`` 没有我们下单时塞的 ``Order:<order_id>`` 标记，
        Mongo 里也没有对应文档。这类单不该当成"字段解析失败"反复告警，
        更不能传给 on_order_status 触发"未找到订单"的 ERROR。
        判定：带本系统 remark 标记即认；否则看本地有没有 xt_order_id 对得上。
        """
        if _extract_order_ref(remark):
            return True
        try:
            doc = await self._db().query_one(
                _ORDERS_COLLECTION, {"commissions.xt_order_id": xt_order_id}
            )
            if not doc:
                doc = await self._db().query_one(
                    _ORDERS_COLLECTION, {"xt_order_id": xt_order_id}
                )
        except Exception:
            return False
        return bool(doc)

    async def _managed_xt_id_set(self, pairs: List[Tuple[int, Any]]) -> set:
        """一轮 poll 内批量判定哪些 xt_order_id 属于本系统，避免桥上手工单逐笔查库。"""
        managed: set = set()
        need_db: List[int] = []
        for xt_id, remark in pairs:
            if _extract_order_ref(remark):
                managed.add(int(xt_id))
            else:
                need_db.append(int(xt_id))
        if not need_db:
            return managed
        unique_ids = list(dict.fromkeys(need_db))
        try:
            docs = await self._db().query(
                _ORDERS_COLLECTION,
                {"$or": [
                    {"xt_order_id": {"$in": unique_ids}},
                    {"commissions.xt_order_id": {"$in": unique_ids}},
                ]},
            )
        except Exception:
            logger.debug("批量查询 xt_order_id 失败", exc_info=True)
            return managed
        for doc in docs or []:
            for raw in [doc.get("xt_order_id")] + [
                c.get("xt_order_id") for c in (doc.get("commissions") or [])
            ]:
                if raw in (None, "", 0):
                    continue
                try:
                    if int(raw) in unique_ids:
                        managed.add(int(raw))
                except (TypeError, ValueError):
                    continue
        return managed

    async def _reconcile_queued_pending(self, raw_orders: List[Dict[str, Any]]) -> int:
        """把超时仍停在负队列号 pending 的委托落为 rejected 终态。

        2026-12-21 修复：submit_order 收到桥的 order_id=-seq 只代表桥入队，
        不代表柜台受理。若桥/柜台拒绝（或模拟盘不接单），query_stock_orders
        永远查不到该 remark，旧逻辑让订单永久 pending、无告警。这里在柜台
        委托列表里按 order_remark 找不到、且入队超过 _QUEUED_ORDER_TIMEOUT_SECONDS
        的负号 pending 单标记 rejected，让状态机有终态。
        """
        try:
            docs = await self._db().query(_ORDERS_COLLECTION, {"status": "pending"}) or []
        except Exception:
            logger.debug("查询 pending 委托失败，跳过队列号超时核对", exc_info=True)
            return 0
        if not docs:
            return 0
        seen_refs = set()
        for row in raw_orders or []:
            if not isinstance(row, dict):
                continue
            ref = _extract_order_ref(_first(row, "order_remark", "remark"))
            if ref:
                seen_refs.add(ref)
        now = datetime.now(timezone.utc)
        changed = 0
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            oid = str(doc.get("order_id") or "")
            if not oid or oid in seen_refs:
                continue
            try:
                queued = int(doc.get("xt_order_id"))
            except (TypeError, ValueError):
                continue
            if queued >= 0:
                continue
            ts = doc.get("submitted_at") or doc.get("updated_at") or doc.get("created_at")
            age = None
            if isinstance(ts, str) and ts:
                try:
                    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
                    age = (now - dt.astimezone(timezone.utc)).total_seconds()
                except ValueError:
                    age = None
            elif isinstance(ts, datetime):
                dt = ts if ts.tzinfo else ts.replace(tzinfo=timezone(timedelta(hours=8)))
                age = (now - dt.astimezone(timezone.utc)).total_seconds()
            if age is None or age < _QUEUED_ORDER_TIMEOUT_SECONDS:
                continue
            reason = (
                f"桥队列序号 {queued} 超过 {int(_QUEUED_ORDER_TIMEOUT_SECONDS)} 秒"
                "未出现在券商委托列表（柜台未受理/废单，模拟盘不接单也会触发）"
            )
            commissions = [dict(c) for c in (doc.get("commissions") or [])]
            idx, _comm = _commission_index(doc, queued)
            if idx is not None:
                commissions[idx]["status"] = "rejected"
                commissions[idx]["rejection_reason"] = reason
            await self._db().update_one(
                _ORDERS_COLLECTION,
                {"order_id": oid},
                {"$set": {
                    "status": "rejected",
                    "rejection_reason": reason,
                    "updated_at": shanghai_now_iso(),
                    "commissions": commissions,
                }},
            )
            changed += 1
            logger.error(
                "订单 %s 队列号 %s 超时未进券商委托列表，标记 rejected（%s）",
                oid, queued, reason,
            )
        if changed:
            logger.error("轮询回报：%d 笔负队列号 pending 委托超时未进柜台，已标记 rejected", changed)
        return changed

    async def poll_broker_reports(self) -> Dict[str, int]:
        """轮询 query_stock_orders / query_stock_trades，推进本地订单状态机。

        见 on_order_status/on_trade 上面的说明：这是接回报的实际入口，没有
        它，提交成功的订单会永远停在 pending，web 日内编排（order_session /
        job_scripts）的重挂/撤单会把已经成交完的订单当成还没成交。

        单次轮询失败（网络、字段解析）只记日志，不抛异常——调用方（web 侧
        定时 tick）不能因为这次轮询失败就整个中断。
        """
        orders_query_ok = True
        try:
            raw_orders = await asyncio.to_thread(self._qmt_util.query_orders)
        except Exception as e:
            logger.error("❌ 轮询订单状态失败: %s", e)
            raw_orders = []
            orders_query_ok = False
        try:
            raw_trades = await asyncio.to_thread(self._qmt_util.query_trades)
        except Exception as e:
            logger.error("❌ 轮询成交回报失败: %s", e)
            raw_trades = []

        status_updates = 0
        trade_updates = 0
        unresolved = 0
        external = 0

        order_jobs: List[Dict[str, Any]] = []
        trade_jobs: List[Dict[str, Any]] = []
        managed_pairs: List[Tuple[int, Any]] = []

        for row in raw_orders or []:
            if not isinstance(row, dict):
                unresolved += 1
                continue
            raw_xt_id = _first(row, "order_id", "xt_order_id", "order_sysid")
            try:
                xt_id = int(raw_xt_id)
            except (TypeError, ValueError):
                unresolved += 1
                continue
            remark = _first(row, "order_remark", "remark")
            xt_id = await self._resolve_xt_order_id(xt_id, remark)
            managed_pairs.append((xt_id, remark))
            order_jobs.append({"xt_id": xt_id, "row": row})

        for row in raw_trades or []:
            if not isinstance(row, dict):
                unresolved += 1
                continue
            raw_xt_id = _first(row, "order_id", "xt_order_id", "order_sysid")
            trade_id = _first(row, "traded_id", "trade_id", "order_sysid")
            price = _first(row, "traded_price", "trade_price", "price")
            volume = _first(row, "traded_volume", "trade_volume", "volume")
            if raw_xt_id is None or trade_id is None or price is None or volume is None:
                unresolved += 1
                continue
            try:
                xt_id = int(raw_xt_id)
            except (TypeError, ValueError):
                unresolved += 1
                continue
            remark = _first(row, "order_remark", "remark")
            xt_id = await self._resolve_xt_order_id(xt_id, remark)
            managed_pairs.append((xt_id, remark))
            trade_jobs.append({
                "xt_id": xt_id,
                "trade_id": trade_id,
                "price": price,
                "volume": volume,
                "trade_time": _first(row, "traded_time", "trade_time"),
            })

        managed_ids = await self._managed_xt_id_set(managed_pairs)

        for job in order_jobs:
            xt_id = job["xt_id"]
            row = job["row"]
            if xt_id not in managed_ids:
                external += 1
                continue
            status_raw = _first(row, "order_status", "status", "order_status_name")
            mapped = _map_order_status(status_raw)
            if mapped is None:
                logger.error(
                    "轮询到未识别的订单状态 %r（xt_order_id=%s），跳过，不猜测终态",
                    status_raw, xt_id,
                )
                continue
            filled_vol = _first(row, "traded_volume", "filled_volume", default=0) or 0
            try:
                ok = await self.on_order_status(xt_id, mapped, filled_volume=int(filled_vol))
            except Exception:
                logger.exception("应用订单状态回报失败 xt_order_id=%s", xt_id)
                continue
            if ok:
                status_updates += 1

        for job in trade_jobs:
            xt_id = job["xt_id"]
            if xt_id not in managed_ids:
                external += 1
                continue
            try:
                ok = await self.on_trade(
                    xt_id,
                    filled_price=float(job["price"]),
                    filled_volume=int(job["volume"]),
                    broker_trade_id=str(job["trade_id"]),
                    trade_time=str(job["trade_time"]) if job["trade_time"] else None,
                )
            except Exception:
                logger.exception("应用成交回报失败 xt_order_id=%s", xt_id)
                continue
            if ok:
                trade_updates += 1

        queued_timeouts = 0
        if orders_query_ok:
            try:
                queued_timeouts = await self._reconcile_queued_pending(raw_orders or [])
            except Exception:
                logger.exception("核对桥队列号超时订单失败（不影响本轮回报处理）")

        if unresolved:
            logger.error(
                "轮询回报中有 %d 条字段缺失/格式不对无法处理——核对 QMT 桥 "
                "query_stock_orders/query_stock_trades 真实返回的字段名是否和这里"
                "假设的一致（_first 里列的候选名）",
                unresolved,
            )
        if external:
            # 桥上挂着非本系统下的单是常态，不再逐笔刷 ERROR，只记一行 DEBUG。
            logger.debug("轮询回报中 %d 条为非本系统订单（无本系统 remark），已忽略", external)
        return {
            "status_updates": status_updates,
            "trade_updates": trade_updates,
            "unresolved": unresolved,
            "external": external,
            # 券商委托查询是否成功：单次失败只记日志不抛，但调用方（如清空本地订单
            # 前的在途校验）必须能看见失败，否则会把「没查成」误当成「没有在途委托」。
            "orders_ok": 1 if orders_query_ok else 0,
        }

    def get_account_info(self) -> Optional[Dict]:
        try:
            info = self._qmt_util.get_account_info()
            return {
                "cash": info.cash,
                "total_value": info.total_value,
                "frozen_cash": info.frozen_cash,
            }
        except Exception as e:
            logger.error(f"❌ 获取账户信息失败: {e}")
            return None

    def get_positions(self) -> Optional[List[Dict]]:
        """返回 6 位 code 格式的持仓列表。查询失败返回 None（不是空列表）。"""
        try:
            positions = self._qmt_util.get_positions()
            if positions is None:
                logger.error("券商持仓查询返回 None")
                return None
            return [
                {
                    "code": normalize_code(p.code),
                    "broker_code": self._to_broker_code(p.code),
                    "volume": p.volume,
                    "can_use_volume": int(getattr(p, "can_use_volume", p.volume) or 0),
                    "cost_price": p.cost_price,
                    "current_price": p.current_price,
                }
                for p in positions
            ]
        except Exception as e:
            logger.error(f"❌ 获取持仓失败: {e}")
            return None

    def get_price_map(self, codes: List[str]) -> Dict[str, float]:
        """批量获取最新价 {6位code: price}。"""
        return {c: float(q.get("lastPrice") or 0.0) for c, q in self.get_quote_map(codes).items() if float(q.get("lastPrice") or 0.0) > 0}

    def get_quote_map(self, codes: List[str]) -> Dict[str, Dict[str, float]]:
        """批量行情 {6位code: {lastPrice, highLimit, lowLimit}}。"""
        if not codes:
            return {}
        broker_codes = [self._to_broker_code(c) for c in codes]
        try:
            quotes = self._qmt_util.get_realtime_quote(broker_codes) or {}
        except Exception as e:
            logger.error(f"❌ 批量行情失败: {e}")
            return {}

        out: Dict[str, Dict[str, float]] = {}
        for pure, broker in zip(codes, broker_codes):
            tick = quotes.get(broker, {}) or {}
            if not isinstance(tick, dict):
                continue
            try:
                last = float(tick.get("lastPrice") or 0.0)
                high = float(tick.get("highLimit") or 0.0)
                low = float(tick.get("lowLimit") or 0.0)
                # 开盘价：早盘首拍/补发按开盘价定限价时需要
                open_px = float(tick.get("open") or 0.0)
            except (TypeError, ValueError):
                continue
            out[normalize_code(pure)] = {
                "lastPrice": last,
                "highLimit": high,
                "lowLimit": low,
                "open": open_px,
            }
        return out

    def is_connected(self) -> bool:
        """判断 QMT 连接是否活跃。

        优先调用 qmt_util 的公共方法（不同实现可能是 is_connected() 或
        connected 属性），退回到私有 _connected 属性做兜底——避免因对方
        重命名内部字段而静默失联。
        """
        util = self._qmt_util
        # 1) 公共方法
        fn = getattr(util, "is_connected", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                pass
        # 2) 常见的公共属性名
        for attr in ("connected", "_connected"):
            if hasattr(util, attr):
                try:
                    return bool(getattr(util, attr))
                except Exception:
                    continue
        return False

    @staticmethod
    def _accepts_volume(fn) -> bool:
        """QMT buy 有的只收金额 amount，有的额外收股数 volume。

        能传 volume 时按整手股数下单，避免 amount/price 反算股数被四舍五入。
        签名探测失败则当不支持，只走金额路径。
        """
        import inspect

        try:
            return "volume" in inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
