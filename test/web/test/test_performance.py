"""订单页收益曲线 UT：实际成交订单成本法净值、区间裁剪、回撤、实盘点与 API。

Mongo 用内存 FakeDB 顶掉，不碰真实库、不碰策略逻辑。2026-12-19 按用户要求
把收益口径从「影子账目标持仓」改为「实际成交订单成本法」。
"""
from __future__ import annotations

import asyncio

import pytest

from web.backend import performance as perf
from web.backend.routers import performance as router


class _Cursor:
    def __init__(self, docs, query=None):
        self.docs = [dict(d) for d in docs if _matches(d, query or {})]

    def sort(self, key=None, direction=1, *args, **kwargs):
        if args and isinstance(args[0], str):
            key, direction = args[0], args[1] if len(args) > 1 else 1
        if key:
            self.docs.sort(key=lambda d: str(d.get(key) or ""), reverse=direction == -1)
        return self

    def limit(self, n):
        self.docs = self.docs[:n]
        return self

    def __iter__(self):  # 真实 pymongo cursor 同时支持同步/异步迭代
        return iter(self.docs)

    async def to_list(self, length=None):
        return [dict(d) for d in self.docs]

    def __aiter__(self):
        async def gen():
            for d in self.docs:
                yield d
        return gen()


class _Collection:
    def __init__(self, docs=None):
        self.docs = [dict(d) for d in (docs or [])]
        self.queries = []

    def find(self, query=None, projection=None):
        self.queries.append(query or {})
        return _Cursor(self.docs, query)


class _DB:
    def __init__(self, **collections):
        self.cols = {name: _Collection(docs) for name, docs in collections.items()}

    def __getitem__(self, name):
        return self.cols.setdefault(name, _Collection())


def _matches(doc, query):
    for key, cond in query.items():
        val = doc.get(key)
        if isinstance(cond, dict):
            if "$in" in cond and val not in cond["$in"]:
                return False
            if "$gte" in cond and not (val is not None and str(val) >= str(cond["$gte"])):
                return False
            if "$lte" in cond and not (val is not None and str(val) <= str(cond["$lte"])):
                return False
        elif val != cond:
            return False
    return True


def _row(day, code, close, pct=0.0, period="D"):
    return {"code": code, "trade_date": day, "period": period,
            "pct_chg": pct, "close": close, "preClose": close}


@pytest.fixture
def ohlcv_docs():
    """三个交易日的收盘价，用于成本法持仓估值。"""
    return [
        _row("2026-12-03", "511090", 10.0, 1.0),
        _row("2026-12-04", "511090", 11.0, 2.0),
        _row("2026-12-05", "511090", 10.0, -1.0),
        _row("2026-12-05 14:55:00", "511090", 99.0, 99.0, period="1m"),  # 分钟线不算
    ]


def _buy(day, code, vol, px, oid=None, **extra):
    doc = {"order_id": oid or f"{day.replace('-', '')}-{code}-B", "stock_code": code,
           "direction": "buy", "filled_volume": vol, "filled_price": px,
           "trade_date": day, "status": "filled"}
    doc.update(extra)
    return doc


def _sell(day, code, vol, px, oid=None, **extra):
    doc = {"order_id": oid or f"{day.replace('-', '')}-{code}-S", "stock_code": code,
           "direction": "sell", "filled_volume": vol, "filled_price": px,
           "trade_date": day, "status": "filled"}
    doc.update(extra)
    return doc


# ---- 代码归一化 / 日线读取（保留） -------------------------------------------
def test_normalize_weight_code():
    assert perf.normalize_weight_code("600519.SH") == "600519"
    assert perf.normalize_weight_code("1234") == "001234"
    assert perf.normalize_weight_code("") == ""


def test_pct_change_units_and_fallback():
    assert perf._pct_change({"pct_chg": -0.4}) == pytest.approx(-0.004)
    assert perf._pct_change({"pct_chg": "", "close": 110, "preClose": 100}) == pytest.approx(0.1)
    assert perf._pct_change({"pct_chg": "not-a-number", "close": 0, "preClose": 0}) is None
    assert perf._pct_change({}) is None


def test_load_daily_returns_filters_intraday_and_groups(ohlcv_docs):
    db = _DB(zstock_ohlcv=ohlcv_docs)
    out = asyncio.run(perf.load_daily_returns(db, "2026-12-03", "2026-12-05", ["511090"]))
    assert sorted(out) == ["2026-12-03", "2026-12-04", "2026-12-05"]
    assert out["2026-12-03"]["511090"] == pytest.approx(0.01)
    assert "511090" in out["2026-12-05"] and len(out["2026-12-05"]) == 1
    q = db["zstock_ohlcv"].queries[0]
    assert q["period"] == "D" and "$in" in q["code"] and "$gte" in q["trade_date"]
    assert asyncio.run(perf.load_daily_returns(db, "2026-12-03", "2026-12-05", [])) == {}


def test_load_daily_close_filters_intraday(ohlcv_docs):
    db = _DB(zstock_ohlcv=ohlcv_docs)
    out = asyncio.run(perf.load_daily_close(db, "2026-12-03", "2026-12-05", ["511090"]))
    assert sorted(out) == ["2026-12-03", "2026-12-04", "2026-12-05"]
    assert out["2026-12-04"]["511090"] == 11.0


# ---- 成交流水读取 ------------------------------------------------------------
def test_load_filled_orders_only_real_fills():
    db = _DB(zstock_orders=[
        _buy("2026-12-03", "511090", 100, 10.0),          # 顶层成交字段
        {"order_id": "20261203-511260-B", "stock_code": "511260.SH", "direction": "buy",
         "volume": 500, "filled_volume": 0, "status": "created", "trade_date": "2026-12-03"},
        {"order_id": "20261203-511520-B", "stock_code": "511520", "direction": "buy",
         "status": "rejected", "trade_date": "2026-12-03"},
        _buy("2026-12-21", "511090", 10, 10.0),           # 未来成交，不参与
    ])
    out = asyncio.run(perf.load_filled_orders(db, "2026-12-18", today="2026-12-18"))
    assert len(out) == 1
    assert out[0]["code"] == "511090" and out[0]["volume"] == 100 and out[0]["day"] == "2026-12-03"


def test_load_filled_orders_expands_fills_and_normalizes_code():
    db = _DB(zstock_orders=[{
        "order_id": "20261203-511090-B", "stock_code": "511090.SH", "direction": "buy",
        "status": "filled", "trade_date": "2026-12-03",
        "fills": [
            {"filled_volume": 60, "filled_price": 10.0, "trade_time": "2026-12-03T10:00:00+08:00"},
            {"filled_volume": 40, "filled_price": 10.1, "trade_time": "2026-12-03T11:00:00+08:00"},
        ],
    }])
    out = asyncio.run(perf.load_filled_orders(db, "2026-12-18", today="2026-12-18"))
    assert len(out) == 2
    assert all(r["code"] == "511090" for r in out)
    assert sorted(r["volume"] for r in out) == [40, 60]
    assert all(r["day"] == "2026-12-03" for r in out)


def test_load_filled_orders_falls_back_to_order_id_date():
    db = _DB(zstock_orders=[{
        "order_id": "20261203-511090-B", "stock_code": "511090", "direction": "buy",
        "filled_volume": 100, "filled_price": 10.0, "status": "filled",
        # 无 trade_date / created_at，靠 order_id 前缀取交易日
    }])
    out = asyncio.run(perf.load_filled_orders(db, "2026-12-18", today="2026-12-18"))
    assert len(out) == 1 and out[0]["day"] == "2026-12-03"


def test_iter_order_batches_pages_by_id_without_duplicates():
    """订单按 _id 键集分批读取：不重复、不漏读；超上限时显式报错而不是静默截断。"""
    docs = [{"_id": i, "trade_date": "2026-12-03"} for i in range(1, 8)]

    class _BatchCursor:
        def __init__(self, rows):
            self.docs = rows

        def sort(self, key, direction=1):
            assert key == "_id" and direction == 1
            self.docs.sort(key=lambda d: d["_id"], reverse=direction == -1)
            return self

        def limit(self, n):
            self.docs = self.docs[:n]
            return self

        def __aiter__(self):
            async def gen():
                for d in self.docs:
                    yield d
            return gen()

    class _BatchCol:
        def __init__(self):
            self.queries = []

        def find(self, q=None):
            self.queries.append(q or {})
            gt = (q or {}).get("_id", {}).get("$gt")
            return _BatchCursor([d for d in docs if gt is None or d["_id"] > gt])

    async def _collect(col, **kwargs):
        return [d async for d in perf._iter_order_batches(col, **kwargs)]

    col = _BatchCol()
    out = asyncio.run(_collect(col, batch_size=3, max_scan=100))
    assert [d["_id"] for d in out] == list(range(1, 8))
    assert col.queries == [{}, {"_id": {"$gt": 3}}, {"_id": {"$gt": 6}}]

    # 恰好等于上限：探针确认没有更多文档，不误报截断
    col3 = _BatchCol()
    exact = asyncio.run(_collect(col3, batch_size=3, max_scan=7))
    assert [d["_id"] for d in exact] == list(range(1, 8))

    # 超过上限：显式抛错，绝不静默返回「只剩最旧几条」的残缺账单
    col2 = _BatchCol()
    with pytest.raises(perf.OrderScanTruncated) as ei:
        asyncio.run(_collect(col2, batch_size=2, max_scan=4))
    assert "4" in str(ei.value)


# ---- 成本法净值合成 ----------------------------------------------------------
def test_build_nav_from_fills_buy_then_price_move():
    fills = [{"day": "2026-12-03", "code": "511090", "direction": "buy", "volume": 100, "price": 10.0}]
    close = {"2026-12-03": {"511090": 10.0}, "2026-12-04": {"511090": 11.0},
             "2026-12-05": {"511090": 10.0}}
    series = perf.build_nav_from_fills(fills, close, ["2026-12-03", "2026-12-04", "2026-12-05"])
    # 首日买入 nav=1；次日 +10%；第三日 -1/11 ≈ -9.09%
    assert [round(p["nav"], 6) for p in series] == [1.0, 1.1, pytest.approx(1.0, abs=1e-6)]
    assert series[1]["daily_return"] == pytest.approx(0.1)
    assert series[2]["daily_return"] == pytest.approx(-1 / 11, abs=1e-6)


def test_build_nav_from_fills_sell_realizes_gain():
    fills = [
        {"day": "2026-12-03", "code": "511090", "direction": "buy", "volume": 100, "price": 10.0},
        {"day": "2026-12-04", "code": "511090", "direction": "sell", "volume": 100, "price": 12.0},
    ]
    close = {"2026-12-03": {"511090": 10.0}, "2026-12-04": {"511090": 12.0},
             "2026-12-05": {"511090": 12.0}}
    series = perf.build_nav_from_fills(fills, close, ["2026-12-03", "2026-12-04", "2026-12-05"])
    # 买入 1000 本金，卖出回款 1200 → nav 1.2，之后空仓保持不变
    assert [round(p["nav"], 6) for p in series] == [1.0, 1.2, 1.2]
    assert series[2]["daily_return"] == 0.0


def test_build_nav_from_fills_buy_itself_does_not_change_nav():
    """买卖只是现金↔持仓等额转换，不应改变净值；只有价差驱动。"""
    fills = [
        {"day": "2026-12-03", "code": "511090", "direction": "buy", "volume": 100, "price": 10.0},
        {"day": "2026-12-04", "code": "511090", "direction": "buy", "volume": 100, "price": 11.0},
    ]
    close = {"2026-12-03": {"511090": 10.0}, "2026-12-04": {"511090": 11.0}}
    series = perf.build_nav_from_fills(fills, close, ["2026-12-03", "2026-12-04"])
    # 加仓本身不改变净值：第二日 nav=1.1 完全来自首日持仓从 10 涨到 11 的浮盈；
    # 第二日按 11 成交、收盘也是 11，这笔加仓不产生额外盈亏。
    # 对照：若第二日不加仓，nav 同样是 1.1。
    assert round(series[1]["nav"], 6) == 1.1
    without_add = perf.build_nav_from_fills(fills[:1], close, ["2026-12-03", "2026-12-04"])
    assert round(without_add[1]["nav"], 6) == 1.1


def test_build_nav_from_fills_missing_close_uses_last_known():
    fills = [{"day": "2026-12-03", "code": "511090", "direction": "buy", "volume": 100, "price": 10.0}]
    close = {"2026-12-03": {"511090": 10.0}, "2026-12-04": {}}  # 次日缺该代码收盘
    series = perf.build_nav_from_fills(fills, close, ["2026-12-03", "2026-12-04"])
    assert round(series[1]["nav"], 6) == 1.0  # 沿用 10.0


def test_build_nav_from_fills_empty():
    assert perf.build_nav_from_fills([], {}, []) == []


# ---- 区间裁剪与回撤指标（保留，纯函数不变） ----------------------------------
def _nav_series():
    snaps = [{"trade_date": "2026-12-03", "weights": {"000001": 0.5, "000002": 0.5}}]
    returns = {"2026-12-03": {"000001": 0.01, "000002": 0.0},
               "2026-12-04": {"000001": 0.02, "000002": 0.0},
               "2026-12-05": {"000001": -0.01, "000002": 0.0}}
    return perf.build_nav_series(sorted(returns), returns, snaps)


def test_window_series_renormalizes_and_computes_drawdown():
    w = perf.window_series(_nav_series(), "2026-12-03", "2026-12-05")
    pts, m = w["series"], w["metrics"]
    assert [p["return_pct"] for p in pts] == [0.0, 1.0, pytest.approx(0.495, abs=1e-4)]
    assert pts[-1]["drawdown"] == pytest.approx(-0.5, abs=1e-4)
    assert m["total_return_pct"] == pytest.approx(0.495, abs=1e-4)
    assert m["max_drawdown_pct"] == pytest.approx(-0.5, abs=1e-4)
    assert m["max_drawdown_date"] == "2026-12-05" and m["max_drawdown_duration"] == 1
    assert m["best_day_pct"] == pytest.approx(1.0) and m["worst_day_pct"] == pytest.approx(-0.5)
    assert m["annualized_return_pct"] is None
    assert m["trading_days"] == 3


def test_window_series_start_midway_rebases_to_interval_start():
    w = perf.window_series(_nav_series(), "2026-12-04", "2026-12-05")
    assert w["metrics"]["start"] == "2026-12-04"
    assert w["series"][0]["nav"] == 1.0
    assert w["metrics"]["total_return_pct"] == pytest.approx(-0.5, abs=1e-4)
    assert perf.window_series(_nav_series(), "2026-12-20", "2026-12-30")["series"] == []


def test_window_series_attaches_actual_points():
    w = perf.window_series(_nav_series(), "2026-12-03", "2026-12-05",
                           [{"date": "2026-12-04", "nav": 1.002}, {"date": "2026-12-05", "nav": 0.998}])
    assert "actual_nav" not in w["series"][0]
    assert w["series"][1]["actual_nav"] == 1.002
    assert w["series"][2]["actual_nav"] == 0.998


def test_long_series_gets_annualized():
    snaps = [{"trade_date": "2026-01-01", "weights": {"000001": 1.0}}]
    dates = [f"2026-01-{i + 1:02d}" for i in range(30)]
    returns = {d: {"000001": 0.001} for d in dates}
    series = perf.build_nav_series(dates, returns, snaps)
    w = perf.window_series(series, dates[0], dates[-1])
    assert w["metrics"]["trading_days"] == 30
    assert w["metrics"]["annualized_return_pct"] is not None
    assert w["metrics"]["max_drawdown_pct"] == 0.0


# ---- 实盘资产对照点（保留） --------------------------------------------------
def test_load_actual_points_normalizes_and_skips_zero():
    db = _DB(daily_reconciliation=[
        {"trade_date": "2026-12-05", "shadow_tracking": {"total_value": 990000.0}},
        {"trade_date": "2026-12-04", "shadow_tracking": {"total_value": 1000000.0}},
        {"trade_date": "2026-12-06", "shadow_tracking": {"total_value": 0}},
        {"trade_date": "2026-12-07", "shadow_tracking": {}},
    ])
    pts = asyncio.run(perf.load_actual_points(db, "2026-12-01", "2026-12-31"))
    assert [p["date"] for p in pts] == ["2026-12-04", "2026-12-05"]
    assert pts[0]["nav"] == 1.0 and pts[1]["nav"] == pytest.approx(0.99)
    assert pts[0]["total_value"] == 1000000.0


def test_filter_actual_points_keeps_only_curve_dates_and_rebases():
    pts = [
        {"date": "2026-12-03", "total_value": 1000.0, "nav": 1.0},
        {"date": "2026-12-06", "total_value": 1100.0, "nav": 1.1},
        {"date": "2026-12-07", "total_value": 990.0, "nav": 0.99},
    ]
    out = perf.filter_actual_points(pts, ["2026-12-03", "2026-12-04", "2026-12-07"])
    assert [p["date"] for p in out] == ["2026-12-03", "2026-12-07"]
    assert out[0]["nav"] == 1.0 and out[1]["nav"] == pytest.approx(0.99)
    assert perf.filter_actual_points(pts, []) == []


def test_continuous_chart_series_fills_calendar_days():
    series = [
        {"date": "2026-12-03", "nav": 1.0, "return_pct": 0.0, "drawdown": 0.0},
        {"date": "2026-12-04", "nav": 1.01, "return_pct": 1.0, "drawdown": 0.0, "actual_nav": 1.0},
    ]
    actual = [{"date": "2026-12-04", "nav": 1.0}, {"date": "2026-12-06", "nav": 1.08}]
    out = perf.continuous_chart_series(series, actual, "2026-12-03", "2026-12-07")
    assert [p["date"] for p in out] == [
        "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06", "2026-12-07",
    ]
    # 12-05/06 是周末休市；12-07 是周一交易日，只是行情未就绪，不能标成休市
    assert [p["day_type"] for p in out] == [
        "trading", "trading", "closed", "closed", "pending",
    ]
    assert [p["is_trading"] for p in out] == [True, True, False, False, True]
    assert [p["data_ready"] for p in out] == [True, True, False, False, False]
    tail = [p for p in out if p["date"] >= "2026-12-04"]
    assert all(p["return_pct"] == 1.0 and p["nav"] == 1.01 for p in tail)
    assert all(p["daily_return"] == 0.0 for p in out if not p["data_ready"])
    assert [p["date"] for p in out if p.get("actual_nav") is not None] == ["2026-12-04", "2026-12-06"]
    pre = perf.continuous_chart_series(series, [], "2026-12-01", "2026-12-03")
    assert pre[0]["nav"] is None and pre[-1]["is_trading"] is True
    wide = perf.continuous_chart_series(series, actual, "2020-01-01", "2026-12-07")
    assert [p["date"] for p in wide] == ["2026-12-03", "2026-12-04", "2026-12-06"]
    assert [p["day_type"] for p in wide] == ["trading", "trading", "closed"]


def test_continuous_chart_series_uses_trade_calendar_for_holidays():
    """真实交易日历覆盖窗口内不在日历的日期（含工作日节假日）才算休市。"""
    series = [
        {"date": "2026-12-17", "nav": 1.0, "return_pct": 0.0, "drawdown": 0.0},
        {"date": "2026-12-18", "nav": 1.01, "return_pct": 1.0, "drawdown": 0.0},
    ]
    calendar = ["2026-12-17", "2026-12-18", "2026-12-21"]
    out = perf.continuous_chart_series(series, [], "2026-12-17", "2026-12-22",
                                       trade_calendar=calendar)
    assert [p["day_type"] for p in out] == [
        "trading", "trading", "closed", "closed", "pending", "pending",
    ]
    # 12-22 是周二交易日（夜跑尚未同步日线），不能当成休市
    last = out[-1]
    assert last["date"] == "2026-12-22"
    assert last["is_trading"] is True and last["data_ready"] is False
    assert last["return_pct"] == 1.0 and last["nav"] == 1.01
    # 日历覆盖范围内的节假日（12-22/23 休市）按日历判休市，12-24/25 仍算交易日
    cal2 = ["2026-12-17", "2026-12-18", "2026-12-21", "2026-12-24", "2026-12-25"]
    out2 = perf.continuous_chart_series(series, [], "2026-12-21", "2026-12-25",
                                        trade_calendar=cal2)
    assert [p["day_type"] for p in out2] == [
        "pending", "closed", "closed", "pending", "pending",
    ]


# ---- API 入口 ----------------------------------------------------------------
@pytest.fixture
def fixed_today(monkeypatch):
    monkeypatch.setattr(perf, "shanghai_today", lambda: "2026-12-05")


def test_build_performance_with_real_fills(fixed_today, ohlcv_docs):
    db = _DB(
        zstock_ohlcv=ohlcv_docs,
        zstock_orders=[_buy("2026-12-03", "511090", 100, 10.0)],
        daily_reconciliation=[
            {"trade_date": "2026-12-04", "shadow_tracking": {"total_value": 1000000.0}},
            {"trade_date": "2026-12-06", "shadow_tracking": {"total_value": 1080000.0}},
        ],
    )
    d = asyncio.run(perf.build_performance(db, "1m"))
    assert d["available"] is True and d["range"] == "1m"
    assert d["shadow_start"] == "2026-12-03"  # 首笔成交日
    assert d["snapshot_count"] == 1  # 成交笔数
    assert [p["date"] for p in d["series"]] == ["2026-12-03", "2026-12-04", "2026-12-05"]
    # 12-04 收盘 11 → +10%；12-05 收盘 10 → -1/11；最大回撤相对前高
    assert d["metrics"]["total_return_pct"] == pytest.approx(0.0, abs=1e-4)
    assert d["metrics"]["trading_days"] == 3
    assert "实际成交订单" in d["source"]
    # 实盘橙点独立保留（today=12-05，12-06 的超范围点被过滤）
    assert d["metrics"]["actual_points"] == 1 == len(d["actual_points"])
    assert d["metrics"]["actual_latest_value"] == 1000000.0
    assert [p["date"] for p in d["actual_points"]] == ["2026-12-04"]


def test_build_performance_no_fills_is_empty(fixed_today):
    db = _DB(zstock_orders=[
        {"order_id": "20261203-511090-B", "stock_code": "511090", "direction": "buy",
         "volume": 100, "filled_volume": 0, "status": "created", "trade_date": "2026-12-03"},
    ])
    d = asyncio.run(perf.build_performance(db, "all"))
    assert d["available"] is False and "成交订单" in d["error"]
    assert d["series"] == [] and d["actual_points"] == []


def test_build_performance_unknown_range_falls_back(fixed_today, ohlcv_docs):
    db = _DB(zstock_ohlcv=ohlcv_docs,
             zstock_orders=[_buy("2026-12-03", "511090", 100, 10.0)])
    d = asyncio.run(perf.build_performance(db, "bogus"))
    assert d["range"] == perf.DEFAULT_RANGE


def test_build_performance_db_failure_is_contained(fixed_today, monkeypatch):
    class Boom:
        def __getitem__(self, name):
            raise RuntimeError("mongo down")

    d = asyncio.run(perf.build_performance(Boom(), "3m"))
    # DB 异常被收敛：读订单失败 → 视为无成交 → 返回空曲线，不抛错打断页面
    assert d["available"] is False and d["error"]
    assert d["series"] == []


def test_build_performance_quote_read_failure_is_contained(fixed_today, monkeypatch):
    """成交订单读到了，但行情/实盘点读取抛错时也要收敛，不打断页面。"""
    async def _boom(*a, **k):
        raise RuntimeError("行情库 down")

    fills = [{"day": "2026-12-03", "code": "511090", "direction": "buy",
              "volume": 100, "price": 10.0}]
    monkeypatch.setattr(perf, "load_filled_orders",
                        lambda *a, **k: _async_value(fills))
    monkeypatch.setattr(perf, "load_daily_close", _boom)
    d = asyncio.run(perf.build_performance(_DB(), "3m"))
    assert d["available"] is False and "行情库 down" in d["error"]
    assert d["series"] == [] and d["actual_points"] == []


def _async_value(value):
    async def _coro():
        return value
    return _coro()


def test_router_performance_delegates(fixed_today, ohlcv_docs):
    db = _DB(zstock_ohlcv=ohlcv_docs,
             zstock_orders=[_buy("2026-12-03", "511090", 100, 10.0)])
    d = asyncio.run(router.performance("all", db))
    assert d["range"] == "all" and d["available"] is True
    assert d["shadow_start"] == "2026-12-03"
    assert d["range_clipped"] is False  # all 以首笔成交日为起点


# ---- 影子账页收益曲线（目标持仓口径） ---------------------------------------
def _snap(day, holdings):
    return {"_id": day, "trade_date": day, "holdings": holdings}


def _shadow_ohlcv():
    return [
        _row("2026-12-03", "511090", 10.0, 1.0),
        _row("2026-12-03", "511260", 20.0, 0.0),
        _row("2026-12-04", "511090", 10.2, 2.0),
        _row("2026-12-04", "511260", 20.2, 1.0),
        _row("2026-12-05", "511090", 10.1, -1.0),
        _row("2026-12-05", "511260", 20.2, 0.0),
    ]


def test_load_shadow_snapshots_filters_future_and_normalizes_codes():
    db = _DB(zstock_shadow_snapshots=[
        _snap("2026-12-04", [{"code": "511260.SH", "weight": 0.5},
                             {"code": "1234", "weight": 0.5}]),
        _snap("2026-12-03", [{"code": "511090", "weight": 1.0}]),
        _snap("2026-12-06", [{"code": "511090", "weight": 1.0}]),  # 未来标签不参与
    ])
    out = asyncio.run(perf.load_shadow_snapshots(db, "2026-12-05"))
    assert [s["trade_date"] for s in out] == ["2026-12-03", "2026-12-04"]
    assert out[0]["weights"] == {"511090": 1.0}
    assert out[1]["weights"] == {"001234": 0.5, "511260": 0.5}


def test_build_shadow_performance_uses_target_weights(fixed_today):
    db = _DB(
        zstock_shadow_snapshots=[
            _snap("2026-12-03", [{"code": "511090", "weight": 0.5},
                                 {"code": "511260", "weight": 0.5}]),
        ],
        zstock_ohlcv=_shadow_ohlcv(),
        daily_reconciliation=[
            {"trade_date": "2026-12-04", "shadow_tracking": {"total_value": 1000000.0}},
        ],
    )
    d = asyncio.run(perf.build_shadow_performance(db, "1m"))
    assert d["available"] is True and d["range"] == "1m"
    assert d["shadow_start"] == "2026-12-03" and d["snapshot_count"] == 1
    assert "影子账目标组合" in d["source"]
    assert [p["date"] for p in d["series"]] == ["2026-12-03", "2026-12-04", "2026-12-05"]
    # 12-04 = 0.5×2% + 0.5×1% = +1.5%；12-05 = 0.5×(-1%) = -0.5%
    assert d["metrics"]["total_return_pct"] == pytest.approx(0.9925, abs=1e-4)
    assert d["metrics"]["max_drawdown_pct"] == pytest.approx(-0.5, abs=1e-4)
    assert d["metrics"]["trading_days"] == 3
    assert d["metrics"]["actual_points"] == 1
    assert [p["date"] for p in d["chart_series"]] == ["2026-12-03", "2026-12-04", "2026-12-05"]


def test_build_shadow_performance_switches_to_latest_snapshot(fixed_today):
    """12-04 换仓到只持 511260，当日收益应按新目标权重算，不沿用旧权重。"""
    db = _DB(
        zstock_shadow_snapshots=[
            _snap("2026-12-03", [{"code": "511090", "weight": 1.0}]),
            _snap("2026-12-04", [{"code": "511260", "weight": 1.0}]),
        ],
        zstock_ohlcv=_shadow_ohlcv(),
    )
    d = asyncio.run(perf.build_shadow_performance(db, "1m"))
    assert d["snapshot_count"] == 2
    assert d["metrics"]["total_return_pct"] == pytest.approx(1.0, abs=1e-6)


def test_build_shadow_performance_no_snapshot_is_empty(fixed_today):
    d = asyncio.run(perf.build_shadow_performance(_DB(), "all"))
    assert d["available"] is False and "影子账快照" in d["error"]
    assert d["series"] == [] and d["chart_series"] == []


def test_build_shadow_performance_range_clipped(fixed_today):
    db = _DB(zstock_shadow_snapshots=[
        _snap("2026-12-03", [{"code": "511090", "weight": 1.0}]),
    ], zstock_ohlcv=_shadow_ohlcv())
    d = asyncio.run(perf.build_shadow_performance(db, "3m"))
    assert d["range_clipped"] is True and d["start"] == "2026-12-03"


def test_build_shadow_performance_db_failure_is_contained(fixed_today):
    class Boom:
        def __getitem__(self, name):
            raise RuntimeError("mongo down")

    d = asyncio.run(perf.build_shadow_performance(Boom(), "3m"))
    assert d["available"] is False and d["error"]
    assert d["series"] == []


def test_router_shadow_performance_delegates(fixed_today):
    db = _DB(zstock_shadow_snapshots=[
        _snap("2026-12-03", [{"code": "511090", "weight": 1.0}]),
    ], zstock_ohlcv=_shadow_ohlcv())
    d = asyncio.run(router.shadow_performance("all", db))
    assert d["range"] == "all" and d["available"] is True
    assert d["shadow_start"] == "2026-12-03"
    assert d["range_clipped"] is False


def test_build_shadow_performance_today_pending_not_closed(monkeypatch):
    """今日(2026-12-22 周二)日线未同步时是交易日·数据未就绪，不是休市。"""
    monkeypatch.setattr(perf, "shanghai_today", lambda: "2026-12-22")
    db = _DB(
        zstock_shadow_snapshots=[_snap("2026-12-17", [{"code": "511090", "weight": 1.0}])],
        zstock_ohlcv=[
            _row("2026-12-17", "511090", 10.0, 1.0),
            _row("2026-12-18", "511090", 10.2, 2.0),
            _row("2026-12-21", "511090", 10.1, -1.0),
        ],
        zstock_factor_market=[
            {"trade_date": d} for d in ("2026-12-17", "2026-12-18", "2026-12-21")
        ],
    )
    d = asyncio.run(perf.build_shadow_performance(db, "1m"))
    by_day = {p["date"]: p for p in d["chart_series"]}
    assert [p["date"] for p in d["series"]] == ["2026-12-17", "2026-12-18", "2026-12-21"]
    assert d["metrics"]["trading_days"] == 3 and d["metrics"]["end"] == "2026-12-21"
    assert by_day["2026-12-19"]["day_type"] == "closed"
    assert by_day["2026-12-20"]["day_type"] == "closed"
    today = by_day["2026-12-22"]
    assert today["is_trading"] is True
    assert today["day_type"] == "pending" and today["data_ready"] is False
    assert today["return_pct"] == by_day["2026-12-21"]["return_pct"]


def test_build_performance_today_pending_not_closed(monkeypatch):
    """订单页同样不能把今日未同步日线的工作日标成休市。"""
    monkeypatch.setattr(perf, "shanghai_today", lambda: "2026-12-22")
    db = _DB(
        zstock_orders=[_buy("2026-12-17", "511090", 100, 10.0)],
        zstock_ohlcv=[
            _row("2026-12-17", "511090", 10.0, 1.0),
            _row("2026-12-18", "511090", 10.2, 2.0),
            _row("2026-12-21", "511090", 10.1, -1.0),
        ],
        zstock_factor_market=[
            {"trade_date": d} for d in ("2026-12-17", "2026-12-18", "2026-12-21")
        ],
    )
    d = asyncio.run(perf.build_performance(db, "1m"))
    today = d["chart_series"][-1]
    assert today["date"] == "2026-12-22"
    assert today["is_trading"] is True and today["day_type"] == "pending"
    assert today["data_ready"] is False
