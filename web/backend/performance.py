"""订单页收益曲线：影子账目标组合净值 + 实盘资产对照点。

口径（与用户确认的「影子账净值 + 实盘点」一致）：

- 订单表只有委托/成交金额，没有成本基准，算不出已实现盈亏曲线；真正的
  组合收益来源是每日影子账目标持仓（``shadow/<交易日>.json`` 的 holdings 权重）。
- 用 ``zstock_ohlcv`` 日线 ``pct_chg`` 按当日生效的影子账权重加权合成日收益，
  累乘成净值，再算累计收益率、回撤曲线与最大回撤。快照按交易日生效，
  换仓日之前沿用上一份快照的权重。
- ``daily_reconciliation.shadow_tracking.total_value`` 是 18:00 记下的实盘
  账户总资产，只有交易日才有、从 2026-12-18 开始积累。归一到区间内首个
  实盘点后叠加展示，用于和影子账净值对照（注意未扣除出入金）。

净值起点是最早一份影子账快照日：在那之前没有目标持仓定义，不做虚拟回放。
所有计算走纯 Python，不依赖 pandas，便于单测用内存 FakeDB 与临时快照目录。
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from web.backend.routers.shadow import SHADOW_DIR

logger = logging.getLogger(__name__)

COL_OHLCV = "zstock_ohlcv"
COL_RECON = "daily_reconciliation"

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


def load_shadow_snapshots(
    shadow_dir: Optional[Any] = None,
    today: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """读影子账快照，返回按交易日升序的 ``[{trade_date, weights}]``。

    未来日期的快照（例如夜跑提前生成的下一工作日）不参与，避免把还没生效的
    目标持仓算进历史收益。
    """
    directory = shadow_dir or SHADOW_DIR
    day = (today or shanghai_today())[:10]
    out: List[Dict[str, Any]] = []
    try:
        files = sorted(directory.glob("*.json"), key=lambda p: p.stem)
    except OSError as e:
        logger.warning("影子账快照目录不可读 %s: %s", directory, e)
        return out
    for path in files:
        stem = path.stem[:10]
        if not _DAY_RE.match(stem) or stem > day:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            weights: Dict[str, float] = {}
            for h in payload.get("holdings") or []:
                code = normalize_weight_code(h.get("code"))
                if not code:
                    continue
                weights[code] = float(h.get("weight") or 0.0)
            if weights:
                out.append({"trade_date": stem, "weights": weights})
        except Exception as e:  # 单个坏文件不影响整体
            logger.warning("读取影子账快照 %s 失败: %s", path.name, e)
    return out


def weights_for_date(snapshots: List[Dict[str, Any]], day: str) -> Dict[str, float]:
    """取该交易日生效的权重：最后一个不晚于当日的快照。"""
    for snap in reversed(snapshots):
        if snap["trade_date"] <= day:
            return snap["weights"]
    return {}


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
    db: Any,
    start: str,
    end: str,
    codes: List[str],
) -> Dict[str, Dict[str, float]]:
    """按命中 ``code_period_date`` 索引的条件取日线，返回 {交易日: {代码: 日收益}}。"""
    if not codes or start > end:
        return {}
    cursor = db[COL_OHLCV].find(
        {"code": {"$in": codes}, "period": "D", "trade_date": {"$gte": start, "$lte": end}},
        {"code": 1, "trade_date": 1, "pct_chg": 1, "close": 1, "preClose": 1, "_id": 0},
    )
    out: Dict[str, Dict[str, float]] = {}
    async for doc in cursor:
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


async def load_actual_points(db: Any, start: str, end: str) -> List[Dict[str, Any]]:
    """实盘账户总资产点，归一到区间内首个点（与影子账净值同基准）。"""
    cursor = db[COL_RECON].find(
        {"trade_date": {"$gte": start, "$lte": end}}
    ).sort("trade_date", 1)
    docs = await cursor.to_list(length=None)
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


def continuous_chart_series(
    series: List[Dict[str, Any]],
    actual_points: List[Dict[str, Any]],
    start: str,
    end: str,
) -> List[Dict[str, Any]]:
    """图表数据：把 X 轴按自然日连续展开（含周末/节假日），并按日期挂实盘点。

    - 交易日行用净值序列原值，标 ``is_trading=True``；
    - 休市日行沿用**前一交易日**的 nav/return_pct/drawdown（组合无行情、净值不变），
      因此曲线在休市日呈水平段而非断开，时间轴与视觉都连续；daily_return 记 0；
    - 实盘资产记录一条都不丢，逐日挂 ``actual_nav``，保证橙点数 == 指标计数；
    - ``metrics`` 仍在交易日序列上算，不受自然日展开影响。
    跨度过大时（如快照积累多年后的 all）退回稀疏轴，避免生成上千个图表行。
    """
    by_date = {p["date"]: dict(p) for p in series}
    actual_by_date = {p["date"]: p for p in (actual_points or [])}
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    if (d1 - d0).days > _MAX_CALENDAR_DAYS:
        # 退化：只保留交易日 + 非交易日的实盘点补行
        extra = [
            {"date": p["date"], "nav": None, "daily_return": None,
             "return_pct": None, "drawdown": None, "actual_nav": p["nav"],
             "is_trading": False}
            for p in (actual_points or []) if p.get("date") not in by_date
        ]
        return sorted(list(by_date.values()) + extra, key=lambda x: x["date"])

    rows: List[Dict[str, Any]] = []
    last: Optional[Dict[str, Any]] = None
    cur = d0
    while cur <= d1:
        day = cur.isoformat()
        if day in by_date:
            row = by_date[day]
            row["is_trading"] = True
            last = row
        else:
            row = {
                "date": day,
                "nav": last["nav"] if last else None,
                "daily_return": 0.0 if last else None,
                "return_pct": last["return_pct"] if last else None,
                "drawdown": last["drawdown"] if last else None,
                "is_trading": False,
            }
        if day in actual_by_date:
            row["actual_nav"] = actual_by_date[day]["nav"]
        rows.append(row)
        cur += timedelta(days=1)
    return rows


async def build_performance(db: Any, range_key: str = DEFAULT_RANGE) -> Dict[str, Any]:
    """API 入口：返回区间内的净值/回撤序列与指标，异常收敛不打断页面。"""
    key = range_key if range_key in RANGE_PRESETS else DEFAULT_RANGE
    today = shanghai_today()
    snapshots = load_shadow_snapshots(today=today)
    if not snapshots:
        return {
            "available": False, "range": key, "start": None, "end": today,
            "error": "暂无影子账快照，无法合成净值曲线",
            "series": [], "actual_points": [], "metrics": {"trading_days": 0},
        }
    first_snap = snapshots[0]["trade_date"]
    span = RANGE_PRESETS[key]
    requested_start = (date.fromisoformat(today) - timedelta(days=span - 1)).isoformat() if span else None
    range_clipped = requested_start is not None and requested_start < first_snap
    start = max(requested_start or first_snap, first_snap)
    end = today

    codes = sorted({c for s in snapshots for c in s["weights"]})
    try:
        returns = await load_daily_returns(db, start, end, codes)
        actual_points = await load_actual_points(db, start, end)
    except Exception as e:
        logger.warning("收益曲线读取行情/实盘点失败: %s", e)
        return {
            "available": False, "range": key, "start": start, "end": end,
            "error": str(e)[:300], "series": [], "actual_points": [],
            "metrics": {"trading_days": 0},
        }

    dates = sorted(returns)
    # 只有快照生效日之后的交易日才算目标组合收益
    dates = [d for d in dates if d >= first_snap]
    # 曲线交易日上的实盘点挂到对应行；非交易日记录不丢弃，由连续自然日图表轴补成散点。
    curve_actual = filter_actual_points(actual_points, dates)
    nav_series = build_nav_series(dates, returns, snapshots)
    window = window_series(nav_series, start, end, curve_actual)
    metrics = window["metrics"]
    if actual_points:
        metrics["actual_points"] = len(actual_points)
        metrics["actual_total_return_pct"] = round((actual_points[-1]["nav"] - 1.0) * 100, 6)
        metrics["actual_latest_value"] = actual_points[-1]["total_value"]
    else:
        metrics["actual_points"] = 0
        metrics["actual_total_return_pct"] = None
        metrics["actual_latest_value"] = None

    return {
        "available": bool(window["series"]),
        "range": key,
        "start": start,
        "end": end,
        "shadow_start": first_snap,
        "range_clipped": range_clipped,
        "snapshot_count": len(snapshots),
        "source": "影子账目标组合：每日生效持仓权重 × 日线涨跌幅合成净值",
        "actual_note": "实盘资产归一到区间内首个 18:00 记录点，未扣除出入金",
        "series": window["series"],
        # 专供图表：自然日连续轴（休市日水平延续），橙点数 == 指标计数
        "chart_series": continuous_chart_series(window["series"], actual_points, start, end),
        "actual_points": actual_points,
        "metrics": metrics,
        "error": None if window["series"] else "所选区间暂无行情数据",
    }
