"""订单页收益曲线 UT：影子账净值合成、区间裁剪、回撤、实盘点与 API。

Mongo 与影子账快照都用内存 FakeDB / 临时目录顶掉，不碰真实库、不碰策略逻辑。
"""
from __future__ import annotations

import asyncio
import json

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


def _snap(path, day, weights):
    (path / f"{day}.json").write_text(
        json.dumps({"trade_date": day, "holdings": [{"code": c, "weight": w} for c, w in weights.items()]}),
        encoding="utf-8",
    )


@pytest.fixture
def shadow_dir(tmp_path):
    d = tmp_path / "shadow"
    d.mkdir()
    _snap(d, "2026-12-03", {"511090": 0.35, "511260": 0.35, "511520": 0.3})
    _snap(d, "2026-12-10", {"511090. SH": 0.5, "511260": 0.5})
    # 未来快照不参与历史收益
    _snap(d, "2026-12-21", {"511090": 1.0})
    (d / "2026-12-11.json").write_text("not-json", encoding="utf-8")
    return d


@pytest.fixture
def ohlcv_docs():
    def row(day, code, pct, period="D"):
        return {"code": code, "trade_date": day, "period": period, "pct_chg": pct, "close": 100.0, "preClose": 99.0}
    return [
        row("2026-12-03", "511090", 1.0),
        row("2026-12-03", "511260", 0.0),
        row("2026-12-03", "511520", 0.0),
        row("2026-12-04", "511090", 2.0),
        row("2026-12-04", "511260", 0.0),
        row("2026-12-04", "511520", 0.0),
        row("2026-12-05", "511090", -1.0),
        row("2026-12-05", "511260", 0.0),
        # 带时分的分钟线不该被当成日线
        row("2026-12-05 14:55:00", "511090", 99.0, period="1m"),
    ]


# ---- 影子账快照 --------------------------------------------------------------
def test_load_shadow_snapshots_skips_future_and_bad_files(shadow_dir):
    snaps = perf.load_shadow_snapshots(shadow_dir, today="2026-12-18")
    assert [s["trade_date"] for s in snaps] == ["2026-12-03", "2026-12-10"]
    assert snaps[0]["weights"] == {"511090": 0.35, "511260": 0.35, "511520": 0.3}
    # 代码归一化：去后缀、补 6 位
    assert snaps[1]["weights"] == {"511090": 0.5, "511260": 0.5}


def test_load_shadow_snapshots_empty_dir(tmp_path):
    assert perf.load_shadow_snapshots(tmp_path / "nope", today="2026-12-18") == []


def test_weights_for_date_uses_last_snapshot_on_or_before(shadow_dir):
    snaps = perf.load_shadow_snapshots(shadow_dir, today="2026-12-18")
    assert perf.weights_for_date(snaps, "2026-12-02") == {}
    assert perf.weights_for_date(snaps, "2026-12-09") == snaps[0]["weights"]
    assert perf.weights_for_date(snaps, "2026-12-10") == snaps[1]["weights"]
    assert perf.weights_for_date(snaps, "2026-12-18") == snaps[1]["weights"]


def test_normalize_weight_code():
    assert perf.normalize_weight_code("600519.SH") == "600519"
    assert perf.normalize_weight_code("1234") == "001234"
    assert perf.normalize_weight_code("") == ""


# ---- 日线收益读取 ------------------------------------------------------------
def test_pct_change_units_and_fallback():
    assert perf._pct_change({"pct_chg": -0.4}) == pytest.approx(-0.004)
    assert perf._pct_change({"pct_chg": "", "close": 110, "preClose": 100}) == pytest.approx(0.1)
    assert perf._pct_change({"pct_chg": "not-a-number", "close": 0, "preClose": 0}) is None
    assert perf._pct_change({}) is None


def test_load_daily_returns_filters_intraday_and_groups(ohlcv_docs):
    db = _DB(zstock_ohlcv=ohlcv_docs)
    out = asyncio.run(perf.load_daily_returns(db, "2026-12-03", "2026-12-05", ["511090", "511260", "511520"]))
    assert sorted(out) == ["2026-12-03", "2026-12-04", "2026-12-05"]
    assert out["2026-12-03"]["511090"] == pytest.approx(0.01)
    assert out["2026-12-05"]["511090"] == pytest.approx(-0.01)
    assert "511090" in out["2026-12-05"] and len(out["2026-12-05"]) == 2
    # 查询条件命中 code_period_date 索引
    q = db["zstock_ohlcv"].queries[0]
    assert q["period"] == "D" and "$in" in q["code"] and "$gte" in q["trade_date"]
    assert asyncio.run(perf.load_daily_returns(db, "2026-12-03", "2026-12-05", [])) == {}


# ---- 净值合成 ----------------------------------------------------------------
def test_build_nav_series_weighted_accumulation():
    snaps = [{"trade_date": "2026-12-03", "weights": {"000001": 0.5, "000002": 0.5}}]
    returns = {
        "2026-12-03": {"000001": 0.01, "000002": 0.0},
        "2026-12-04": {"000001": 0.02, "000002": 0.0},
        "2026-12-05": {"000001": -0.01, "000002": 0.0},
    }
    series = perf.build_nav_series(sorted(returns), returns, snaps)
    assert [round(p["nav"], 6) for p in series] == [1.0, 1.01, 1.00495]
    assert series[0]["daily_return"] == pytest.approx(0.005)
    assert series[2]["daily_return"] == pytest.approx(-0.005)


def test_build_nav_series_switch_date_and_missing_quotes():
    snaps = [
        {"trade_date": "2026-12-03", "weights": {"000001": 0.5}},
        {"trade_date": "2026-12-05", "weights": {"000001": 1.0}},
    ]
    returns = {"2026-12-03": {"000001": 0.02}, "2026-12-04": {}, "2026-12-05": {"000001": -0.01}}
    series = perf.build_nav_series(sorted(returns), returns, snaps)
    # 首日只作基准（不计收益）、次日缺行情按 0、换仓日权重翻倍
    assert [round(p["nav"], 6) for p in series] == [1.0, 1.0, 0.99]
    assert series[0]["daily_return"] == pytest.approx(0.01)
    assert series[1]["daily_return"] == 0.0
    assert series[2]["daily_return"] == pytest.approx(-0.01)


# ---- 区间裁剪与回撤指标 ------------------------------------------------------
def _nav_series():
    snaps = [{"trade_date": "2026-12-03", "weights": {"000001": 0.5, "000002": 0.5}}]
    returns = {
        "2026-12-03": {"000001": 0.01, "000002": 0.0},
        "2026-12-04": {"000001": 0.02, "000002": 0.0},
        "2026-12-05": {"000001": -0.01, "000002": 0.0},
    }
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
    # 3 个交易日不足以年化，避免 252/days 放大失真
    assert m["annualized_return_pct"] is None
    assert m["trading_days"] == 3


def test_window_series_start_midway_rebases_to_interval_start():
    w = perf.window_series(_nav_series(), "2026-12-04", "2026-12-05")
    assert w["metrics"]["start"] == "2026-12-04"
    assert w["series"][0]["nav"] == 1.0
    assert w["metrics"]["total_return_pct"] == pytest.approx(-0.5, abs=1e-4)
    assert perf.window_series(_nav_series(), "2026-12-20", "2026-12-30")["series"] == []


def test_window_series_attaches_actual_points():
    w = perf.window_series(
        _nav_series(), "2026-12-03", "2026-12-05",
        [{"date": "2026-12-04", "nav": 1.002}, {"date": "2026-12-05", "nav": 0.998}],
    )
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


# ---- 实盘点与曲线交易日对齐 ---------------------------------------------------
def test_filter_actual_points_keeps_only_curve_dates_and_rebases():
    pts = [
        {"date": "2026-12-03", "total_value": 1000.0, "nav": 1.0},
        {"date": "2026-12-06", "total_value": 1100.0, "nav": 1.1},  # 周六、曲线无此日
        {"date": "2026-12-07", "total_value": 990.0, "nav": 0.99},
    ]
    out = perf.filter_actual_points(pts, ["2026-12-03", "2026-12-04", "2026-12-07"])
    assert [p["date"] for p in out] == ["2026-12-03", "2026-12-07"]
    assert out[0]["nav"] == 1.0 and out[1]["nav"] == pytest.approx(0.99)
    assert perf.filter_actual_points(pts, []) == []
    # 原数组不被就地改写
    assert pts[1]["nav"] == 1.1


def test_continuous_chart_series_fills_calendar_days():
    series = [
        {"date": "2026-12-03", "nav": 1.0, "return_pct": 0.0, "drawdown": 0.0},
        {"date": "2026-12-04", "nav": 1.01, "return_pct": 1.0, "drawdown": 0.0, "actual_nav": 1.0},
    ]
    actual = [
        {"date": "2026-12-04", "nav": 1.0},
        {"date": "2026-12-06", "nav": 1.08},
    ]
    out = perf.continuous_chart_series(series, actual, "2026-12-03", "2026-12-07")
    # X 轴按自然日连续展开，周末不再被跳过
    assert [p["date"] for p in out] == [
        "2026-12-03", "2026-12-04", "2026-12-05", "2026-12-06", "2026-12-07",
    ]
    assert [p["is_trading"] for p in out] == [True, True, False, False, False]
    # 休市日沿用前一交易日净值：水平段而非断开，指标仍只按交易日算
    tail = [p for p in out if p["date"] >= "2026-12-04"]
    assert all(p["return_pct"] == 1.0 and p["nav"] == 1.01 for p in tail)
    assert all(p["daily_return"] == 0.0 for p in out if p["is_trading"] is False)
    # 每条实盘记录恰好一个橙点
    assert [p["date"] for p in out if p.get("actual_nav") is not None] == [
        "2026-12-04", "2026-12-06",
    ]
    assert out[3]["actual_nav"] == 1.08
    # 净值序列不被就地改写
    assert "is_trading" not in series[0] and len(series) == 2
    # 区间早于首个交易日时，前置休市日净值为 None
    pre = perf.continuous_chart_series(series, [], "2026-12-01", "2026-12-03")
    assert pre[0]["nav"] is None and pre[-1]["is_trading"] is True
    # 跨度过长退化为稀疏轴，不生成上千行
    wide = perf.continuous_chart_series(series, actual, "2020-01-01", "2026-12-07")
    assert [p["date"] for p in wide] == ["2026-12-03", "2026-12-04", "2026-12-06"]


# ---- API 入口 ----------------------------------------------------------------
@pytest.fixture
def fixed_today(monkeypatch, shadow_dir):
    monkeypatch.setattr(perf, "shanghai_today", lambda: "2026-12-18")
    monkeypatch.setattr(perf, "SHADOW_DIR", shadow_dir)
    return shadow_dir


def test_build_performance_returns_range_metrics_and_actual(fixed_today, ohlcv_docs):
    db = _DB(
        zstock_ohlcv=ohlcv_docs,
        daily_reconciliation=[
            {"trade_date": "2026-12-04", "shadow_tracking": {"total_value": 1000000.0}},
            # 12-06 是周六、曲线没有这一天，但仍是有效实盘记录，要作为独立橙点画出来
            {"trade_date": "2026-12-06", "shadow_tracking": {"total_value": 1080000.0}},
        ],
    )
    d = asyncio.run(perf.build_performance(db, "1m"))
    assert d["available"] is True and d["range"] == "1m"
    # 起点被最早快照日截断，不会从 2000 年拉行情
    assert d["start"] == "2026-12-03" and d["shadow_start"] == "2026-12-03"
    assert d["range_clipped"] is True
    assert d["snapshot_count"] == 2
    assert [p["date"] for p in d["series"]] == ["2026-12-03", "2026-12-04", "2026-12-05"]
    # 12-04 +0.7%、12-05 -0.35%，最大回撤就是最后一天相对前高的跌幅
    assert d["metrics"]["total_return_pct"] == pytest.approx(0.34755, abs=1e-3)
    assert d["metrics"]["max_drawdown_pct"] == pytest.approx(-0.35, abs=1e-3)
    assert d["metrics"]["max_drawdown_date"] == "2026-12-05"
    # 计数、返回数组、图上橙点三者一致：2 条记录 = 2 个橙点
    assert d["metrics"]["actual_points"] == 2 == len(d["actual_points"])
    assert d["metrics"]["actual_latest_value"] == 1080000.0
    assert [p["date"] for p in d["actual_points"]] == ["2026-12-04", "2026-12-06"]
    assert d["actual_points"][1]["nav"] == pytest.approx(1.08)
    # 曲线交易日上的点挂 actual_nav；chart_series 是连续自然日轴（12-03~12-18 共 16 行）
    assert [p["date"] for p in d["series"] if "actual_nav" in p] == ["2026-12-04"]
    chart_dates = [p["date"] for p in d["chart_series"]]
    assert chart_dates[0] == "2026-12-03" and chart_dates[-1] == "2026-12-18"
    assert len(chart_dates) == 16
    assert [p["date"] for p in d["chart_series"] if p["is_trading"] is True] == [
        "2026-12-03", "2026-12-04", "2026-12-05",
    ]
    tail = [p for p in d["chart_series"] if p["date"] >= "2026-12-05"]
    assert all(p["return_pct"] == tail[0]["return_pct"] for p in tail)
    orange = [p["date"] for p in d["chart_series"] if p.get("actual_nav") is not None]
    assert orange == ["2026-12-04", "2026-12-06"]
    assert len(orange) == d["metrics"]["actual_points"]
    extra = [p for p in d["chart_series"] if p["date"] == "2026-12-06"][0]
    assert extra["is_trading"] is False
    assert extra["return_pct"] == d["series"][-1]["return_pct"]
    assert extra["drawdown"] == d["series"][-1]["drawdown"]
    assert d["metrics"]["actual_total_return_pct"] == pytest.approx(8.0)


def test_build_performance_unknown_range_falls_back(fixed_today, ohlcv_docs):
    d = asyncio.run(perf.build_performance(_DB(zstock_ohlcv=ohlcv_docs), "bogus"))
    assert d["range"] == perf.DEFAULT_RANGE


def test_build_performance_no_snapshots_is_contained(fixed_today, tmp_path, monkeypatch):
    monkeypatch.setattr(perf, "SHADOW_DIR", tmp_path / "empty")
    d = asyncio.run(perf.build_performance(_DB(), "all"))
    assert d["available"] is False and "影子账快照" in d["error"]
    assert d["series"] == [] and d["actual_points"] == []


def test_build_performance_db_failure_is_contained(fixed_today, monkeypatch):
    class Boom:
        def __getitem__(self, name):
            raise RuntimeError("mongo down")

    d = asyncio.run(perf.build_performance(Boom(), "3m"))
    assert d["available"] is False and "mongo down" in d["error"]


def test_router_performance_delegates(fixed_today, ohlcv_docs):
    db = _DB(zstock_ohlcv=ohlcv_docs)
    d = asyncio.run(router.performance("all", db))
    assert d["range"] == "all" and d["available"] is True
    assert d["start"] == "2026-12-03"
    assert d["range_clipped"] is False  # all 本来就以最早快照日为起点
