"""market_store 隔离单测：假连接 / 假 upsert_rows，不连接真实库。

覆盖读仓储 SQL 参数拼接、类型转换、写入行构造、板块整体替换事务与全部 async 包装。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone

import pytest

from zstock.data_management.stores import market_store as ms


# ===========================================================================
# 基础工具
# ===========================================================================
def test_safe_columns():
    assert ms._safe_columns(None, ["a", "b"]) == ["a", "b"]
    assert ms._safe_columns([], ["a", "b"]) == ["a", "b"]
    assert ms._safe_columns(["b", "x"], ["a", "b"]) == ["b"]
    assert ms._safe_columns(["x", "y"], ["a", "b"]) == ["a", "b"]


def test_latest_trade_date_sync(monkeypatch):
    captured = []

    def fake_fetch_one(sql, params=None):
        captured.append(params)
        return {"trade_date": date(2026, 1, 2)}

    monkeypatch.setattr(ms, "fetch_one", fake_fetch_one)
    assert ms.latest_trade_date_sync("D") == "2026-01-02"
    assert captured[-1] == ("D",)
    assert ms.latest_trade_date_sync("D", before="2026-01-03") == "2026-01-02"
    assert captured[-1] == ("D", "2026-01-03")

    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: None)
    assert ms.latest_trade_date_sync() == ""
    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: {"trade_date": "2026-01-02 00:00:00"})
    assert ms.latest_trade_date_sync() == "2026-01-02"


def test_latest_trade_date_on_or_before_sync(monkeypatch):
    captured = []

    def fake_fetch_one(sql, params=None):
        captured.append((sql, params))
        return {"trade_date": datetime(2026, 1, 2)}

    monkeypatch.setattr(ms, "fetch_one", fake_fetch_one)
    assert ms.latest_trade_date_on_or_before_sync() == "2026-01-02"
    assert captured[-1][1] == ["D"]
    assert ms.latest_trade_date_on_or_before_sync("2026-01-03", code="399300") == "2026-01-02"
    assert captured[-1][1] == ["D", "399300", "2026-01-03"]
    assert "code = %s" in captured[-1][0]

    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: None)
    assert ms.latest_trade_date_on_or_before_sync() == ""


def test_ohlcv_readers(monkeypatch):
    monkeypatch.setattr(
        ms,
        "fetch_all",
        lambda sql, params=None: [{"code": "600000", "trade_date": date(2026, 1, 2), "close": 10.0}],
    )
    out = ms.ohlcv_rows_sync("600000", "D", "2026-01-01", "2026-01-02")
    assert out == [{"code": "600000", "trade_date": "2026-01-02", "close": 10.0}]

    assert ms.ohlcv_batch_chunk_sync([], "D", "2026-01-01", "2026-01-02") == []
    out = ms.ohlcv_batch_chunk_sync(["600000"], "D", "2026-01-01", "2026-01-02", columns=["close", "bad"])
    assert out[0]["close"] == 10.0
    assert ms.ohlcv_series_sync("600000", "D", columns=["close"]) == out

    # traded_codes：end 为空和给定两个分支，空 code 会被过滤
    monkeypatch.setattr(
        ms, "fetch_all", lambda sql, params=None: [{"code": "600000"}, {"code": ""}, {"other": 1}]
    )
    assert ms.traded_codes_sync("2026-01-02", None, "D") == ["600000"]
    assert ms.traded_codes_sync("2026-01-02", "2026-01-03", "D") == ["600000"]

    # trade_dates：跳过 None，兼容 date/datetime/str
    monkeypatch.setattr(
        ms,
        "fetch_all",
        lambda sql, params=None: [
            {"trade_date": None},
            {"trade_date": date(2026, 1, 2)},
            {"trade_date": datetime(2026, 1, 3, 0, 0)},
            {"trade_date": "2026-01-04"},
        ],
    )
    assert ms.trade_dates_sync("2026-01-01", "2026-01-05") == [
        "2026-01-02",
        "2026-01-03",
        "2026-01-04",
    ]


def test_stock_info_and_names(monkeypatch):
    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: {"code": "600000", "name": "浦发银行"})
    assert ms.stock_info_sync("600000") == {"code": "600000", "name": "浦发银行"}
    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: None)
    assert ms.stock_info_sync("600000") is None

    monkeypatch.setattr(ms, "fetch_all", lambda sql, params=None: [{"code": "600000"}])
    assert ms.all_stocks_sync() == [{"code": "600000"}]

    assert ms.stock_names_sync([]) == {}
    assert ms.stock_names_sync(["", None]) == {}

    calls = []

    def fake_names_fetch(sql, params=None):
        calls.append(sql)
        if "FROM stock_info" in sql:
            return [{"code": "600000", "name": " 浦发银行 "}]
        return [{"code": "000001", "name": "平安银行"}]

    monkeypatch.setattr(ms, "fetch_all", fake_names_fetch)
    out = ms.stock_names_sync(["600000", "000001"])
    assert out == {"600000": "浦发银行", "000001": "平安银行"}
    assert len(calls) == 2 and "FROM ohlcv" in calls[1]


def test_capital_flow_and_lhb_readers(monkeypatch):
    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: {"code": "600000", "name": "x"})
    assert ms.capital_flow_one_sync("600000", "2026-01-02", "D") == {"code": "600000", "name": "x"}
    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: None)
    assert ms.capital_flow_one_sync("600000", "2026-01-02", "D") is None

    assert ms.capital_flow_rows_sync([], "D", "2026-01-01", "2026-01-02") == []
    monkeypatch.setattr(ms, "fetch_all", lambda sql, params=None: [{"code": "600000"}])
    assert ms.capital_flow_rows_sync(["600000"], "D", "2026-01-01", "2026-01-02", descending=True) == [
        {"code": "600000"}
    ]
    assert ms.capital_flow_rows_sync(["600000"], "D", "2026-01-01", "2026-01-02", columns=["name"]) == [
        {"code": "600000"}
    ]

    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: {"code": "600000"})
    assert ms.lhb_one_sync("600000", "2026-01-02") == {"code": "600000"}
    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: None)
    assert ms.lhb_one_sync("600000", "2026-01-02") is None
    assert ms.lhb_rows_sync([], "2026-01-01", "2026-01-02") == []
    assert ms.lhb_rows_sync(["600000"], "2026-01-01", "2026-01-02", descending=True) == [
        {"code": "600000"}
    ]


def test_sector_readers_and_prefix(monkeypatch):
    assert ms._like_prefix("a%b_c\\d") == "a\\%b\\_c\\\\d%"
    captured = []

    def fake_fetch_all(sql, params=None):
        captured.append(params)
        return [{"sector_code": "S1", "stocks": ["600000"]}]

    monkeypatch.setattr(ms, "fetch_all", fake_fetch_all)
    assert ms.sector_list_sync("S%") == [{"sector_code": "S1", "stocks": ["600000"]}]
    assert captured[-1][1] == "S\\%%"
    assert ms.sector_list_sync(None, source="other", limit=5) == [{"sector_code": "S1", "stocks": ["600000"]}]
    assert captured[-1] == ("other", "%", 5)

    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: {"codes": ["600001", "600000"]})
    assert ms.sector_members_sync("S1") == ["600001", "600000"]
    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: {"codes": None})
    assert ms.sector_members_sync("S1") is None
    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: None)
    assert ms.sector_members_sync("S1") is None

    assert ms.sector_members_batch_sync([]) == {}
    monkeypatch.setattr(
        ms,
        "fetch_all",
        lambda sql, params=None: [
            {"sector_code": "S1", "codes": ["600000"]},
            {"sector_code": "S2", "codes": None},
        ],
    )
    assert ms.sector_members_batch_sync(["S1", "S2"]) == {"S1": ["600000"]}


def test_fundamental_readers(monkeypatch):
    monkeypatch.setattr(ms, "fetch_all", lambda sql, params=None: [{"code": "600000", "bps": 1.0}])
    assert ms.pershare_rows_sync() == [{"code": "600000", "bps": 1.0}]
    assert ms.pershare_rows_sync("2026-01-02") == [{"code": "600000", "bps": 1.0}]

    assert ms.pershare_field_rows_sync("bps") == [{"code": "600000", "bps": 1.0}]
    assert ms.pershare_field_rows_sync("roe", "2026-01-02") == [{"code": "600000", "bps": 1.0}]
    with pytest.raises(ValueError, match="无字段"):
        ms.pershare_field_rows_sync("bad_field")

    assert ms.holder_rows_sync() == [{"code": "600000", "bps": 1.0}]
    assert ms.holder_rows_sync("2026-01-02") == [{"code": "600000", "bps": 1.0}]


# ===========================================================================
# 写入行转换
# ===========================================================================
def test_scalar_converters():
    class Num:
        def __init__(self, v):
            self.v = v

        def item(self):
            return self.v

    assert ms._num(None) is None
    assert ms._num(Num(1.5)) == 1.5
    assert ms._num("2.5") == 2.5
    assert ms._num("bad") is None
    assert ms._num(float("nan")) is None
    assert ms._num(float("inf")) is None
    assert ms._int("3.9") == 3
    assert ms._int(None) is None
    assert ms._txt(None) is None
    assert ms._txt(float("nan")) is None
    assert ms._txt("  ") is None
    assert ms._txt(" x ") == "x"
    assert ms._day10(None) is None
    assert ms._day10(datetime(2026, 1, 2, 3)) == "2026-01-02"
    assert ms._day10(date(2026, 1, 2)) == "2026-01-02"
    assert ms._day10("2026-01-02T10:00:00") == "2026-01-02"
    assert ms._day10("2026") is None


def test_ohlcv_and_utc_ts_converters():
    assert ms._ohlcv_ts(None) is None
    naive = datetime(2026, 1, 2, 3)
    aware = datetime(2026, 1, 2, 3, tzinfo=timezone.utc)
    assert ms._ohlcv_ts(naive) is naive
    assert ms._ohlcv_ts(aware) == naive
    assert ms._ohlcv_ts(date(2026, 1, 2)) == datetime(2026, 1, 2)
    assert ms._ohlcv_ts("2026-01-02") == datetime(2026, 1, 2)
    assert ms._ohlcv_ts("2026-01-02 03:04:05") == datetime(2026, 1, 2, 3, 4, 5)
    assert ms._ohlcv_ts("2026-01-02T03:04:05") == datetime(2026, 1, 2, 3, 4, 5)
    assert ms._ohlcv_ts("  ") is None
    assert ms._ohlcv_ts("bad") is None

    assert ms._utc_ts(None) is None
    assert ms._utc_ts("  ") is None
    assert ms._utc_ts("bad") is None
    assert ms._utc_ts("2026-01-02T03:00:00") == datetime(2026, 1, 2, 3, tzinfo=timezone.utc)
    assert ms._utc_ts(date(2026, 1, 2)) == datetime(2026, 1, 2, tzinfo=timezone.utc)
    assert ms._utc_ts(naive) == datetime(2026, 1, 2, 3, tzinfo=timezone.utc)
    assert ms._utc_ts(aware) == aware
    assert ms._utc_ts(123) is None


def test_ohlcv_record_row_and_upsert(monkeypatch):
    assert ms._ohlcv_record_row({"code": "600000", "period": "D"}) is None
    assert ms._ohlcv_record_row({"trade_date": "2026-01-02", "period": "D"}) is None
    assert ms._ohlcv_record_row({"trade_date": "2026-01-02", "code": "600000"}) is None

    row = ms._ohlcv_record_row(
        {
            "code": "600000",
            "period": "D",
            "trade_date": "2026-01-02",
            "open": "1.0",
            "high": None,
            "low": 0.5,
            "close": float("nan"),
            "preClose": 0.9,
            "volume": 100,
            "suspendFlag": 1,
            "name": "x",
        }
    )
    assert row is not None and len(row) == len(ms.OHLCV_COLUMNS)
    assert row[0] == "600000" and row[1] == datetime(2026, 1, 2) and row[2] == "D"
    assert row[6] is None and row[7] == 0.9 and row[15] == 1

    # snake_case 优先
    row2 = ms._ohlcv_record_row(
        {"code": "600000", "period": "D", "trade_date": "2026-01-02", "pre_close": 1.1, "suspend_flag": 0}
    )
    assert row2[7] == 1.1 and row2[15] == 0

    called = []

    def fake_upsert(table, cols, rows, conflict_columns=None, batch_size=None):
        called.append((table, cols, len(rows), conflict_columns, batch_size))

    monkeypatch.setattr(ms, "upsert_rows", fake_upsert)
    assert ms.upsert_ohlcv_records_sync([]) == 0
    assert ms.upsert_ohlcv_records_sync([{"code": "x"}]) == 0
    assert called == []
    n = ms.upsert_ohlcv_records_sync(
        [
            {"code": "600000", "period": "D", "trade_date": "2026-01-02", "close": 10},
            {"code": "600000"},  # 无效被跳过
        ],
        batch_size=10,
    )
    assert n == 1
    assert called[0][0] == "ohlcv" and called[0][3] == ("code", "trade_date", "period")
    assert called[0][4] == 10


def test_scale_and_count_ohlcv(monkeypatch):
    with pytest.raises(ValueError, match="复权比例无效"):
        ms.scale_ohlcv_history_sync("600000", "2026-01-02", 0)

    captured = {}

    def fake_execute(sql, params):
        captured["sql"] = sql
        captured["params"] = params
        return 7

    monkeypatch.setattr(ms, "execute", fake_execute)
    assert ms.scale_ohlcv_history_sync("600000", "2026-01-02", 2) == 7
    assert captured["params"] == (2.0, 2.0, 2.0, 2.0, 2.0, 2.0, "600000", "2026-01-02")

    monkeypatch.setattr(
        ms,
        "fetch_all",
        lambda sql, params=None: [{"code": "600000", "adj_factor": 1.5, "first_day": date(2020, 1, 2)}],
    )
    assert ms.last_adj_factor_before_sync(["600000"], "2026-01-02") == {
        "600000": {"adj_factor": 1.5, "first_day": "2020-01-02"}
    }

    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: {"n": 5})
    assert ms.count_ohlcv_day_sync("2026-01-02") == 5
    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: None)
    assert ms.count_ohlcv_day_sync("2026-01-02", exclude_codes=["399300"]) == 0


def test_capital_flow_record_row_and_upsert(monkeypatch):
    assert ms._capflow_record_row({"code": "600000", "period": "D"}) is None
    assert ms._capflow_record_row({"trade_date": "2026-01-02", "period": "D"}) is None
    assert ms._capflow_record_row({"trade_date": "2026-01-02", "code": "600000"}) is None

    row = ms._capflow_record_row(
        {
            "code": "600000",
            "trade_date": "2026-01-02 10:00:00",
            "name": "x",
            "main_net": "1.5",
            "updated_at": "2026-01-02T03:00:00",
        },
        default_period="D",
    )
    assert row is not None and len(row) == len(ms.CAPITAL_FLOW_COLUMNS)
    assert row[0] == "600000" and row[1] == "2026-01-02" and row[2] == "D"
    assert row[-1] == datetime(2026, 1, 2, 3, tzinfo=timezone.utc)

    called = []
    monkeypatch.setattr(
        ms, "upsert_rows", lambda table, cols, rows, conflict_columns=None, batch_size=None: called.append((table, len(rows)))
    )
    assert ms.upsert_capital_flow_records_sync([]) == 0
    assert ms.upsert_capital_flow_records_sync([{"code": "x"}]) == 0
    assert called == []
    assert ms.upsert_capital_flow_records_sync(
        [{"code": "600000", "trade_date": "2026-01-02", "period": "D"}], batch_size=3
    ) == 1
    assert called == [("capital_flow", 1)]

    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: {"n": "4"})
    assert ms.count_capital_flow_day_sync("2026-01-02", period="D") == 4
    assert ms.count_capital_flow_day_sync("2026-01-02") == 4
    monkeypatch.setattr(ms, "fetch_one", lambda sql, params=None: None)
    assert ms.count_capital_flow_day_sync("2026-01-02") == 0


def test_lhb_record_row_and_upsert(monkeypatch):
    assert ms._lhb_record_row({"code": "600000"}) is None
    assert ms._lhb_record_row({"trade_date": "2026-01-02"}) is None
    row = ms._lhb_record_row(
        {"code": "600000", "trade_date": "2026-01-02", "reasons": "举牌", "buy_value": 1, "updated_at": "2026-01-02"}
    )
    assert row[0] == "600000" and row[1] == "2026-01-02"
    # 标量 reasons 被包成单元素列表
    assert row[6].obj == ["举牌"]
    row_dict = ms._lhb_record_row({"code": "600000", "trade_date": "2026-01-02", "reasons": {"a": 1}})
    assert row_dict[6].obj == {"a": 1}
    row_none = ms._lhb_record_row({"code": "600000", "trade_date": "2026-01-02", "reasons": None})
    assert row_none[6].obj == []

    called = []
    monkeypatch.setattr(
        ms, "upsert_rows", lambda table, cols, rows, conflict_columns=None, batch_size=None: called.append((table, len(rows)))
    )
    assert ms.upsert_lhb_records_sync([]) == 0
    assert called == []
    assert ms.upsert_lhb_records_sync([{"code": "600000", "trade_date": "2026-01-02"}]) == 1
    assert called == [("lhb", 1)]


class _FakeCursor:
    def __init__(self):
        self.executemany_calls = []
        self.execute_calls = []
        self.rowcount = 2

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def executemany(self, sql, rows):
        self.executemany_calls.append((sql, list(rows)))

    def execute(self, sql, params=None):
        self.execute_calls.append((sql, params))


class _FakeConn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        return self.cur


def test_replace_sector_source_sync(monkeypatch):
    assert ms.replace_sector_source_sync("xtquant", []) == {"written": 0, "deleted_stale": 0, "members": 0}
    assert ms.replace_sector_source_sync("xtquant", [{"sector_code": ""}]) == {
        "written": 0,
        "deleted_stale": 0,
        "members": 0,
    }

    cur = _FakeCursor()

    @contextmanager
    def fake_transaction():
        yield _FakeConn(cur)

    monkeypatch.setattr(ms, "transaction", fake_transaction)
    out = ms.replace_sector_source_sync(
        "xtquant",
        [
            {
                "sector_code": "S1",
                "sector_name": "银行",
                "stocks": ["600000", "600000", "", None, "600001"],
                "updated_at": "2026-01-02",
            },
            {"sector_code": "S2", "sector_name": "证券", "stocks": []},
        ],
    )
    assert out == {"written": 2, "deleted_stale": 2, "members": 2}
    assert len(cur.executemany_calls[0][1]) == 2
    assert len(cur.executemany_calls[1][1]) == 2
    assert len(cur.execute_calls) == 2
    # 去重且过滤空成员
    assert cur.executemany_calls[1][1] == [("S1", "xtquant", "600000"), ("S1", "xtquant", "600001")]

    # 无成员时不执行成员插入
    cur2 = _FakeCursor()
    monkeypatch.setattr(ms, "transaction", lambda: _CtxConn(cur2))
    out2 = ms.replace_sector_source_sync("xtquant", [{"sector_code": "S1", "stocks": []}])
    assert out2 == {"written": 1, "deleted_stale": 2, "members": 0}
    assert len(cur2.executemany_calls) == 1


class _CtxConn:
    def __init__(self, cur):
        self.cur = cur

    def __enter__(self):
        return _FakeConn(self.cur)

    def __exit__(self, *exc):
        return False


# ===========================================================================
# async 包装
# ===========================================================================
@pytest.mark.asyncio
async def test_market_store_async_wrappers_delegate(monkeypatch):
    seen = []

    async def fake_run_sync(fn, *args, **kwargs):
        seen.append((fn.__name__, args, kwargs))
        return "ok"

    monkeypatch.setattr(ms, "run_sync", fake_run_sync)

    calls = [
        (ms.ohlcv_rows("600000", "D", "s", "e"), "ohlcv_rows_sync"),
        (ms.ohlcv_batch_chunk(["600000"], "D", "s", "e"), "ohlcv_batch_chunk_sync"),
        (ms.traded_codes("s", None, "D"), "traded_codes_sync"),
        (ms.latest_trade_date("D", "b"), "latest_trade_date_sync"),
        (ms.ohlcv_series("600000"), "ohlcv_series_sync"),
        (ms.latest_trade_date_on_or_before("2026-01-02", "D", "399300"), "latest_trade_date_on_or_before_sync"),
        (ms.trade_dates("s", "e"), "trade_dates_sync"),
        (ms.stock_info("600000"), "stock_info_sync"),
        (ms.all_stocks(), "all_stocks_sync"),
        (ms.stock_names(["600000"]), "stock_names_sync"),
        (ms.capital_flow_one("600000", "2026-01-02", "D"), "capital_flow_one_sync"),
        (ms.capital_flow_rows(["600000"], "D", "s", "e", descending=True), "capital_flow_rows_sync"),
        (ms.lhb_one("600000", "2026-01-02"), "lhb_one_sync"),
        (ms.lhb_rows(["600000"], "s", "e", descending=True), "lhb_rows_sync"),
        (ms.sector_list("S"), "sector_list_sync"),
        (ms.sector_members("S1"), "sector_members_sync"),
        (ms.sector_members_batch(["S1"]), "sector_members_batch_sync"),
        (ms.pershare_rows(), "pershare_rows_sync"),
        (ms.holder_rows(), "holder_rows_sync"),
        (ms.pershare_field_rows("bps"), "pershare_field_rows_sync"),
        (ms.upsert_ohlcv_records([]), "upsert_ohlcv_records_sync"),
        (ms.upsert_capital_flow_records([]), "upsert_capital_flow_records_sync"),
        (ms.upsert_lhb_records([]), "upsert_lhb_records_sync"),
        (ms.replace_sector_source("xtquant", []), "replace_sector_source_sync"),
        (ms.count_ohlcv_day("2026-01-02"), "count_ohlcv_day_sync"),
        (ms.count_capital_flow_day("2026-01-02"), "count_capital_flow_day_sync"),
        (ms.scale_ohlcv_history("600000", "2026-01-02", 2), "scale_ohlcv_history_sync"),
        (ms.last_adj_factor_before(["600000"], "2026-01-02"), "last_adj_factor_before_sync"),
    ]
    for coro, name in calls:
        assert await coro == "ok"
        assert seen[-1][0] == name
