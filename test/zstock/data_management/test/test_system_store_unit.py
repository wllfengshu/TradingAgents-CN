"""system_store（表健康 / 只读浏览）单测：全部用假连接/假查询隔离，不连库。

覆盖 SQL 拼装、参数校验、类型清洗、异常降级与 async 包装，避免真实库依赖。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from zstock.data_management.stores import system_store as s


# --------------------------------------------------------------------------- #
# 假连接 / 假游标
# --------------------------------------------------------------------------- #
class FakeCursor:
    def __init__(self, *, fetchone=None, fetchall=None, description=None, error=None):
        self._one = fetchone
        self._all = fetchall if fetchall is not None else []
        self.description = description
        self._error = error
        self.calls: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if self._error is not None:
            raise self._error

    def fetchone(self):
        if callable(self._one):
            return self._one()
        return self._one

    def fetchall(self):
        return self._all


class FakeConn:
    def __init__(self, cur):
        self._cur = cur
        self.tx_entered = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @contextmanager
    def transaction(self):
        self.tx_entered = True
        yield

    def cursor(self):
        return self._cur


def _patch_conn(monkeypatch, cur):
    conn = FakeConn(cur)
    monkeypatch.setattr(s, "connection", lambda: conn)
    return conn


# --------------------------------------------------------------------------- #
# 纯函数：类型清洗
# --------------------------------------------------------------------------- #
def test_clean_value_scalars_and_dates():
    assert s._clean_value(None) is None
    assert s._clean_value(True) is True
    assert s._clean_value(1.5) == 1.5
    assert s._clean_value(float("nan")) is None
    assert s._clean_value(float("inf")) is None
    assert s._clean_value(Decimal("2.50")) == 2.5
    assert s._clean_value(Decimal("NaN")) is None
    assert s._clean_value(Decimal("Infinity")) is None
    assert s._clean_value(datetime(2026, 1, 2)) == "2026-01-02"
    assert s._clean_value(datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02 03:04:05"
    aware = datetime(2026, 1, 2, 8, 0, tzinfo=timezone(timedelta(hours=8)))
    assert s._clean_value(aware) == "2026-01-02"
    assert s._clean_value(date(2026, 1, 2)) == "2026-01-02"
    assert s._clean_value({"a": 1.0, "b": [Decimal("1.5"), float("nan")]}) == {
        "a": 1.0,
        "b": [1.5, None],
    }
    assert s._clean_value((1, 2)) == [1, 2]
    assert s._clean_value("x") == "x"


def test_clean_row_and_merge_payload():
    assert s._clean_row({"a": Decimal("1.5")}) == {"a": 1.5}
    # payload 不是 dict 时原样返回
    row = {"id": 1, "payload": "raw"}
    assert s._merge_payload(row) is row
    # payload 键会覆盖顶层同名键并摊平
    merged = s._merge_payload(
        {"id": 1, "payload": {"a": Decimal("2.0"), "id": 9}, "extra": "keep"}
    )
    assert merged == {"id": 9, "extra": "keep", "a": 2.0}
    assert "payload" not in merged


# --------------------------------------------------------------------------- #
# 探活与目录
# --------------------------------------------------------------------------- #
def test_ping_sync_ok_and_missing_database(monkeypatch):
    calls = []

    def fake_fetch_one(sql, *args, **kwargs):
        calls.append(sql)
        if "server_version" in sql:
            return {"database": "zstock_ut", "version": "16.1", "server_time": datetime(2026, 1, 1, 12, 0)}
        return {"ok": 1}

    monkeypatch.setattr(s, "pg_settings", lambda: {"host": "h", "port": 5432, "dbname": "fallback"})
    monkeypatch.setattr(s, "fetch_one", fake_fetch_one)
    out = s.ping_sync()
    assert out["ok"] is True
    assert out["database"] == "zstock_ut"
    assert out["version"] == "16.1"
    assert out["server_time"] == "2026-01-01 12:00:00"
    assert out["message"] == "select 1 ok"
    assert len(calls) == 2

    # 取不到当前库名时回退到配置里的库名
    def fake_fetch_one_no_db(sql, *args, **kwargs):
        if "server_version" in sql:
            return {}
        return {"ok": 1}

    monkeypatch.setattr(s, "fetch_one", fake_fetch_one_no_db)
    out2 = s.ping_sync()
    assert out2["database"] == "fallback"

    # 期间返回空 -> ok False
    monkeypatch.setattr(s, "fetch_one", lambda *a, **k: None)
    assert s.ping_sync()["ok"] is False


def test_ping_sync_failure_degrades(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("connect timeout")

    monkeypatch.setattr(s, "pg_settings", lambda: {"host": "h", "port": 1, "dbname": "d"})
    monkeypatch.setattr(s, "fetch_one", boom)
    out = s.ping_sync()
    assert out == {"host": "h", "port": 1, "database": "d", "ok": False, "message": "connect timeout"}


def test_table_names_columns_exists(monkeypatch):
    monkeypatch.setattr(s, "fetch_all", lambda sql, params=None: [{"name": "ohlcv"}, {"name": "orders"}])
    assert s.table_names_sync() == ["ohlcv", "orders"]

    seen = {}

    def fake_fetch_all(sql, params=None):
        seen["params"] = params
        return [{"column_name": "code"}, {"column_name": "trade_date"}]

    monkeypatch.setattr(s, "fetch_all", fake_fetch_all)
    assert s.table_columns_sync("ohlcv") == ["code", "trade_date"]
    assert seen["params"] == ("ohlcv",)

    monkeypatch.setattr(s, "fetch_one", lambda sql, params=None: {"ok": 1})
    assert s.table_exists_sync("ohlcv") is True
    monkeypatch.setattr(s, "fetch_one", lambda sql, params=None: None)
    assert s.table_exists_sync("ohlcv") is False


# --------------------------------------------------------------------------- #
# 行数估计 / 精算 / 最新交易日
# --------------------------------------------------------------------------- #
def test_row_estimate_sync_branches(monkeypatch):
    monkeypatch.setattr(s, "fetch_one", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no table")))
    assert s._row_estimate_sync("x") is None

    monkeypatch.setattr(s, "fetch_one", lambda *a, **k: None)
    assert s._row_estimate_sync("x") is None

    for row in ({"n": 0, "known": 3}, {"n": 5, "known": 0}):
        monkeypatch.setattr(s, "fetch_one", lambda *a, _r=row, **k: _r)
        assert s._row_estimate_sync("x") is None

    monkeypatch.setattr(s, "fetch_one", lambda *a, **k: {"n": 123, "known": 2})
    assert s._row_estimate_sync("x") == 123


def test_timed_scalar_all_paths(monkeypatch):
    cur = FakeCursor(fetchone=("2026-01-02",))
    conn = _patch_conn(monkeypatch, cur)
    assert s._timed_scalar("SELECT 1", (), 100) == "2026-01-02"
    assert conn.tx_entered is True
    assert cur.calls[0][0].startswith("SELECT set_config")

    # dict 行取第一个值
    _patch_conn(monkeypatch, FakeCursor(fetchone={"v": 7}))
    assert s._timed_scalar("SELECT 1", (), 100) == 7

    # 空行
    _patch_conn(monkeypatch, FakeCursor(fetchone=None))
    assert s._timed_scalar("SELECT 1", (), 100) is None

    # 连接抛错 -> 返回 None
    def boom():
        raise RuntimeError("timeout")

    monkeypatch.setattr(s, "connection", boom)
    assert s._timed_scalar("SELECT 1", (), 100) is None


def test_exact_count_sync_paths(monkeypatch):
    for sql_where in (None, s.pgsql.SQL("code = %s")):
        cur = FakeCursor(fetchone=(42,))
        _patch_conn(monkeypatch, cur)
        assert s._exact_count_sync("t", sql_where, ["600000"], timeout_ms=10) == 42
        assert cur.calls[0][1] == ("10",)

    _patch_conn(monkeypatch, FakeCursor(fetchone={"n": 8}))
    assert s._exact_count_sync("t", None, ()) == 8

    _patch_conn(monkeypatch, FakeCursor(fetchone=None))
    assert s._exact_count_sync("t", None, ()) is None

    def boom():
        raise RuntimeError("down")

    monkeypatch.setattr(s, "connection", boom)
    assert s._exact_count_sync("t", None, ()) is None


def test_table_count_sync_paths(monkeypatch):
    calls = {"est": 0, "exact": 0}

    def est(_t):
        calls["est"] += 1
        return 5

    def exact(_t, _w, _p, timeout_ms=2000):
        calls["exact"] += 1
        return 9

    monkeypatch.setattr(s, "_row_estimate_sync", est)
    monkeypatch.setattr(s, "_exact_count_sync", exact)
    assert s.table_count_sync("t") == 5
    assert calls == {"est": 1, "exact": 0}

    # 估计为 0/None 时回退精算
    monkeypatch.setattr(s, "_row_estimate_sync", lambda _t: None)
    assert s.table_count_sync("t") == 9
    assert calls["exact"] == 1

    # exact=True 直接精算并跳过估计
    calls["est"] = calls["exact"] = 0
    monkeypatch.setattr(s, "_row_estimate_sync", est)
    assert s.table_count_sync("t", exact=True) == 9
    assert calls == {"est": 0, "exact": 1}

    # 精算失败回退估计值；估计也为空则 0
    monkeypatch.setattr(s, "_exact_count_sync", lambda *a, **k: None)
    monkeypatch.setattr(s, "_row_estimate_sync", lambda _t: 7)
    assert s.table_count_sync("t", exact=True) == 7
    monkeypatch.setattr(s, "_row_estimate_sync", lambda _t: None)
    assert s.table_count_sync("t", exact=True) == 0


def test_safe_table_for_literal_and_latest_trade_date(monkeypatch):
    assert s._safe_table_for_literal("orders_2026") == "orders_2026"
    for bad in ("bad-name", "1abc", "", None, 123):
        with pytest.raises(ValueError):
            s._safe_table_for_literal(bad)

    # 无 trade_date 列
    monkeypatch.setattr(s, "table_columns_sync", lambda t: ["id"])
    assert s.table_latest_trade_date_sync("orders") is None

    captured = {}

    def fake_timed(sql_text, params, timeout_ms):
        captured["sql"] = sql_text
        return captured.get("ret")

    monkeypatch.setattr(s, "_timed_scalar", fake_timed)
    monkeypatch.setattr(s, "table_columns_sync", lambda t: ["trade_date"])

    captured["ret"] = datetime(2026, 2, 3, 15, 0)
    assert s.table_latest_trade_date_sync("orders") == "2026-02-03"
    assert "FROM orders ORDER BY trade_date DESC" in captured["sql"]

    # 预置表走 _LATEST_SQL
    captured["ret"] = date(2026, 2, 4)
    assert s.table_latest_trade_date_sync("ohlcv") == "2026-02-04"
    assert captured["sql"] == s._LATEST_SQL["ohlcv"]

    captured["ret"] = "2026-02-05 00:00:00"
    assert s.table_latest_trade_date_sync("orders") == "2026-02-05"
    captured["ret"] = None
    assert s.table_latest_trade_date_sync("orders") is None

    with pytest.raises(ValueError):
        s.table_latest_trade_date_sync("bad-name")


def test_table_stats_sync_includes_missing_tables(monkeypatch):
    monkeypatch.setattr(s, "table_names_sync", lambda: ["ohlcv", "orders"])
    monkeypatch.setattr(s, "table_count_sync", lambda t: 10 if t == "ohlcv" else 0)
    monkeypatch.setattr(s, "table_latest_trade_date_sync", lambda t: "2026-01-02")

    out = s.table_stats_sync(["ohlcv", "missing"])
    assert out == [
        {"collection": "ohlcv", "count": 10, "latest_trade_date": "2026-01-02"},
        {"collection": "missing", "count": 0, "latest_trade_date": None},
    ]


def test_table_meta_sync(monkeypatch):
    monkeypatch.setattr(s, "table_exists_sync", lambda t: False)
    assert s.table_meta_sync("x") is None

    monkeypatch.setattr(s, "table_exists_sync", lambda t: True)
    monkeypatch.setattr(s, "table_count_sync", lambda t: 0)
    monkeypatch.setattr(s, "table_latest_trade_date_sync", lambda t: "2026-01-02")
    assert s.table_meta_sync("x") == {"name": "x", "count": 0, "latest_trade_date": None}

    monkeypatch.setattr(s, "table_count_sync", lambda t: 3)
    assert s.table_meta_sync("x") == {"name": "x", "count": 3, "latest_trade_date": "2026-01-02"}


# --------------------------------------------------------------------------- #
# filter 编译与分页查询
# --------------------------------------------------------------------------- #
def test_compile_filter_rejects_bad_inputs():
    with pytest.raises(ValueError, match="JSON 对象"):
        s._compile_filter("t", ["a"], ["not", "dict"])
    with pytest.raises(ValueError, match="没有列"):
        s._compile_filter("t", ["a"], {"b": 1})
    with pytest.raises(ValueError, match="条件为空"):
        s._compile_filter("t", ["a"], {"a": {}})
    with pytest.raises(ValueError, match="不支持的运算符"):
        s._compile_filter("t", ["a"], {"a": {"$regex": "x"}})
    with pytest.raises(ValueError, match="需要数组"):
        s._compile_filter("t", ["a"], {"a": {"$in": "x"}})


def test_compile_filter_supported_operators():
    cols = ["a", "b"]
    assert s._compile_filter("t", cols, {}) == (None, [])

    sql_obj, params = s._compile_filter(
        "t",
        cols,
        {
            "a": None,
            "b": {"$eq": 1, "$ne": 2, "$gt": 3, "$gte": 4, "$lt": 5, "$lte": 6,
                  "$in": [1, 2], "$nin": [3, 4]},
        },
    )
    text = sql_obj.as_string(None)
    assert '"a" IS NULL' in text
    assert '"b" = %s' in text and '"b" <> %s' in text
    assert '"b" >= %s' in text and '"b" <= %s' in text
    assert '"b" = ANY(%s)' in text and '"b" <> ANY(%s)' in text
    assert params == [1, 2, 3, 4, 5, 6, [1, 2], [3, 4]]

    # 空 $in / $nin 退化为常量 FALSE / TRUE，不产生参数
    sql_in, p_in = s._compile_filter("t", cols, {"a": {"$in": []}})
    assert sql_in.as_string(None) == "FALSE" and p_in == []
    sql_nin, p_nin = s._compile_filter("t", cols, {"a": {"$nin": []}})
    assert sql_nin.as_string(None) == "TRUE" and p_nin == []

    # 标量等值与普通组合
    sql_eq, p_eq = s._compile_filter("t", cols, {"a": 5})
    assert sql_eq.as_string(None) == '"a" = %s' and p_eq == [5]


def test_query_table_sync_parameter_validation(monkeypatch):
    with pytest.raises(ValueError, match="page"):
        s.query_table_sync("t", page=0)
    with pytest.raises(ValueError, match="page_size"):
        s.query_table_sync("t", page_size=0)
    with pytest.raises(ValueError, match="page_size"):
        s.query_table_sync("t", page_size=201)
    with pytest.raises(ValueError, match="深分页"):
        s.query_table_sync("t", page=1002, page_size=10)

    monkeypatch.setattr(s, "table_columns_sync", lambda t: [])
    with pytest.raises(KeyError):
        s.query_table_sync("t")


def test_query_table_sync_with_filters_and_payload_merge(monkeypatch):
    monkeypatch.setattr(s, "table_columns_sync", lambda t: ["code", "trade_date", "payload"])
    monkeypatch.setattr(s, "_row_estimate_sync", lambda t: 50)
    monkeypatch.setattr(s, "_exact_count_sync", lambda t, w, p, timeout_ms=2000: 7)

    cols = [SimpleNamespace(name="code"), SimpleNamespace(name="trade_date"), SimpleNamespace(name="payload")]
    cur = FakeCursor(
        fetchall=[
            ("600000", "2026-01-02", {"code": "600000", "close": 10.0}),
            {"code": "600001", "trade_date": "2026-01-01", "payload": {"flag": True}},
        ],
        description=cols,
    )
    conn = _patch_conn(monkeypatch, cur)

    out = s.query_table_sync(
        "ohlcv",
        code=" 600000 ",
        start="2026-01-01",
        end="2026-01-02",
        filter_obj={"trade_date": {"$gte": "2026-01-01"}},
        page=2,
        page_size=5,
    )
    assert conn.tx_entered is True
    exec_sql, exec_params = cur.calls[-1]
    text = exec_sql.as_string(None)
    assert 'SELECT * FROM "ohlcv"' in text
    assert "code = %s" in text
    assert "trade_date >= %s::date" in text
    assert "trade_date < (%s::date + 1)" in text
    assert exec_params == ["600000", "2026-01-01", "2026-01-02", "2026-01-01", 5, 5]
    assert out["page"] == 2 and out["page_size"] == 5
    assert out["total_estimate"] == 7
    assert out["items"][0] == {"code": "600000", "trade_date": "2026-01-02", "close": 10.0}
    assert out["items"][1] == {"code": "600001", "trade_date": "2026-01-01", "flag": True}
    assert out["fields"] == ["code", "trade_date", "close", "flag"]


def test_query_table_sync_no_where_uses_estimate_and_other_order_columns(monkeypatch):
    monkeypatch.setattr(s, "table_columns_sync", lambda t: ["name", "created_at", "id"])
    monkeypatch.setattr(s, "table_count_sync", lambda t: 42)
    cur = FakeCursor(fetchall=[("n", "t", "i")], description=[SimpleNamespace(name="name"), SimpleNamespace(name="created_at"), SimpleNamespace(name="id")])
    _patch_conn(monkeypatch, cur)
    out = s.query_table_sync("t")
    sql_text = cur.calls[-1][0].as_string(None)
    assert "WHERE" not in sql_text
    assert 'ORDER BY "id" DESC, "name" DESC' in sql_text
    assert cur.calls[-1][1] == [10, 0]
    assert out["total_estimate"] == 42
    assert out["items"] == [{"name": "n", "created_at": "t", "id": "i"}]

    # 没有 id/created_at/trade_date 时用首列排序
    monkeypatch.setattr(s, "table_columns_sync", lambda t: ["beta", "alpha"])
    cur2 = FakeCursor(fetchall=[], description=[SimpleNamespace(name="beta"), SimpleNamespace(name="alpha")])
    _patch_conn(monkeypatch, cur2)
    s.query_table_sync("t")
    assert 'ORDER BY "beta" DESC' in cur2.calls[-1][0].as_string(None)

    # 有 where 但精确 count 失败 -> 用估计值；估计也没有 -> 0
    monkeypatch.setattr(s, "table_columns_sync", lambda t: ["code"])
    monkeypatch.setattr(s, "_row_estimate_sync", lambda t: 12)
    monkeypatch.setattr(s, "_exact_count_sync", lambda *a, **k: None)
    cur3 = FakeCursor(fetchall=[], description=[SimpleNamespace(name="code")])
    _patch_conn(monkeypatch, cur3)
    assert s.query_table_sync("t", code="x")["total_estimate"] == 12
    monkeypatch.setattr(s, "_row_estimate_sync", lambda t: None)
    assert s.query_table_sync("t", code="x")["total_estimate"] == 0


def test_query_table_sync_wraps_connection_errors(monkeypatch):
    monkeypatch.setattr(s, "table_columns_sync", lambda t: ["id"])
    monkeypatch.setattr(s, "table_count_sync", lambda t: 1)

    def boom():
        raise RuntimeError("connection lost")

    monkeypatch.setattr(s, "connection", boom)
    with pytest.raises(ValueError, match="查询表 t 失败"):
        s.query_table_sync("t")


# --------------------------------------------------------------------------- #
# async 包装
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_async_wrappers_delegate(monkeypatch):
    async def fake_run_sync(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(s, "run_sync", fake_run_sync)
    monkeypatch.setattr(s, "ping_sync", lambda: {"ok": True})
    monkeypatch.setattr(s, "table_names_sync", lambda: ["a"])
    monkeypatch.setattr(s, "table_columns_sync", lambda t: [t])
    monkeypatch.setattr(s, "table_exists_sync", lambda t: True)
    monkeypatch.setattr(s, "table_count_sync", lambda t, exact=False: 7 if exact else 3)
    monkeypatch.setattr(s, "table_stats_sync", lambda names: list(names))
    monkeypatch.setattr(s, "table_meta_sync", lambda t: {"name": t})
    monkeypatch.setattr(s, "query_table_sync", lambda t, **kw: {"t": t, **kw})

    assert await s.ping() == {"ok": True}
    assert await s.table_names() == ["a"]
    assert await s.table_columns("x") == ["x"]
    assert await s.table_exists("x") is True
    assert await s.table_count("x") == 3
    assert await s.table_count("x", exact=True) == 7
    assert await s.table_stats(["a", "b"]) == ["a", "b"]
    assert await s.table_meta("x") == {"name": "x"}
    assert await s.query_table("x", page=2) == {"t": "x", "page": 2}
