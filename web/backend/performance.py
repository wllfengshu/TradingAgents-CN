"""订单页收益曲线：实际成交账户净值 + 实盘资产对照点。

口径（2026-12-19 按用户要求从「影子账目标组合」改为「实际成交订单」）：

- 影子账是目标仓位，不一定全部成交；收益必须反映真实发生过的成交。唯一
  数据源是 ``orders`` 表里**实际成交**的订单（fills 明细或
  filled_volume>0），未成交/撤单/拒单一律不计入。
- 用成交价成本法重建账户账本：买入按成交价扣现金、加持仓股数，卖出按成交价
  回款、减持仓；首笔成交日的净投入作为固定本金，每日净值 =
  (现金 + 持仓×当日收盘价) / 本金。买卖本身不改变净值（现金↔持仓等额转换），
  只有价格变动和买卖价差驱动收益，这是标准的成本法口径。
- ``ohlcv`` 日线 ``close`` 用于每日持仓估值。
- ``daily_reconciliation.shadow_tracking.total_value`` 是 18:00 记下的实盘
  账户总资产，作为橙点叠加展示（注意未扣除出入金）；它是独立数据源，与
  成交账本净值并列对照，不参与净值合成。

净值起点是首笔成交日：在那之前没有成交、不做虚拟回放。当前系统订单均为
created（补跑跳过 QMT），无真实成交时曲线为空，直到 QMT 真正回报成交。
所有计算走纯 Python，不依赖 pandas；取数经 data_management 的仓储层。
"""
from __future__ import annotations

import logging
import math
import re
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

# 快捷区间：按自然日回溯，最终仍会被「最早影子账快照日」截断。
RANGE_PRESETS: Dict[str, Optional[int]] = {
    "1m": 31,
    "3m": 93,
    "6m": 186,
    "1y": 366,
    "all": None,
}
DEFAULT_RANGE = "3m"

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TRADING_DAYS_PER_YEAR = 252
# 订单分批读取护栏：键集分页，避免 find({}) 一次性把整表载入内存
_ORDER_BATCH_SIZE = 500
_MAX_ORDER_SCAN = 100_000


class OrderScanTruncated(RuntimeError):
    """成交订单数超过安全扫描上限。

    截断后的账单会让成本法净值算错（首笔成交/本金/持仓全部失真），所以这里
    显式失败，绝不静默返回一条残缺的收益曲线。
    """


def shanghai_today() -> str:
    """上海自然日，避免服务器时区导致跨日。"""
    from zstock.common.utils.common_utils import shanghai_now_iso

    return shanghai_now_iso()[:10]


def normalize_weight_code(raw: Any) -> str:
    """与 orders._shadow_weights 同口径：去后缀、补 6 位。"""
    c = str(raw or "").strip().split(".")[0]
    if not c:
        return ""
    return c.zfill(6) if c.isdigit() and len(c) <= 6 else c


def weights_for_date(snapshots: List[Dict[str, Any]], day: str) -> Dict[str, float]:
    """取该交易日生效的权重：最后一个不晚于当日的快照。

    仅供旧调用/旧测试使用（旧影子账口径的 build_nav_series）；主流程已改用
    订单成交账本，不再走这里。
    """
    for snap in reversed(snapshots):
        if snap["trade_date"] <= day:
            return snap["weights"]
    return {}


def _fill_day(fill: Dict[str, Any], doc: Dict[str, Any]) -> str:
    """成交归属交易日（YYYY-MM-DD）：成交时间优先，退到订单日期字段/order_id 前缀。"""
    for key in ("trade_time", "fill_time", "traded_at", "trade_date"):
        raw = fill.get(key)
        if raw:
            s = str(raw)[:10]
            if _DAY_RE.match(s):
                return s
    td = str(doc.get("trade_date") or "")[:10]
    if _DAY_RE.match(td):
        return td
    oid = str(doc.get("order_id") or "")
    m = re.match(r"^(\d{8})", oid)
    if m:
        c = m.group(1)
        return f"{c[:4]}-{c[4:6]}-{c[6:8]}"
    ca = str(doc.get("created_at") or "")[:10]
    if _DAY_RE.match(ca):
        return ca
    return ""


async def _iter_order_batches(
    max_scan: int = _MAX_ORDER_SCAN,
) -> Iterable[Dict[str, Any]]:
    """分批产出订单（经 ``stores.order_store`` 键集分页），超过 ``max_scan`` 抛错。

    历史订单的日期字段不统一（trade_date / created_at / order_id 前缀 /
    fills[].trade_time），无法安全地把日期条件下推而不漏数据，因此全量遍历
    后在 Python 端归一日口径。遍历按 ``_ORDER_BATCH_SIZE`` 键集分页流式进行
    （每批只拉 ``limit`` 条，游标为上一批末条的 ``(created_at, order_id)``），
    不再像旧实现那样一次性把全表拉进内存；累计条数超过 ``max_scan`` 时抛
    ``OrderScanTruncated`` 而不是悄悄截断：被截断的账本会让成本法净值整体
    算错（首笔成交日、本金、持仓都会失真），宁可让调用方显式失败/提示，
    也不能给用户一条静默少数据的曲线。
    """
    from zstock.data_management.stores import order_store

    cursor_created, cursor_id = "", ""
    scanned = 0
    while True:
        remaining = max_scan + 1 - scanned
        limit = min(_ORDER_BATCH_SIZE, remaining)
        rows = await order_store.page_orders(
            after_created=cursor_created, after_id=cursor_id, limit=limit
        )
        if not rows:
            return
        for doc in rows:
            if scanned >= max_scan:
                raise OrderScanTruncated(
                    f"成交订单超过安全扫描上限 {max_scan} 条，已中止合成收益曲线"
                    "（避免用被截断的账本算出错误净值）"
                )
            scanned += 1
            yield doc
        last = rows[-1]
        cursor_created = str(last.get("created_at") or "")
        cursor_id = str(last.get("order_id") or "")
        if len(rows) < limit:
            return


async def load_filled_orders(
    end: str,
    today: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """读实际成交订单，展开为成交流水 ``[{day, code, direction, volume, price}]``。

    只纳入真实成交：fills 明细里 filled_volume>0 的每一笔，或没有 fills 但顶层
    filled_volume>0 的一笔（用顶层 filled_price）。未成交/撤单/拒单（filled_volume=0
    且无 fills）一律跳过。未来日期（> today）的成交不参与。日期字段不统一，
    在 Python 端归一（``_iter_order_batches``）。
    """
    day_limit = (today or end)[:10]
    out: List[Dict[str, Any]] = []
    try:
        async for doc in _iter_order_batches():
            code = normalize_weight_code(
                doc.get("stock_code") or doc.get("code") or doc.get("broker_code")
            )
            direction = str(doc.get("direction") or "").strip().lower()
            if not code or direction not in ("buy", "sell"):
                continue
            fills = [dict(f) for f in (doc.get("fills") or [])]
            used: List[Dict[str, Any]] = []
            for f in fills:
                try:
                    vol = int(f.get("filled_volume") or 0)
                    px = float(f.get("filled_price") or 0.0)
                except (TypeError, ValueError):
                    continue
                if vol > 0 and px > 0:
                    used.append({"day": _fill_day(f, doc), "code": code,
                                 "direction": direction, "volume": vol, "price": px})
            if not used:
                # 没有 fills 明细时，退回顶层成交字段（只算真实成交）
                try:
                    vol = int(doc.get("filled_volume") or 0)
                    px = float(doc.get("filled_price") or 0.0)
                except (TypeError, ValueError):
                    vol, px = 0, 0.0
                if vol > 0 and px > 0:
                    used.append({"day": _fill_day({}, doc), "code": code,
                                 "direction": direction, "volume": vol, "price": px})
            for rec in used:
                if rec["day"] and rec["day"] <= day_limit:
                    out.append(rec)
    except OrderScanTruncated:
        # 订单量超上限：必须让调用方看到，不能伪装成「无成交」或残缺账单
        raise
    except Exception as e:
        logger.error("成交订单读取失败: %s", e)
        return []
    out.sort(key=lambda r: (r["day"], r["code"], r["direction"]))
    return out


async def load_daily_close(
    start: str,
    end: str,
    codes: List[str],
) -> Dict[str, Dict[str, float]]:
    """按日线取收盘价，返回 {交易日: {代码: 收盘价}}（period=D，纯日期）。"""
    if not codes or start > end:
        return {}
    from zstock.data_management.stores import market_store

    docs = await market_store.ohlcv_batch_chunk(
        list(codes), "D", start, end, ["code", "trade_date", "close"]
    )
    out: Dict[str, Dict[str, float]] = {}
    for doc in docs or []:
        day = str(doc.get("trade_date") or "")[:10]
        if not _DAY_RE.match(day):
            continue
        try:
            close = float(doc.get("close") or 0.0)
        except (TypeError, ValueError):
            continue
        if close > 0:
            out.setdefault(day, {})[normalize_weight_code(doc.get("code"))] = close
    return out


def build_nav_from_fills(
    fills: List[Dict[str, Any]],
    close_map: Dict[str, Dict[str, float]],
    dates: List[str],
) -> List[Dict[str, Any]]:
    """按成交重建现金+持仓账本，逐日合成净值（成本法）。

    首笔成交日的净买入（买入额−卖出回款）作为固定本金；买卖只在现金与持仓
    等额转换，不改变净值，只有持仓市值随收盘价变动才驱动净值变化。当日缺
    收盘价的代码沿用最近一次已知收盘价（forward fill），仍无则不计估值。
    """
    if not fills or not dates:
        return []
    by_day: Dict[str, List[Dict[str, Any]]] = {}
    for f in fills:
        by_day.setdefault(f["day"], []).append(f)
    first_day = min(by_day)
    first = by_day[first_day]
    buy_amt = sum(f["volume"] * f["price"] for f in first if f["direction"] == "buy")
    sell_amt = sum(f["volume"] * f["price"] for f in first if f["direction"] == "sell")
    principal = buy_amt - sell_amt
    if principal <= 0:
        principal = buy_amt if buy_amt > 0 else sum(f["volume"] * f["price"] for f in first)
    if principal <= 0:
        return []

    cash = float(principal)
    position: Dict[str, int] = {}
    last_close: Dict[str, float] = {}
    series: List[Dict[str, Any]] = []
    prev_nav = 1.0
    for day in dates:
        for f in by_day.get(day, []):
            amount = f["volume"] * f["price"]
            if f["direction"] == "buy":
                cash -= amount
                position[f["code"]] = position.get(f["code"], 0) + f["volume"]
            else:
                cash += amount
                position[f["code"]] = position.get(f["code"], 0) - f["volume"]
        closes = close_map.get(day) or {}
        holding = 0.0
        for code, shares in position.items():
            if shares <= 0:
                continue
            px = closes.get(code, last_close.get(code, 0.0))
            if px > 0:
                last_close[code] = px
                holding += shares * px
        equity = cash + holding
        nav = equity / principal
        daily = nav / prev_nav - 1.0 if prev_nav > 0 else 0.0
        series.append({"date": day, "nav": round(nav, 8), "daily_return": round(daily, 8)})
        prev_nav = nav
    return series


async def load_shadow_snapshots(end: str) -> List[Dict[str, Any]]:
    """读影子账目标持仓快照，转成 build_nav_series 需要的 [{trade_date, weights}]。

    夜跑在 T 日晚写库、trade_date 标签为下一工作日，故只取标签不晚于 end 的
    快照（未来标签不参与）；按 trade_date 升序返回，供 weights_for_date 取
    「最后一个不晚于当日的快照」。权重按代码归一（去后缀、补 6 位），非正权重忽略。
    """
    from zstock.data_management.stores import shadow_store as shadow_repo

    out: List[Dict[str, Any]] = []
    try:
        docs = await shadow_repo.list_snapshots()
        for doc in docs or []:
            day = str(doc.get("trade_date") or "")[:10]
            if not _DAY_RE.match(day) or day > end:
                continue
            weights: Dict[str, float] = {}
            for h in (doc.get("holdings") or []):
                if not isinstance(h, dict):
                    continue
                code = normalize_weight_code(h.get("code"))
                try:
                    weight = float(h.get("weight") or 0.0)
                except (TypeError, ValueError):
                    continue
                if code and weight > 0:
                    weights[code] = weight
            out.append({"trade_date": day, "weights": weights})
    except Exception as e:
        logger.error("影子账快照读取失败: %s", e)
        return []
    out.sort(key=lambda s: s["trade_date"])
    return out


def _pct_change(doc: Dict[str, Any]) -> Optional[float]:
    """日收益率（小数）。pct_chg 单位是百分数，缺失时用收盘价回退。"""
    for key in ("pct_chg", "pctChg", "change_pct"):
        raw = doc.get(key)
        if raw is None or raw == "":
            continue
        try:
            v = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            return v / 100.0
    try:
        close = float(doc.get("close") or 0.0)
        pre = float(doc.get("preClose") or doc.get("pre_close") or 0.0)
    except (TypeError, ValueError):
        return None
    if close > 0 and pre > 0:
        return close / pre - 1.0
    return None


async def load_daily_returns(
    start: str,
    end: str,
    codes: List[str],
) -> Dict[str, Dict[str, float]]:
    """取区间日线（code/period/trade_date 索引），返回 {交易日: {代码: 日收益}}。"""
    if not codes or start > end:
        return {}
    from zstock.data_management.stores import market_store

    docs = await market_store.ohlcv_batch_chunk(
        list(codes), "D", start, end, ["code", "trade_date", "pct_chg", "close", "pre_close"]
    )
    out: Dict[str, Dict[str, float]] = {}
    for doc in docs or []:
        day = str(doc.get("trade_date") or "")[:10]
        # 行情里混有带时分的分钟线，period 过滤后再兜一层纯日期
        if not _DAY_RE.match(day):
            continue
        r = _pct_change(doc)
        if r is None:
            continue
        code = normalize_weight_code(doc.get("code"))
        if code:
            out.setdefault(day, {})[code] = r
    return out


def build_nav_series(
    dates: List[str],
    returns: Dict[str, Dict[str, float]],
    snapshots: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """合成净值序列。首个交易日作为基准 nav=1，其后按加权日收益累乘。

    单日收益 = Σ(生效权重 × 该代码当日涨跌幅)；权重合计不足 1 的部分视为现金
    （0 收益），行情缺失的代码也按 0 收益处理，不擅自重新归一化权重。
    """
    series: List[Dict[str, Any]] = []
    nav = 1.0
    for i, day in enumerate(dates):
        weights = weights_for_date(snapshots, day)
        day_returns = returns.get(day) or {}
        daily = sum(w * float(day_returns.get(code, 0.0)) for code, w in weights.items())
        if i > 0:
            nav *= 1.0 + daily
        series.append({"date": day, "nav": round(nav, 8), "daily_return": round(daily, 8)})
    return series


def _drawdown_stats(points: List[Dict[str, Any]]) -> Dict[str, Any]:
    peak = -float("inf")
    max_dd = 0.0
    max_dd_date = ""
    longest = 0
    current_underwater = 0
    for p in points:
        peak = max(peak, p["nav"])
        dd = p["nav"] / peak - 1.0 if peak > 0 else 0.0
        p["drawdown"] = round(dd * 100, 6)
        if dd < max_dd:
            max_dd, max_dd_date = dd, p["date"]
        if dd < -1e-9:
            current_underwater += 1
            longest = max(longest, current_underwater)
        else:
            current_underwater = 0
    return {
        "max_drawdown_pct": round(max_dd * 100, 6),
        "max_drawdown_date": max_dd_date,
        "max_drawdown_duration": longest,
    }


def window_series(
    series: List[Dict[str, Any]],
    start: str,
    end: str,
    actual_points: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """裁剪到区间，重新归一到区间首日，并算区间收益/回撤指标。"""
    pts = [dict(p) for p in series if start <= p["date"] <= end]
    if not pts:
        return {"series": [], "metrics": {"trading_days": 0}}
    base = pts[0]["nav"] or 1.0
    actual_by_date = {p["date"]: p["nav"] for p in (actual_points or [])}
    for p in pts:
        p["nav"] = round(p["nav"] / base, 8)
        p["return_pct"] = round((p["nav"] - 1.0) * 100, 6)
        if p["date"] in actual_by_date:
            p["actual_nav"] = actual_by_date[p["date"]]

    stats = _drawdown_stats(pts)
    last = pts[-1]["nav"]
    days = len(pts)
    # 交易日太少时年化会被 252/days 放大到失真（12 天能放大 21 倍），
    # 至少 20 个交易日才给年化，否则前端显示「样本不足」。
    annualized = None
    if days >= 20 and last > 0:
        annualized = round((last ** (_TRADING_DAYS_PER_YEAR / days) - 1.0) * 100, 6)
    daily_returns = [p["daily_return"] for p in pts[1:]]
    metrics: Dict[str, Any] = {
        "start": pts[0]["date"],
        "end": pts[-1]["date"],
        "trading_days": days,
        "total_return_pct": round((last - 1.0) * 100, 6),
        "annualized_return_pct": annualized,
        "best_day_pct": round(max(daily_returns) * 100, 6) if daily_returns else None,
        "worst_day_pct": round(min(daily_returns) * 100, 6) if daily_returns else None,
        **stats,
    }
    return {"series": pts, "metrics": metrics}


async def load_actual_points(start: str, end: str) -> List[Dict[str, Any]]:
    """实盘账户总资产点，归一到区间内首个点（与影子账净值同基准）。"""
    from zstock.data_management.stores import recon_store

    docs = [
        d for d in (await recon_store.all_reconciliations() or [])
        if start <= str(d.get("trade_date") or "")[:10] <= end
    ]
    out: List[Dict[str, Any]] = []
    for doc in docs:
        day = str(doc.get("trade_date") or "")[:10]
        try:
            value = float(((doc.get("shadow_tracking") or {}).get("total_value")) or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if _DAY_RE.match(day) and value > 0:
            out.append({"date": day, "total_value": round(value, 2), "generated_at": doc.get("generated_at")})
    if not out:
        return []
    base = out[0]["total_value"]
    for p in out:
        p["nav"] = round(p["total_value"] / base, 8)
    return out


def filter_actual_points(
    actual_points: List[Dict[str, Any]],
    dates: List[str],
) -> List[Dict[str, Any]]:
    """挑出能挂到净值曲线交易日上的实盘点（用于给 series 写 actual_nav）。

    非交易日（周末/节假日）也可能跑一次盘后复盘并记下 total_value，曲线没有
    对应的 X 轴位置，这部分由 continuous_chart_series 在连续自然日轴上补成散点行，不再丢弃。
    过滤后重新归一到保留下来的第一个点。
    """
    on_curve = set(dates)
    pts = [dict(p) for p in (actual_points or []) if p.get("date") in on_curve]
    if not pts:
        return []
    base = pts[0]["total_value"] or 1.0
    for p in pts:
        p["nav"] = round(p["total_value"] / base, 8)
    return pts


_MAX_CALENDAR_DAYS = 1500


async def load_trade_calendar(start: str, end: str) -> List[str]:
    """读真实交易日历（factor_market.trade_date），用于区分休市日与交易日缺行情。

    日历只覆盖已同步到的交易日；更晚的日期由 continuous_chart_series 按工作日推断。
    读取失败返回空列表，不打断曲线。
    """
    from zstock.data_management.stores import factor_store

    try:
        dates = await factor_store.market_trade_dates(start, end)
        return sorted({d for d in (dates or []) if _DAY_RE.match(str(d))})
    except Exception as e:
        logger.error("交易日历读取失败: %s", e)
        return []


def continuous_chart_series(
    series: List[Dict[str, Any]],
    actual_points: List[Dict[str, Any]],
    start: str,
    end: str,
    trade_calendar: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """图表数据：把 X 轴按自然日连续展开（含周末/节假日），并按日期挂实盘点。

    每个自然日按三类标注，避免把「交易日但当日行情未入库」误标成休市：
    - ``day_type='trading'``：有净值行情的交易日（``is_trading=True``, ``data_ready=True``）；
    - ``day_type='pending'``：交易日但当日行情尚未就绪/尚未收盘（``is_trading=True``,
      ``data_ready=False``），例如盘中或 20:00 夜跑同步前的当天；
    - ``day_type='closed'``：周末/法定节假日休市（``is_trading=False``, ``data_ready=False``）。

    只有休市日（``closed``）沿用**前一交易日**的 nav/return_pct/drawdown（标 ``carried=True``，
    daily_return 记 0），组合净值在非交易日天然不变；交易日但当日行情尚未就绪（``pending``，
    例如 18:00 盘后任务跑完之前的当天）**不沿用前值**，nav/daily_return/return_pct/drawdown
    一律为 ``None``——当日数据未出就是没有数据，红线止于最后一个有行情的交易日，不能把
    昨天的净值伪装成今天的（2026-12-30 用户反馈：09:19 就显示当天收益，实为沿用前一日）。
    实盘资产 actual_nav 同样只在休市日沿用前一交易日记录值（标 actual_carried=True），
    交易日未取到记录则缺省不补。
    交易日判定优先用真实交易日历（factor_market 日历 + 行情日），日历覆盖截止日之后
    的日期按周一~周五推断（与系统调度口径一致）；日历覆盖窗口内不在日历上的日期
    （含法定节假日）视为休市。实盘资产记录一条都不丢，逐日挂 ``actual_nav``，
    保证橙点数 == 指标计数；``metrics`` 仍在有行情的交易日序列上算，不受展开影响。
    跨度过大时（如快照积累多年后的 all）退回稀疏轴，避免生成上千个图表行。
    """
    by_date = {p["date"]: dict(p) for p in series}
    actual_by_date = {p["date"]: p for p in (actual_points or [])}
    known = set(by_date)
    for d in (trade_calendar or []):
        day = str(d)[:10]
        if _DAY_RE.match(day):
            known.add(day)
    calendar_end = max(known) if known else ""
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)

    def _day_type(day: str, cur: date) -> str:
        if day in by_date:
            return "trading"
        if day in known:
            # 日历已覆盖窗口内的交易日（即使本组合当日缺行情）：行情未就绪，不是休市。
            return "pending"
        if day > calendar_end and cur.weekday() < 5:
            # 超出因子日历覆盖上限的工作日：先查进程内 A 股交易日历缓存（含法定节假日，
            # 零网络 IO）。缓存明确判休市（False）→ closed，避免元旦/春节等工作日节假日
            # 被标成「交易日·行情未就绪」（误画浅黄带、实盘橙线在该日断值）；
            # 明确是交易日或缓存不可用（None）→ 仍按 pending 保守处理。
            status = None
            try:
                from zstock.common.utils.common_utils import trading_day_status_cached

                status = trading_day_status_cached(day)
            except Exception:
                status = None
            if status is False:
                return "closed"
            return "pending"
        return "closed"

    if (d1 - d0).days > _MAX_CALENDAR_DAYS:
        # 退化：只保留交易日 + 非交易日的实盘点补行
        extra = [
            {"date": p["date"], "nav": None, "daily_return": None,
             "return_pct": None, "drawdown": None, "actual_nav": p["nav"],
             "day_type": "closed", "is_trading": False, "data_ready": False}
            for p in (actual_points or []) if p.get("date") not in by_date
        ]
        rows = sorted(list(by_date.values()) + extra, key=lambda x: x["date"])
        for row in rows:
            row.setdefault("day_type", "trading")
            row.setdefault("is_trading", True)
            row.setdefault("data_ready", True)
        return rows

    rows: List[Dict[str, Any]] = []
    last: Optional[Dict[str, Any]] = None
    # 2026-12-29：实盘资产在休市日（周末/节假日）沿用前一交易日收盘的实盘记录值，
    # 与净值曲线在休市日保持水平段的做法一致（此前只有 nav 延续，橙线在周末断值）。
    # 仅对 day_type=closed 补齐，交易日但尚未取到实盘记录的日期保持缺省，不伪造。
    last_actual: Optional[float] = None
    cur = d0
    while cur <= d1:
        day = cur.isoformat()
        dtype = _day_type(day, cur)
        if day in by_date:
            row = by_date[day]
            last = row
        elif dtype == "closed" and last is not None:
            # 休市日：净值天然不变，沿用前一交易日值（水平段），标 carried 便于前端/排查区分。
            row = {
                "date": day,
                "nav": last["nav"],
                "daily_return": 0.0,
                "return_pct": last["return_pct"],
                "drawdown": last["drawdown"],
                "carried": True,
            }
        else:
            # 交易日但当日行情尚未就绪（pending）：不沿用前值，当日就是没有净值数据。
            row = {
                "date": day,
                "nav": None,
                "daily_return": None,
                "return_pct": None,
                "drawdown": None,
            }
        row["day_type"] = dtype
        row["is_trading"] = dtype != "closed"
        row["data_ready"] = dtype == "trading"
        if day in actual_by_date:
            row["actual_nav"] = actual_by_date[day]["nav"]
            last_actual = row["actual_nav"]
        elif dtype == "closed" and last_actual is not None:
            row["actual_nav"] = last_actual
            row["actual_carried"] = True
        rows.append(row)
        cur += timedelta(days=1)
    return rows


async def build_performance(range_key: str = DEFAULT_RANGE) -> Dict[str, Any]:
    """API 入口：返回区间内的净值/回撤序列与指标，异常收敛不打断页面。

    数据源是 orders 表的实际成交订单（成本法重建账户账本），不再是影子账
    目标持仓。无成交时返回 available=False，不虚构收益。
    """
    key = range_key if range_key in RANGE_PRESETS else DEFAULT_RANGE
    today = shanghai_today()
    end = today

    # 先读实际成交流水（不按 start 截断，先拿到首笔成交日再定区间起点）
    try:
        fills = await load_filled_orders(end, today=today)
    except OrderScanTruncated as e:
        logger.error("收益曲线合成中止：%s", e)
        return {
            "available": False, "range": key, "start": None, "end": today,
            "error": str(e), "series": [], "actual_points": [],
            "metrics": {"trading_days": 0},
        }
    if not fills:
        return {
            "available": False, "range": key, "start": None, "end": today,
            "error": "暂无实际成交订单，无法合成净值曲线",
            "series": [], "actual_points": [], "metrics": {"trading_days": 0},
        }
    first_fill_day = min(f["day"] for f in fills if f["day"])

    span = RANGE_PRESETS[key]
    requested_start = (date.fromisoformat(today) - timedelta(days=span - 1)).isoformat() if span else None
    range_clipped = requested_start is not None and requested_start < first_fill_day
    start = max(requested_start or first_fill_day, first_fill_day)

    # 只保留区间内的成交，确定涉及的代码
    fills = [f for f in fills if f["day"] >= start]
    codes = sorted({f["code"] for f in fills})
    try:
        close_map = await load_daily_close(start, end, codes)
        actual_points = await load_actual_points(start, end)
        trade_calendar = await load_trade_calendar(start, end)
    except Exception as e:
        logger.error("收益曲线读取行情/实盘点失败: %s", e)
        return {
            "available": False, "range": key, "start": start, "end": end,
            "error": str(e)[:300], "series": [], "actual_points": [],
            "metrics": {"trading_days": 0},
        }

    # 交易日序列 = 有收盘行情的交易日（区间内、首笔成交日之后）
    dates = sorted(d for d in close_map if start <= d <= end)
    nav_series = build_nav_from_fills(fills, close_map, dates)
    # 实盘对照点直接挂到区间行上（与 chart_series/橙点同一份 nav、同一基准），
    # 不再经 filter_actual_points 二次换基，避免 series 与图表基准不一致。
    window = window_series(nav_series, start, end, actual_points)
    metrics = window["metrics"]
    if actual_points:
        metrics["actual_points"] = len(actual_points)
        metrics["actual_total_return_pct"] = round((actual_points[-1]["nav"] - 1.0) * 100, 6)
        metrics["actual_latest_value"] = actual_points[-1]["total_value"]
        metrics["actual_base_date"] = actual_points[0]["date"]
    else:
        metrics["actual_points"] = 0
        metrics["actual_total_return_pct"] = None
        metrics["actual_latest_value"] = None
        metrics["actual_base_date"] = None

    # 净值曲线为空时不生成 chart_series：否则自然日轴仍带 actual_nav 行，前端会画出
    # 一条「只有橙线、没有红线、交易日 0 天」的错图（红线整条消失）。
    chart_series = (
        continuous_chart_series(
            window["series"], actual_points, start, end,
            trade_calendar=set(dates) | set(trade_calendar),
        )
        if window["series"]
        else []
    )
    return {
        "available": bool(window["series"]),
        "range": key,
        "start": start,
        "end": end,
        # 前端兼容字段：语义已从影子账快照起点改为首笔成交日
        "shadow_start": first_fill_day,
        "range_clipped": range_clipped,
        "snapshot_count": len(fills),  # 成交笔数
        "source": "实际成交订单：按成交价成本法重建账户净值（现金+持仓×收盘价）",
        "actual_note": "实盘资产归一到区间内首个 18:00 记录点，未扣除出入金",
        "actual_base_date": actual_points[0]["date"] if actual_points else None,
        "series": window["series"],
        # 专供图表：自然日连续轴（休市/交易但未就绪日均水平延续），橙点数 == 指标计数
        "chart_series": chart_series,
        "actual_points": actual_points,
        "metrics": metrics,
        "error": None if window["series"] else "所选区间暂无行情数据",
    }


async def build_shadow_performance(range_key: str = DEFAULT_RANGE) -> Dict[str, Any]:
    """影子账页收益曲线：按每日目标权重 × 个股当日涨跌幅累乘（目标组合口径）。

    与订单页的唯一区别是数据源：这里读 shadow_snapshots 的目标持仓
    快照，模拟「如果按影子账目标持有」的收益；订单页读 orders 的实际
    成交订单、按成交价成本法重建账户账本。两者共用区间裁剪/回撤指标/连续
    自然日图表轴，实盘资产对照点也沿用同一口径（独立数据源，不参与净值合成）。
    """
    key = range_key if range_key in RANGE_PRESETS else DEFAULT_RANGE
    today = shanghai_today()
    end = today

    snapshots = await load_shadow_snapshots(end)
    if not snapshots:
        return {
            "available": False, "range": key, "start": None, "end": end,
            "error": "暂无影子账快照，无法合成目标组合净值曲线",
            "series": [], "chart_series": [], "actual_points": [],
            "metrics": {"trading_days": 0},
        }
    first_day = snapshots[0]["trade_date"]

    span = RANGE_PRESETS[key]
    requested_start = (date.fromisoformat(today) - timedelta(days=span - 1)).isoformat() if span else None
    range_clipped = requested_start is not None and requested_start < first_day
    start = max(requested_start or first_day, first_day)
    snapshots = [s for s in snapshots if s["trade_date"] >= start]
    if not snapshots:
        # 区间内一份快照都没有（夜跑长期未生成 / 所选区间晚于最后一份快照）：
        # 明确报错。不能落进下面的「空仓平线」分支——那会把「没有数据」伪装成 0% 收益。
        return {
            "available": False, "range": key, "start": start, "end": end,
            "shadow_start": first_day, "range_clipped": range_clipped,
            "error": "所选区间内没有影子账快照（夜间任务尚未生成区间内快照）",
            "series": [], "chart_series": [], "actual_points": [],
            "metrics": {"trading_days": 0},
        }
    codes = sorted({code for s in snapshots for code in s["weights"]})
    try:
        returns = await load_daily_returns(start, end, codes)
        actual_points = await load_actual_points(start, end)
        trade_calendar = await load_trade_calendar(start, end)
    except Exception as e:
        logger.error("影子账收益曲线读取行情/实盘点失败: %s", e)
        return {
            "available": False, "range": key, "start": start, "end": end,
            "error": str(e)[:300], "series": [], "chart_series": [],
            "actual_points": [], "metrics": {"trading_days": 0},
        }

    dates = sorted(d for d in returns if start <= d <= end)
    if not dates and not codes:
        # 区间内快照都在、但目标持仓全为现金（快照空仓 / 权重全 <=0）：没有任何个股行情
        # 可读，但组合净值应是 0% 水平线而不是「无数据」——否则 window.series 为空，红线整条消失。
        dates = sorted(d for d in (trade_calendar or []) if start <= d <= end)
        if not dates:
            dates = [start]
    nav_series = build_nav_series(dates, returns, snapshots)
    # 实盘对照点直接挂到区间行上（与 chart_series/橙点同一份 nav、同一基准），
    # 不再经 filter_actual_points 二次换基，避免 series 与图表基准不一致。
    window = window_series(nav_series, start, end, actual_points)
    metrics = window["metrics"]
    if actual_points:
        metrics["actual_points"] = len(actual_points)
        metrics["actual_total_return_pct"] = round((actual_points[-1]["nav"] - 1.0) * 100, 6)
        metrics["actual_latest_value"] = actual_points[-1]["total_value"]
        metrics["actual_base_date"] = actual_points[0]["date"]
    else:
        metrics["actual_points"] = 0
        metrics["actual_total_return_pct"] = None
        metrics["actual_latest_value"] = None
        metrics["actual_base_date"] = None

    # 净值曲线为空时不生成 chart_series：否则自然日轴仍会带上 actual_nav 行，前端会画出
    # 一条「只有橙线、没有红线、交易日 0 天」的错图。
    chart_series = (
        continuous_chart_series(
            window["series"], actual_points, start, end,
            trade_calendar=set(dates) | set(trade_calendar),
        )
        if window["series"]
        else []
    )
    if window["series"]:
        err = None
    elif codes and not dates:
        err = "所选区间内目标持仓代码缺少日线行情，无法合成净值曲线"
    else:
        err = "所选区间暂无行情数据"
    return {
        "available": bool(window["series"]),
        "range": key,
        "start": start,
        "end": end,
        "shadow_start": first_day,
        "range_clipped": range_clipped,
        "snapshot_count": len(snapshots),
        "source": "影子账目标组合：按每日目标权重 × 个股当日涨跌幅累乘（权重不足 1 视为现金）",
        "actual_note": "实盘资产归一到区间内首个 18:00 记录点，未扣除出入金",
        "actual_base_date": actual_points[0]["date"] if actual_points else None,
        "series": window["series"],
        "chart_series": chart_series,
        "actual_points": actual_points,
        "metrics": metrics,
        "error": err,
    }
