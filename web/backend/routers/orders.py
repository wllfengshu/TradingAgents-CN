from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from zstock.common.utils.common_utils import normalize_code, shanghai_now_iso, to_shanghai_iso

from web.backend.deps import get_db
from web.backend.job_store import Job, job_store
from web.backend.stock_names import resolve_stock_names

router = APIRouter(prefix="/api/orders", tags=["orders"])

logger = logging.getLogger(__name__)

COL_ORDERS = "zstock_orders"

# 早盘调仓单的 order_id 形如 YYYYMMDD-<code>-<B|S>（TWAP 子单再加 _B<n>）。
_OID_DATE_RE = re.compile(r"^(\d{8})-")

def _order_stock_code(doc: Dict[str, Any]) -> str:
    raw = (
        doc.get("stock_code")
        or doc.get("code")
        or doc.get("broker_code")
        or doc.get("symbol")
        or doc.get("security_code")
        or ""
    )
    c = normalize_code(str(raw))
    if not c:
        return ""
    c = c.split(".")[0]
    if c.isdigit() and len(c) <= 6:
        return c.zfill(6)
    return c


def _shadow_weights(trade_date: str) -> Dict[str, float]:
    """从 MongoDB 读影子账快照的 holdings 权重，供订单与影子账对照。"""
    from zstock.data_management import shadow_store

    text = (trade_date or "").strip()[:10]
    if not text:
        return {}
    payload = shadow_store.load_snapshot(text)
    if not payload:
        return {}
    try:
        return {
            str(h.get("code") or "").split(".")[0].zfill(6): float(h.get("weight") or 0.0)
            for h in (payload.get("holdings") or [])
            if h.get("code")
        }
    except Exception as e:
        logger.error("解析影子账 %s 失败：%s", text, e)
        return {}


def _origin_order_id(doc: Dict[str, Any]) -> Optional[str]:
    """任务单指向的调仓父单（best-effort，仅用于展示）。"""
    oid = str(doc.get("order_id") or "")
    if "_B" in oid:
        return oid.split("_B")[0]
    return None


def _shadow_ref(doc: Dict[str, Any]) -> Dict[str, Any]:
    """订单 → 影子账记录的显式关联（1:1）。

    - matched：影子账当天有这个 code，带回权重，可直接和影子账页对照
    - absent：影子账当天**没有**这个 code（卖出清仓单），也是一条 1:1 关系，
      不能留空，否则对账时会误判为孤儿单
    - none：NOON-/INTRADAY-/TAIL-/TWAP 子单等非影子账驱动的任务单
    """
    oid = str(doc.get("order_id") or "")
    m = _OID_DATE_RE.match(oid)
    trade_date = str(doc.get("trade_date") or "")
    if m:
        compact = m.group(1)
        trade_date = f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
    code = _order_stock_code(doc)
    origin = _origin_order_id(doc)
    ref: Dict[str, Any] = {
        "trade_date": trade_date,
        "code": code,
        "weight": None,
        "match": "none",
        "snapshot_file": None,
        "origin_order_id": origin,
    }
    if not m or not trade_date:
        return ref
    ref["snapshot_file"] = f"zstock_shadow_snapshots/{trade_date}"
    # TWAP 子单是父订单拆出来的委托批次，不直接对应影子账行；
    # 通过 origin_order_id 指回父单，对照关系由父单承担。
    if origin:
        return ref
    weights = _shadow_weights(trade_date)
    if not weights:
        return ref
    if code in weights:
        ref["weight"] = weights[code]
        ref["match"] = "matched"
    else:
        ref["match"] = "absent"
    return ref


def _fill_details(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    """顶层 fills 为主；改造前/异常路径只有 commission 内 fills 时合并去重。"""
    fills = [dict(f) for f in (doc.get("fills") or [])]
    if fills:
        return fills
    seen = set()
    for comm in doc.get("commissions") or []:
        for f in comm.get("fills") or []:
            key = str(f.get("broker_trade_id") or "")
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            fills.append({**f, "commission_id": comm.get("commission_id")})
    return fills


def order_group_key(doc: Dict[str, Any], ref: Optional[Dict[str, Any]] = None) -> str:
    """订单组键：把「同一条影子账记录」当天产生的全部订单归到一组。

    订单与影子账记录是 1:1，但一条影子账记录在一天里会派生出多个订单
    （父单、TWAP 子单、补发批次、NOON/INTRADAY/TAIL 风控与撤挂单），所以从
    影子账行看订单是 1:N。订单页的「查看全部」按这个键在列表内做内存分组，
    不需要额外集合或外键。

    优先用 (影子账交易日, 代码)；非影子账驱动的任务单从 created_at 的上海
    自然日补日期；都没有时退化为父单链 / 自身 order_id，保证每行都有组。
    """
    ref = ref if ref is not None else _shadow_ref(doc)
    day = str(ref.get("trade_date") or doc.get("trade_date") or "")
    if not day:
        created = to_shanghai_iso(doc.get("created_at"))
        if created:
            day = created[:10]
    code = str(ref.get("code") or "")
    if day and code:
        return f"{day}|{code}"
    origin = ref.get("origin_order_id") or _origin_order_id(doc)
    if origin:
        return f"origin|{origin}"
    return f"order|{doc.get('order_id') or ''}"


def _synthesize_commission(
    doc: Dict[str, Any],
    fills: List[Dict[str, Any]],
    submitted_iso: Optional[str],
) -> Optional[Dict[str, Any]]:
    """历史文档缺委托台账时的只读补齐（不落库）。

    2026-12-21：早盘/盘中提交过的委托，若当时落库异常或旧版本只在顶层写了
    xt_order_id（例如 QMT 返回 -1），commissions 会是空数组，订单页「委托台账」
    就显示 0 笔、把已提交的委托整个藏掉。只要顶层有提交痕迹（xt_order_id 非空，
    含 -1；或 submitted_at 存在），就按订单字段重建一条委托记录展示。
    """
    xt = doc.get("xt_order_id")
    has_xt = xt not in (None, "", 0)
    if not has_xt and not submitted_iso:
        return None
    oid = str(doc.get("order_id") or "ORDER")
    # 旧文档只写了顶层 xt_order_id、没有 submitted_at：用领取/创建时间兜底，
    # 让委托台账的「委托提交时间」有值可看（不伪造不存在的提交时刻）。
    actual_submitted = submitted_iso or to_shanghai_iso(
        doc.get("claimed_at") or doc.get("created_at")
    )
    try:
        from zstock.order_management.broker import infer_batch

        batch = infer_batch(oid, str(actual_submitted or ""))
    except Exception:
        batch = ""
    return {
        "commission_id": f"{oid}#01",
        "xt_order_id": xt,
        "broker_code": doc.get("broker_code") or _order_stock_code(doc),
        "direction": doc.get("direction") or doc.get("side"),
        "volume": doc.get("volume"),
        "price": doc.get("price"),
        "price_type": doc.get("price_type") or "limit",
        "status": doc.get("status") or "unknown",
        "submitted_at": actual_submitted,
        "batch": batch,
        "source": doc.get("source") or "",
        "filled_volume": doc.get("filled_volume") or 0,
        "rejection_reason": doc.get("rejection_reason"),
        "fills": fills,
        "synthesized": True,
    }


def aggregate_order(doc: Dict[str, Any]) -> Dict[str, Any]:
    """把扁平订单文档展开成订单页需要的聚合视图（不落库、不改原文档）。

    六个新字段：created_at / submitted_at / filled_volume / avg_fill_price /
    filled_amount / first_fill_at+last_fill_at；外加委托、成交的 1:N 明细与
    shadow_ref。时间统一为上海 ISO。
    """
    fills = _fill_details(doc)
    vol_sum = 0
    amount = 0.0
    times: List[str] = []
    for f in fills:
        try:
            vol = int(f.get("filled_volume") or 0)
            px = float(f.get("filled_price") or 0.0)
        except (TypeError, ValueError):
            continue
        if vol <= 0:
            continue
        vol_sum += vol
        try:
            amount += float(f.get("filled_amount") or px * vol)
        except (TypeError, ValueError):
            amount += px * vol
        t = f.get("trade_time")
        if t:
            times.append(to_shanghai_iso(t))
    try:
        filled_volume = max(int(doc.get("filled_volume") or 0), vol_sum)
    except (TypeError, ValueError):
        filled_volume = vol_sum

    commissions = [dict(c) for c in (doc.get("commissions") or [])]
    submitted_at = doc.get("submitted_at")
    stamps = [c.get("submitted_at") for c in commissions if c.get("submitted_at")]
    if stamps:
        submitted_at = max(stamps)  # 最近一笔委托，配 commission_count 角标
    submitted_iso = to_shanghai_iso(submitted_at)
    if not commissions:
        rebuilt = _synthesize_commission(doc, fills, submitted_iso)
        if rebuilt:
            commissions = [rebuilt]
            submitted_iso = rebuilt.get("submitted_at") or submitted_iso
    times.sort()
    out = dict(doc)
    shadow_ref = _shadow_ref(doc)
    out.update({
        "created_at": to_shanghai_iso(doc.get("created_at")),
        "submitted_at": submitted_iso,
        "filled_volume": filled_volume,
        "avg_fill_price": (amount / vol_sum) if vol_sum else None,
        "filled_amount": amount,
        "first_fill_at": times[0] if times else None,
        "last_fill_at": times[-1] if times else None,
        "commission_count": len(commissions),
        "fill_count": len(fills),
        "commissions": commissions,
        "fills": fills,
        "shadow_ref": shadow_ref,
        "origin_order_id": _origin_order_id(doc),
        "order_group_key": order_group_key(doc, shadow_ref),
    })
    return out


def order_date_clause(day: str) -> Dict[str, Any]:
    """按上海自然日筛订单。

    文档里日期不统一：有的是 trade_date，有的只写在 order_id 前缀，
    created_at 现在是上海 ISO(+08:00)，[:10] 即上海自然日。改造前落库的
    created_at 是 UTC ISO(+00:00)，保留一路 UTC 范围兼容历史数据。
    """
    text = (day or "").strip()[:10]
    try:
        start = datetime.strptime(text, "%Y-%m-%d")
    except ValueError as e:
        raise HTTPException(400, "日期需要 YYYY-MM-DD") from e
    end = start + timedelta(days=1)
    compact = text.replace("-", "")
    try:
        from zoneinfo import ZoneInfo

        cn_tz = ZoneInfo("Asia/Shanghai")
    except Exception:
        cn_tz = timezone(timedelta(hours=8))
    start_utc = start.replace(tzinfo=cn_tz).astimezone(timezone.utc)
    end_utc = end.replace(tzinfo=cn_tz).astimezone(timezone.utc)
    return {
        "$or": [
            {"trade_date": text},
            {"order_id": {"$regex": f"^{compact}"}},
            # 新口径：上海 ISO 的日期前缀范围（字符串同格式可字典序比较）
            {"created_at": {"$gte": text, "$lt": end.strftime("%Y-%m-%d")}},
            # 旧口径：历史 UTC ISO 文档
            {"created_at": {"$gte": start_utc.isoformat(), "$lt": end_utc.isoformat()}},
        ]
    }


def _and_query(query: Dict[str, Any], clause: Dict[str, Any]) -> Dict[str, Any]:
    if not query:
        return clause
    return {"$and": [query, clause]}


@router.get("")
async def list_orders(
    code: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    env: Optional[str] = Query(None, description="模拟/实盘等环境字段"),
    trade_date: Optional[str] = Query(None, description="交易日 YYYY-MM-DD"),
    view: str = Query("aggregate", description="aggregate=订单页聚合视图 / raw=原始文档"),
    limit: int = Query(100, ge=1, le=500),
    db=Depends(get_db),
):
    query: Dict[str, Any] = {}
    if code:
        code6 = str(code).zfill(6)
        query["$or"] = [
            {"stock_code": code6},
            {"code": code6},
            {"broker_code": {"$regex": f"^{code6}"}},
        ]
    if status:
        query["status"] = status
    if env:
        env_clause = [
            {"env": env},
            {"account_type": env},
            {"mode": env},
        ]
        if "$or" in query:
            query = {"$and": [{"$or": query["$or"]}, {"$or": env_clause}]}
        else:
            query["$or"] = env_clause
    if trade_date and trade_date.strip():
        query = _and_query(query, order_date_clause(trade_date))
    cursor = db[COL_ORDERS].find(query).sort([("_id", -1)]).limit(limit)
    items: List[Dict[str, Any]] = []
    async for doc in cursor:
        doc["id"] = str(doc.pop("_id"))
        items.append(aggregate_order(doc) if view == "aggregate" else doc)
    name_map = await resolve_stock_names(db, [_order_stock_code(d) for d in items])
    for doc in items:
        key = _order_stock_code(doc)
        if key:
            doc["stock_name"] = name_map.get(key, key)
    return {"items": items, "count": len(items)}


@router.get("/{order_id}/detail")
async def order_detail(order_id: str, db=Depends(get_db)):
    """订单的委托 / 成交 1:N 明细（展开行懒加载用；列表聚合视图已内嵌）。"""
    doc = await db[COL_ORDERS].find_one({"order_id": order_id})
    if not doc:
        raise HTTPException(404, "订单不存在")
    doc["id"] = str(doc.pop("_id", ""))
    return aggregate_order(doc)


class ExecuteOrdersRequest(BaseModel):
    trade_date: Optional[str] = None  # 缺省用今天
    prefer_precomputed: bool = True


@router.post("/execute")
async def execute_orders(body: ExecuteOrdersRequest):
    """从 MongoDB 读当天影子账目标仓 → 真实下单（通过 QMT 桥，与 09:15 早盘一致）。
    这里补上手动触发入口：异步起一个 job，调用方轮询 GET /api/jobs/{job_id} 看结果。
    """
    trade_date = body.trade_date or shanghai_now_iso()[:10]

    async def _run(job: Job) -> Dict[str, Any]:
        job_store.log(job.id, f"execute_orders trade_date={trade_date}")
        from web.backend.signal_service import StrategySignalService

        svc = StrategySignalService.instance()
        result = await svc.execute_orders(
            trade_date,
            prefer_precomputed=body.prefer_precomputed,
        )
        execution = result.get("execution") or {}
        exec_status = str(execution.get("status") or "")
        job_store.log(job.id, f"status={exec_status}")
        # 2026-12-21 修复（4）：管道返回 failed/no_target 等业务失败时不会抛异常，
        # job_store 一律记 ok，手动「立即下单」失败也显示成功。这里显式抛错让
        # 任务收口为 error 并带上管道错误文案（partial 等推迟类结果仍算已受理）。
        if exec_status not in ("success", "partial", "no_orders"):
            raise RuntimeError(
                str(execution.get("error") or f"下单执行失败 status={exec_status or 'unknown'}")[:400]
            )
        return result

    job = await job_store.run(
        "order_execute",
        _run,
        message=f"下单执行 trade_date={trade_date}",
        # 真实报单路径：与盘中定时拍共用唯一交易名额（互斥），并跑在隔离线程，
        # 避免主事件循环被同步 QMT 桥/管道调用占住，也避免与 9:15 拍并发下单。
        isolated=True,
        slot_group="trading",
    )
    return {"job_id": job.id, "status": job.status, "trade_date": trade_date}


class ManualQuoteRequest(BaseModel):
    code: str
    direction: str = "buy"  # buy / sell（也接受 买入/卖出）
    price: float
    volume: int


@router.post("/manual-quote")
async def manual_quote(body: ManualQuoteRequest):
    """手动报价：填标的/方向/价格/份数，直接经 QMT 桥提交一笔限价委托。

    真实报单：会写入 zstock_orders（order_id 前缀 MANUAL-）并占用/冻结资金；
    仍走 XtQuantExecutor 的限价风控（价格裁剪到涨跌停区间、跌停不买、涨停不卖、
    行情非当天拒绝）。同步等待执行完返回 order_id / xt_order_id / 订单状态，
    同时把本次操作记进「异步任务」（kind=manual:order:quote）。
    """
    import math
    import uuid

    from zstock.common.entity.order_entity import Order

    code = normalize_code(body.code)
    if not re.fullmatch(r"\d{6}", code or ""):
        raise HTTPException(400, "标的代码需为 6 位数字（如 511090 或 511090.SH）")
    direction = str(body.direction or "").strip().lower()
    if direction in ("b", "买", "买入", "buy"):
        direction = "buy"
    elif direction in ("s", "卖", "卖出", "sell"):
        direction = "sell"
    if direction not in ("buy", "sell"):
        raise HTTPException(400, "方向只能是买入(buy) 或卖出(sell)")
    try:
        price = float(body.price)
    except (TypeError, ValueError) as e:
        raise HTTPException(400, "价格必须是数字") from e
    if not math.isfinite(price) or price <= 0:
        raise HTTPException(400, "价格必须大于 0")
    price = round(price, 3)
    try:
        volume = int(body.volume)
    except (TypeError, ValueError) as e:
        raise HTTPException(400, "份数必须是整数") from e
    if volume <= 0:
        raise HTTPException(400, "份数必须大于 0")
    if volume % 100 != 0:
        raise HTTPException(
            400, "份数须为 100 的整数倍（A股/ETF 委托按手；零股卖出须一次性卖完全部零股）"
        )

    order_id = (
        "MANUAL-%s-%s-%s-%s"
        % (
            datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S"),
            code,
            "B" if direction == "buy" else "S",
            uuid.uuid4().hex[:4].upper(),
        )
    )

    async def _run_quote(job):
        import asyncio

        from web.backend.action_log import action_log
        from web.backend.job_scripts._base import _load_env, _new_executor

        with action_log("manual_quote", "手动报价·QMT下单") as log_path:
            job_store.log(job.id, f"日志文件: {log_path}")
            head = (
                "手动报价开始：order_id=%s %s %s x%d 限价 %.3f"
                % (order_id, code, direction, volume, price)
            )
            job_store.log(job.id, head)
            logger.info(head)
            _load_env()
            executor = _new_executor()
            try:
                await executor.poll_broker_reports()
            except Exception:
                logger.exception("手动报价：轮询券商回报失败，按下单路径继续")
            order = Order(
                order_id=order_id,
                stock_code=code,
                direction=direction,
                volume=volume,
                price_type="limit",
                price=price,
                source="manual_quote",
            )
            xt_order_id = await executor.submit_order(order)
            if xt_order_id is None:
                raise RuntimeError(
                    "QMT 未受理该委托（可能原因：价格无效/跌停不买/涨停不卖/"
                    "行情非当天/桥未连接），详见任务日志与后端日志"
                )
            # 柜台对本地校验类拒单（可用数量不足/价格超限等）通常在几十毫秒内
            # 就回推，稍等再 poll 一次，让返回状态和拒单原因尽量反映真实结果。
            await asyncio.sleep(0.4)
            try:
                await executor.poll_broker_reports()
            except Exception:
                logger.exception("手动报价：提交后轮询回报失败")
            doc = await executor.query_order(order_id) or {}
            order_status = str(doc.get("status") or "pending")
            final_price = doc.get("price", price)
            reject_reason = str(doc.get("rejection_reason") or "")
            side_cn = "买入" if direction == "buy" else "卖出"
            message = (
                "已提交 QMT 桥：%s %s x%s 限价 %s，xt_order_id=%s，当前状态=%s"
                % (code, side_cn, volume, final_price, xt_order_id, order_status)
            )
            if reject_reason and order_status in ("rejected", "cancelled"):
                message += "，原因：%s" % reject_reason[:200]
            logger.info(message + "（order_id=%s）" % order_id)
            job_store.log(job.id, message + "（order_id=%s）" % order_id)
            return {
                "ok": True,
                "status": "ok",
                "message": message,
                "order_id": order_id,
                "xt_order_id": xt_order_id,
                "order_status": order_status,
                "rejection_reason": reject_reason,
                "code": code,
                "direction": direction,
                "price": final_price,
                "volume": volume,
                "log_file": str(log_path),
            }

    job = await job_store.run(
        "manual:order:quote",
        _run_quote,
        message="手动报价·QMT下单 %s %s x%d @ %.3f" % (code, direction, volume, price),
        params={
            "action": "manual_quote", "code": code, "direction": direction,
            "price": price, "volume": volume,
        },
        # 真实报单：走交易专用名额（与盘中定时拍互斥），并放到隔离线程执行，
        # 不在主事件循环里做券商桥调用。
        isolated=True,
        slot_group="trading",
        wait=True,
    )
    if job.status != "ok":
        raise HTTPException(400, job.message or "手动报价下单失败")
    res = job.result if isinstance(job.result, dict) else {}
    return {**res, "job_id": job.id, "job_status": job.status}
