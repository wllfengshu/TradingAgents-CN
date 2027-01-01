"""订单页收益曲线 UT：实际成交订单成本法净值、区间裁剪、回撤、实盘点与 API。

2026-12-27 起存储层迁到 PostgreSQL：仓储函数层注入内存 Fake
（FakeMarketStore / FakeOrderStore / FakeShadowStore），不连真实库、
不碰策略逻辑。收益口径是「实际成交订单成本法」。
"""
from __future__ import annotations

import asyncio

import pytest

from web.backend import performance as perf
from web.backend.routers import performance as router


# ---- 内存仓储注入 -----------------------------------------------------------
@pytest.fixture
def market(monkeypatch):
    from test.store_fakes import FakeMarketStore

    store = FakeMarketStore()
    store.install(monkeypatch)
    return store


@pytest.fixture
def orders(monkeypatch):
    from test.store_fakes import FakeOrderStore

    store = FakeOrderStore()
    store.install(monkeypatch)
    return store


@pytest.fixture
def shadow(monkeypatch):
    from test.shadow_store_fake import install_fake_shadow_store

    return install_fake_shadow_store(monkeypatch)


@pytest.fixture(autouse=True)
def _offline_defaults(monkeypatch):
    """默认不连真实库：实盘对照点为空、交易日历为空（用例可再覆盖）。"""
    from zstock.data_management.stores import factor_store, recon_store

    async def _no_points():
        return []

    async def _no_calendar(start, end):
        return []

    monkeypatch.setattr(recon_store, "all_reconciliations", _no_points)
    monkeypatch.setattr(factor_store, "market_trade_dates", _no_calendar)


def _set_actual(monkeypatch, rows):
    """注入日结对账（实盘对照点）；与仓储同口径按 trade_date 升序返回。"""
    from zstock.data_management.stores import recon_store

    ordered = sorted(rows, key=lambda r: str(r.get("trade_date") or ""))

    async def _all():
        return [dict(r) for r in ordered]

    monkeypatch.setattr(recon_store, "all_reconciliations", _all)


def _set_calendar(monkeypatch, days):
    ordered = list(days)

    async def _cal(start, end):
        return [d for d in ordered if start <= d <= end]

    monkeypatch.setattr(perf, "load_trade_calendar", _cal)


def _seed_orders(store, docs):
    for doc in docs:
        oid = doc.get("order_id")
        assert oid, f"测试订单缺少 order_id: {doc}"
        store.orders[oid] = dict(doc)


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


# ---- 代码归一化 / 日线读取 ---------------------------------------------------
def test_normalize_weight_code():
    assert perf.normalize_weight_code("600519.SH") == "600519"
    assert perf.normalize_weight_code("1234") == "001234"
    assert perf.normalize_weight_code("") == ""


def test_pct_change_units_and_fallback():
    assert perf._pct_change({"pct_chg": -0.4}) == pytest.approx(-0.004)
    assert perf._pct_change({"pct_chg": "", "close": 110, "preClose": 100}) == pytest.approx(0.1)
    assert perf._pct_change({"pct_chg": "not-a-number", "close": 0, "preClose": 0}) is None
    assert perf._pct_change({}) is None


def test_load_daily_returns_filters_intraday_and_groups(market, ohlcv_docs):
    market.ohlcv.extend(ohlcv_docs)
    out = asyncio.run(perf.load_daily_returns("2026-12-03", "2026-12-05", ["511090"]))
    assert sorted(out) == ["2026-12-03", "2026-12-04", "2026-12-05"]
    assert out["2026-12-03"]["511090"] == pytest.approx(0.01)
    assert "511090" in out["2026-12-05"] and len(out["2026-12-05"]) == 1
    assert asyncio.run(perf.load_daily_returns("2026-12-03", "2026-12-05", [])) == {}


def test_load_daily_close_filters_intraday(market, ohlcv_docs):
    market.ohlcv.extend(ohlcv_docs)
    out = asyncio.run(perf.load_daily_close("2026-12-03", "2026-12-05", ["511090"]))
    assert sorted(out) == ["2026-12-03", "2026-12-04", "2026-12-05"]
    assert out["2026-12-04"]["511090"] == 11.0
    # 分钟线被日线周期过滤掉，不覆盖收盘价
    assert out["2026-12-05"]["511090"] == 10.0


# ---- 成交流水读取 ------------------------------------------------------------
def test_load_filled_orders_only_real_fills(orders):
    _seed_orders(orders, [
        _buy("2026-12-03", "511090", 100, 10.0),          # 顶层成交字段
        {"order_id": "20261203-511260-B", "stock_code": "511260.SH", "direction": "buy",
         "volume": 500, "filled_volume": 0, "status": "created", "trade_date": "2026-12-03"},
        {"order_id": "20261203-511520-B", "stock_code": "511520", "direction": "buy",
         "status": "rejected", "trade_date": "2026-12-03"},
        _buy("2026-12-21", "511090", 10, 10.0),           # 未来成交，不参与
    ])
    out = asyncio.run(perf.load_filled_orders("2026-12-18", today="2026-12-18"))
    assert len(out) == 1
    assert out[0]["code"] == "511090" and out[0]["volume"] == 100 and out[0]["day"] == "2026-12-03"


def test_load_filled_orders_expands_fills_and_normalizes_code(orders):
    _seed_orders(orders, [{
        "order_id": "20261203-511090-B", "stock_code": "511090.SH", "direction": "buy",
        "status": "filled", "trade_date": "2026-12-03",
        "fills": [
            {"filled_volume": 60, "filled_price": 10.0, "trade_time": "2026-12-03T10:00:00+08:00"},
            {"filled_volume": 40, "filled_price": 10.1, "trade_time": "2026-12-03T11:00:00+08:00"},
        ],
    }])
    out = asyncio.run(perf.load_filled_orders("2026-12-18", today="2026-12-18"))
    assert len(out) == 2
    assert all(r["code"] == "511090" for r in out)
    assert sorted(r["volume"] for r in out) == [40, 60]
    assert all(r["day"] == "2026-12-03" for r in out)


def test_load_filled_orders_falls_back_to_order_id_date(orders):
    _seed_orders(orders, [{
        "order_id": "20261203-511090-B", "stock_code": "511090", "direction": "buy",
        "filled_volume": 100, "filled_price": 10.0, "status": "filled",
        # 无 trade_date / created_at，靠 order_id 前缀取交易日
    }])
    out = asyncio.run(perf.load_filled_orders("2026-12-18", today="2026-12-18"))
    assert len(out) == 1 and out[0]["day"] == "2026-12-03"


def test_iter_order_batches_limits_and_raises_over_cap(orders, monkeypatch):
    """订单经 order_store.page_orders 键集分页流式读取；超上限显式报错而不是静默截断。"""
    for i in range(1, 8):
        orders.orders[f"o{i}"] = {"order_id": f"o{i}", "trade_date": "2026-12-03"}

    async def _collect(**kwargs):
        return [d async for d in perf._iter_order_batches(**kwargs)]

    out = asyncio.run(_collect(max_scan=100))
    assert [d["order_id"] for d in out] == [f"o{i}" for i in range(1, 8)]

    # 恰好等于上限：没有更多文档，不误报截断
    exact = asyncio.run(_collect(max_scan=7))
    assert len(exact) == 7

    # 超过上限：显式抛错，绝不静默返回「只剩最旧几条」的残缺账单
    with pytest.raises(perf.OrderScanTruncated) as ei:
        asyncio.run(_collect(max_scan=4))
    assert "4" in str(ei.value)

    # 多页流式：把每批缩小到 2 条，跨页拼接结果与顺序必须与单批一致
    monkeypatch.setattr(perf, "_ORDER_BATCH_SIZE", 2)
    paged = asyncio.run(_collect(max_scan=100))
    assert [d["order_id"] for d in paged] == [f"o{i}" for i in range(1, 8)]
    # 恰好等于上限仍不误报（7 条 / 每批 2 条 → 4 页）
    assert len(asyncio.run(_collect(max_scan=7))) == 7
    with pytest.raises(perf.OrderScanTruncated) as ei2:
        asyncio.run(_collect(max_scan=6))
    assert "6" in str(ei2.value)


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


# ---- 实盘资产对照点 ----------------------------------------------------------
def test_load_actual_points_normalizes_and_skips_zero(monkeypatch):
    _set_actual(monkeypatch, [
        {"trade_date": "2026-12-05", "shadow_tracking": {"total_value": 990000.0}},
        {"trade_date": "2026-12-04", "shadow_tracking": {"total_value": 1000000.0}},
        {"trade_date": "2026-12-06", "shadow_tracking": {"total_value": 0}},
        {"trade_date": "2026-12-07", "shadow_tracking": {}},
    ])
    pts = asyncio.run(perf.load_actual_points("2026-12-01", "2026-12-31"))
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
    # 只有休市日（12-05/12-06 周末）沿用前一交易日净值，并标 carried
    closed_tail = [p for p in tail if p["day_type"] == "closed"]
    assert len(closed_tail) == 2
    assert all(
        p["return_pct"] == 1.0 and p["nav"] == 1.01 and p["daily_return"] == 0.0 and p["drawdown"] == 0.0
        for p in closed_tail
    )
    assert all(p.get("carried") is True for p in closed_tail)
    # 12-07 周一交易日但行情未就绪（pending）：不沿用前值，当日就是没有净值
    pend = out[-1]
    assert pend["date"] == "2026-12-07" and pend["day_type"] == "pending"
    assert pend["data_ready"] is False
    assert pend["nav"] is None and pend["return_pct"] is None
    assert pend["daily_return"] is None and pend["drawdown"] is None
    assert "carried" not in pend
    # 交易日行不标 carried
    assert all(p.get("carried") is None for p in out if p["day_type"] == "trading")
    # 休市日（12-05 周六）沿用前一交易日实盘资产，标 actual_carried；12-07 周一 pending 不补
    assert [p["date"] for p in out if p.get("actual_nav") is not None] == ["2026-12-04", "2026-12-05", "2026-12-06"]
    assert out[2]["actual_nav"] == 1.0 and out[2].get("actual_carried") is True
    assert out[0].get("actual_carried") is None and out[3].get("actual_carried") is None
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
    # 交易日·行情未就绪不沿用前一交易日净值（短线不能延伸成今天的数据）
    assert last["return_pct"] is None and last["nav"] is None
    # 休市日（12-20 周日）才沿用 12-18 的净值
    assert [p["return_pct"] for p in out if p["date"] == "2026-12-20"] == [1.0]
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


def test_build_performance_with_real_fills(fixed_today, market, orders, monkeypatch, ohlcv_docs):
    market.ohlcv.extend(ohlcv_docs)
    _seed_orders(orders, [_buy("2026-12-03", "511090", 100, 10.0)])
    _set_actual(monkeypatch, [
        {"trade_date": "2026-12-04", "shadow_tracking": {"total_value": 1000000.0}},
        {"trade_date": "2026-12-06", "shadow_tracking": {"total_value": 1080000.0}},
    ])
    d = asyncio.run(perf.build_performance("1m"))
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


def test_build_performance_keeps_position_opened_before_range(market, orders, monkeypatch):
    """区间起点晚于首笔成交时，起点前买入的持仓仍要计入净值。"""
    monkeypatch.setattr(perf, "shanghai_today", lambda: "2026-12-05")
    monkeypatch.setitem(perf.RANGE_PRESETS, "1m", 10)  # 起点 2026-11-26，晚于 10-01 的买入
    market.ohlcv.extend([
        _row("2026-10-01", "511090", 10.0),
        _row("2026-11-26", "511090", 12.0),
        _row("2026-12-05", "511090", 15.0),
    ])
    _seed_orders(orders, [_buy("2026-10-01", "511090", 100, 10.0)])
    d = asyncio.run(perf.build_performance("1m"))
    assert d["available"] is True
    assert d["start"] == "2026-11-26"
    assert [p["date"] for p in d["series"]] == ["2026-11-26", "2026-12-05"]
    # 区间首日按 12 元持仓归一，末日 15 元，区间收益 25%
    assert d["series"][0]["nav"] == pytest.approx(1.0)
    assert d["metrics"]["total_return_pct"] == pytest.approx(25.0, abs=1e-4)
    assert d["snapshot_count"] == 0  # 区间内没有新成交，但曲线不能因此变空


def test_build_performance_no_fills_is_empty(fixed_today, orders):
    _seed_orders(orders, [
        {"order_id": "20261203-511090-B", "stock_code": "511090", "direction": "buy",
         "volume": 100, "filled_volume": 0, "status": "created", "trade_date": "2026-12-03"},
    ])
    d = asyncio.run(perf.build_performance("all"))
    assert d["available"] is False and "成交订单" in d["error"]
    assert d["series"] == [] and d["actual_points"] == []


def test_build_performance_unknown_range_falls_back(fixed_today, market, orders, ohlcv_docs):
    market.ohlcv.extend(ohlcv_docs)
    _seed_orders(orders, [_buy("2026-12-03", "511090", 100, 10.0)])
    d = asyncio.run(perf.build_performance("bogus"))
    assert d["range"] == perf.DEFAULT_RANGE


def test_build_performance_db_failure_is_contained(fixed_today, monkeypatch):
    from zstock.data_management.stores import order_store

    async def _boom(*a, **k):
        raise RuntimeError("pg down")

    monkeypatch.setattr(order_store, "page_orders", _boom)
    d = asyncio.run(perf.build_performance("3m"))
    # 读订单失败被 load_filled_orders 收敛为「无成交」→ 返回空曲线，不抛错打断页面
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
    d = asyncio.run(perf.build_performance("3m"))
    assert d["available"] is False and "行情库 down" in d["error"]
    assert d["series"] == [] and d["actual_points"] == []


def _async_value(value):
    async def _coro():
        return value
    return _coro()


def test_router_performance_delegates(fixed_today, market, orders, ohlcv_docs):
    market.ohlcv.extend(ohlcv_docs)
    _seed_orders(orders, [_buy("2026-12-03", "511090", 100, 10.0)])
    d = asyncio.run(router.performance("all"))
    assert d["range"] == "all" and d["available"] is True
    assert d["shadow_start"] == "2026-12-03"
    assert d["range_clipped"] is False  # all 以首笔成交日为起点


# ---- 影子账页收益曲线（目标持仓口径） ---------------------------------------
def _snap(day, holdings):
    return {"trade_date": day, "holdings": holdings}


def _shadow_ohlcv():
    return [
        _row("2026-12-03", "511090", 10.0, 1.0),
        _row("2026-12-03", "511260", 20.0, 0.0),
        _row("2026-12-04", "511090", 10.2, 2.0),
        _row("2026-12-04", "511260", 20.2, 1.0),
        _row("2026-12-05", "511090", 10.1, -1.0),
        _row("2026-12-05", "511260", 20.2, 0.0),
    ]


def test_load_shadow_snapshots_filters_future_and_normalizes_codes(shadow):
    shadow.save_snapshot_sync(_snap("2026-12-04", [{"code": "511260.SH", "weight": 0.5},
                                                   {"code": "1234", "weight": 0.5}]))
    shadow.save_snapshot_sync(_snap("2026-12-03", [{"code": "511090", "weight": 1.0}]))
    shadow.save_snapshot_sync(_snap("2026-12-06", [{"code": "511090", "weight": 1.0}]))  # 未来标签不参与
    out = asyncio.run(perf.load_shadow_snapshots("2026-12-05"))
    assert [s["trade_date"] for s in out] == ["2026-12-03", "2026-12-04"]
    assert out[0]["weights"] == {"511090": 1.0}
    assert out[1]["weights"] == {"001234": 0.5, "511260": 0.5}


def test_build_shadow_performance_uses_target_weights(fixed_today, shadow, market, monkeypatch):
    shadow.save_snapshot_sync(_snap("2026-12-03", [{"code": "511090", "weight": 0.5},
                                                   {"code": "511260", "weight": 0.5}]))
    market.ohlcv.extend(_shadow_ohlcv())
    _set_actual(monkeypatch, [
        {"trade_date": "2026-12-04", "shadow_tracking": {"total_value": 1000000.0}},
    ])
    d = asyncio.run(perf.build_shadow_performance("1m"))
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


def test_build_shadow_performance_switches_to_latest_snapshot(fixed_today, shadow, market):
    """12-04 换仓到只持 511260，当日收益应按新目标权重算，不沿用旧权重。"""
    shadow.save_snapshot_sync(_snap("2026-12-03", [{"code": "511090", "weight": 1.0}]))
    shadow.save_snapshot_sync(_snap("2026-12-04", [{"code": "511260", "weight": 1.0}]))
    market.ohlcv.extend(_shadow_ohlcv())
    d = asyncio.run(perf.build_shadow_performance("1m"))
    assert d["snapshot_count"] == 2
    assert d["metrics"]["total_return_pct"] == pytest.approx(1.0, abs=1e-6)


def test_build_shadow_performance_no_snapshot_is_empty(fixed_today, shadow):
    d = asyncio.run(perf.build_shadow_performance("all"))
    assert d["available"] is False and "影子账快照" in d["error"]
    assert d["series"] == [] and d["chart_series"] == []


def test_build_shadow_performance_range_clipped(fixed_today, shadow, market):
    shadow.save_snapshot_sync(_snap("2026-12-03", [{"code": "511090", "weight": 1.0}]))
    market.ohlcv.extend(_shadow_ohlcv())
    d = asyncio.run(perf.build_shadow_performance("3m"))
    assert d["range_clipped"] is True and d["start"] == "2026-12-03"


def test_build_shadow_performance_db_failure_is_contained(fixed_today, shadow, monkeypatch):
    from zstock.data_management.stores import shadow_store as shadow_repo

    async def _boom():
        raise RuntimeError("pg down")

    monkeypatch.setattr(shadow_repo, "list_snapshots", _boom)
    d = asyncio.run(perf.build_shadow_performance("3m"))
    # 快照读取失败被收敛为「无快照」→ 空曲线，不抛错
    assert d["available"] is False and d["error"]
    assert d["series"] == []


def test_router_shadow_performance_delegates(fixed_today, shadow, market):
    shadow.save_snapshot_sync(_snap("2026-12-03", [{"code": "511090", "weight": 1.0}]))
    market.ohlcv.extend(_shadow_ohlcv())
    d = asyncio.run(router.shadow_performance("all"))
    assert d["range"] == "all" and d["available"] is True
    assert d["shadow_start"] == "2026-12-03"
    assert d["range_clipped"] is False


def test_build_shadow_performance_today_pending_not_closed(monkeypatch, shadow, market):
    """今日(2026-12-22 周二)日线未同步时是交易日·数据未就绪，不是休市。"""
    monkeypatch.setattr(perf, "shanghai_today", lambda: "2026-12-22")
    shadow.save_snapshot_sync(_snap("2026-12-17", [{"code": "511090", "weight": 1.0}]))
    market.ohlcv.extend([
        _row("2026-12-17", "511090", 10.0, 1.0),
        _row("2026-12-18", "511090", 10.2, 2.0),
        _row("2026-12-21", "511090", 10.1, -1.0),
    ])
    _set_calendar(monkeypatch, ("2026-12-17", "2026-12-18", "2026-12-21"))
    d = asyncio.run(perf.build_shadow_performance("1m"))
    by_day = {p["date"]: p for p in d["chart_series"]}
    assert [p["date"] for p in d["series"]] == ["2026-12-17", "2026-12-18", "2026-12-21"]
    assert d["metrics"]["trading_days"] == 3 and d["metrics"]["end"] == "2026-12-21"
    assert by_day["2026-12-19"]["day_type"] == "closed"
    assert by_day["2026-12-20"]["day_type"] == "closed"
    today = by_day["2026-12-22"]
    assert today["is_trading"] is True
    assert today["day_type"] == "pending" and today["data_ready"] is False
    # 今日未出数据：不沿用 12-21 的净值（红线止于 12-21）
    assert today["return_pct"] is None and today["nav"] is None and today["drawdown"] is None
    assert by_day["2026-12-19"].get("carried") is True  # 休市日才沿用
    # 指标也不把今日算进去
    assert d["metrics"]["end"] == "2026-12-21"


def test_build_shadow_performance_today_before_1800_has_no_today_point(monkeypatch, shadow, market):
    """2026-12-30 09:19 场景：交易日 18:00 盘后任务尚未跑，组合收益不能沿用 12-29 冒充今天。"""
    monkeypatch.setattr(perf, "shanghai_today", lambda: "2026-12-30")
    shadow.save_snapshot_sync(_snap("2026-12-25", [{"code": "511090", "weight": 1.0}]))
    market.ohlcv.extend([
        _row("2026-12-25", "511090", 10.0, 0.5),
        _row("2026-12-28", "511090", 10.1, 1.0),
        _row("2026-12-29", "511090", 10.2, 0.9901),
    ])
    _set_calendar(monkeypatch, ("2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30"))
    _set_actual(monkeypatch, [
        {"trade_date": "2026-12-29", "shadow_tracking": {"total_value": 1008311.55}},
    ])
    d = asyncio.run(perf.build_shadow_performance("1m"))
    by_day = {p["date"]: p for p in d["chart_series"]}
    # 红线最后一个有值的交易日是 12-29，不延伸到 12-30
    valued = [p["date"] for p in d["chart_series"] if p["return_pct"] is not None]
    assert valued[-1] == "2026-12-29"
    today = by_day["2026-12-30"]
    assert today["day_type"] == "pending"
    assert today["is_trading"] is True and today["data_ready"] is False
    assert today["nav"] is None and today["return_pct"] is None
    assert today["daily_return"] is None and today["drawdown"] is None
    assert "carried" not in today and "actual_nav" not in today
    # 只有休市日（12-26/12-27 周末）才沿用 12-25 的净值
    for off in ("2026-12-26", "2026-12-27"):
        assert by_day[off]["day_type"] == "closed"
        assert by_day[off]["return_pct"] == by_day["2026-12-25"]["return_pct"]
        assert by_day[off]["daily_return"] == 0.0
        assert by_day[off].get("carried") is True
    # 指标/序列不受 pending 日影响
    assert [p["date"] for p in d["series"]] == ["2026-12-25", "2026-12-28", "2026-12-29"]
    assert d["metrics"]["end"] == "2026-12-29" and d["metrics"]["trading_days"] == 3


def test_build_performance_today_pending_not_closed(monkeypatch, market, orders):
    """订单页同样不能把今日未同步日线的工作日标成休市。"""
    monkeypatch.setattr(perf, "shanghai_today", lambda: "2026-12-22")
    _seed_orders(orders, [_buy("2026-12-17", "511090", 100, 10.0)])
    market.ohlcv.extend([
        _row("2026-12-17", "511090", 10.0, 1.0),
        _row("2026-12-18", "511090", 10.2, 2.0),
        _row("2026-12-21", "511090", 10.1, -1.0),
    ])
    _set_calendar(monkeypatch, ("2026-12-17", "2026-12-18", "2026-12-21"))
    d = asyncio.run(perf.build_performance("1m"))
    today = d["chart_series"][-1]
    assert today["date"] == "2026-12-22"
    assert today["is_trading"] is True and today["day_type"] == "pending"
    assert today["data_ready"] is False


# ---- 2026-12-29 修复：漏线 / 基准日 / 节假日判定 ---------------------------------
def test_build_shadow_performance_cash_only_snapshot_keeps_flat_curve(fixed_today, shadow, monkeypatch):
    """空仓快照（权重全空）也要给出 0% 水平红线，不能整条红线消失。"""
    shadow.save_snapshot_sync(_snap("2026-12-03", []))
    _set_calendar(monkeypatch, ("2026-12-03", "2026-12-04", "2026-12-05"))
    _set_actual(monkeypatch, [
        {"trade_date": "2026-12-04", "shadow_tracking": {"total_value": 1000000.0}},
    ])
    d = asyncio.run(perf.build_shadow_performance("1m"))
    assert d["available"] is True and d["error"] is None
    assert [p["date"] for p in d["series"]] == ["2026-12-03", "2026-12-04", "2026-12-05"]
    assert all(p["return_pct"] == 0.0 for p in d["series"])
    assert d["metrics"]["total_return_pct"] == 0.0
    assert d["metrics"]["max_drawdown_pct"] == 0.0
    by_day = {p["date"]: p for p in d["chart_series"]}
    assert all(by_day[x]["return_pct"] == 0.0 for x in ("2026-12-03", "2026-12-04", "2026-12-05"))
    assert by_day["2026-12-04"]["actual_nav"] == 1.0
    assert d["actual_base_date"] == "2026-12-04"
    assert d["metrics"]["actual_base_date"] == "2026-12-04"


def test_build_shadow_performance_no_quote_returns_empty_chart_not_orphan_orange(
    fixed_today, shadow, monkeypatch
):
    """目标持仓完全没有日线行情：返回空 chart_series，前端显示空态而不是只剩一条橙线。"""
    shadow.save_snapshot_sync(_snap("2026-12-03", [{"code": "999999", "weight": 1.0}]))
    _set_actual(monkeypatch, [
        {"trade_date": "2026-12-04", "shadow_tracking": {"total_value": 1000000.0}},
    ])
    d = asyncio.run(perf.build_shadow_performance("1m"))
    assert d["available"] is False
    assert d["series"] == [] and d["chart_series"] == []
    assert "缺少日线行情" in d["error"]
    # 实盘点仍原样返回，供指标/排查用，但不再拼成只有橙线的 chart_series
    assert len(d["actual_points"]) == 1


def test_continuous_chart_series_uses_cached_calendar_for_post_calendar_holiday():
    """超出因子日历覆盖上限的工作日：交易日历缓存判休市（False）→ closed 并沿用实盘值。"""
    from zstock.common.utils import common_utils as cu

    series = [
        {"date": "2026-12-17", "nav": 1.0, "return_pct": 0.0, "drawdown": 0.0},
        {"date": "2026-12-18", "nav": 1.01, "return_pct": 1.0, "drawdown": 0.0},
    ]
    actual = [{"date": "2026-12-18", "nav": 1.0}]
    calendar = ["2026-12-17", "2026-12-18", "2026-12-21"]
    # 12-22 周二=交易日(pending)；12-23 周三=节假日(closed，沿用 12-18 实盘值)
    fake_status = {"2026-12-22": True, "2026-12-23": False}
    orig = cu.trading_day_status
    cu.trading_day_status = lambda day: fake_status.get(str(day)[:10])
    try:
        out = perf.continuous_chart_series(series, actual, "2026-12-17", "2026-12-23",
                                           trade_calendar=calendar)
    finally:
        cu.trading_day_status = orig
    by_day = {p["date"]: p for p in out}
    assert by_day["2026-12-22"]["day_type"] == "pending"
    assert by_day["2026-12-23"]["day_type"] == "closed"
    assert by_day["2026-12-23"]["return_pct"] == 1.0
    assert by_day["2026-12-23"]["actual_nav"] == 1.0
    assert by_day["2026-12-23"].get("actual_carried") is True


def test_build_performance_empty_curve_has_no_orphan_chart_series(fixed_today, market, orders, monkeypatch):
    """有成交但完全没有收盘行情：同样不生成只有橙线的 chart_series。"""
    _seed_orders(orders, [_buy("2026-12-03", "511090", 100, 10.0)])
    _set_actual(monkeypatch, [
        {"trade_date": "2026-12-04", "shadow_tracking": {"total_value": 1000000.0}},
    ])
    d = asyncio.run(perf.build_performance("1m"))
    assert d["available"] is False and d["series"] == [] and d["chart_series"] == []
    assert len(d["actual_points"]) == 1


def test_build_shadow_performance_no_snapshot_in_window_is_error_not_flat_cash(fixed_today, shadow):
    """区间内没有任何快照（快照太旧/夜跑长期中断）：明确报错，不能伪装成 0% 水平空仓线。"""
    shadow.save_snapshot_sync(_snap("2026-09-01", [{"code": "511090", "weight": 1.0}]))
    d = asyncio.run(perf.build_shadow_performance("1m"))
    assert d["available"] is False
    assert "没有影子账快照" in d["error"]
    assert d["series"] == [] and d["chart_series"] == []
