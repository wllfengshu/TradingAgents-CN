"""audit_db_completeness：审计脚本纯函数与异步分支的离线单测。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from zstock.data_management.script import audit_db_completeness as adc


class _Cursor:
    def __init__(self, rows):
        self.rows = list(rows)

    async def to_list(self, n=None):
        return list(self.rows) if n is None else list(self.rows[:n])

    def sort(self, key, direction=1):
        self.rows.sort(key=lambda x: x.get(key) or "", reverse=direction < 0)
        return self


class _Col:
    def __init__(self, rows=None, *, agg=None, count_error=False, index_error=False,
                 estimated_error=False, timeout=False):
        self.rows = list(rows or [])
        self._agg = agg or (lambda pipe: [])
        self.count_error = count_error
        self.index_error = index_error
        self.estimated_error = estimated_error
        self.timeout = timeout
        self.pipes = []

    async def estimated_document_count(self):
        if self.estimated_error:
            raise RuntimeError("est failed")
        return len(self.rows)

    async def count_documents(self, query=None):
        if self.count_error:
            raise RuntimeError("count failed")
        return len(self.rows)

    async def find_one(self, query=None, sort=None, projection=None):
        rows = list(self.rows)
        if sort:
            for field, direction in reversed(sort):
                rows.sort(key=lambda x: x.get(field) or "", reverse=direction < 0)
        return dict(rows[0]) if rows else None

    async def distinct(self, field, query=None):
        return [r.get(field) for r in self.rows if field in r]

    async def index_information(self):
        if self.index_error:
            raise RuntimeError("index unavailable")
        return {}

    def aggregate(self, pipe, allowDiskUse=False):
        self.pipes.append(pipe)
        rows = self._agg(pipe)
        if self.timeout:
            async def _slow(n=None):
                raise asyncio.TimeoutError()
            return SimpleNamespace(to_list=_slow)
        return _Cursor(rows)


class _DB:
    def __init__(self, cols=None, names=None):
        self.name = "fake_db"
        self.cols = cols or {}
        self.names = names or list(self.cols)

    def __getitem__(self, name):
        return self.cols.setdefault(name, _Col())

    async def list_collection_names(self):
        return list(self.names)


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, None),
        (datetime(2026, 7, 1), "2026-07-01"),
        ("20260701", "2026-07-01"),
        ("2026-07-01", "2026-07-01"),
        ("  ", None),
        ("", None),
        (12345678, "1234-56-78"),
    ],
)
def test_as_ymd(value, expected):
    assert adc._as_ymd(value) == expected


def test_infer_key_known_and_unknown():
    assert adc._infer_key(None, "zstock_ohlcv") == ["code", "trade_date", "period"]
    assert adc._infer_key(None, "unknown_table") == []
    assert adc._infer_key({"task_id": "t1", "trade_date": "2026-07-01", "period": "D", "data_source": "x"}, "custom") == [
        "task_id", "trade_date", "data_source"
    ]
    assert adc._infer_key({"code": "600000", "source": "a"}, "stock_basic_info_extra") == ["code", "source"]


def test_unique_index_covers():
    idx = {
        "idx_a": {"unique": False, "key": [("code", 1), ("trade_date", 1)]},
        "idx_b": {"unique": True, "key": [("code", 1), ("trade_date", 1), ("extra", 1)]},
    }
    assert adc._unique_index_covers(idx, ["code", "trade_date"]) == "idx_b"
    assert adc._unique_index_covers(idx, []) is None
    assert adc._unique_index_covers(idx, ["sector_code", "trade_date"]) is None


@pytest.mark.asyncio
async def test_load_trade_days_prefers_factor_market_then_ohlcv():
    db = _DB({
        "zstock_factor_market": _Col([{"trade_date": "2026-07-02"}, {"trade_date": "20260701"}]),
        "zstock_ohlcv": _Col([{"trade_date": "2026-06-30"}]),
    })
    assert await adc._load_trade_days(db, "2026-06-01", "2026-07-10") == ["2026-07-01", "2026-07-02"]

    db2 = _DB({"zstock_ohlcv": _Col([{"trade_date": "2026-06-30"}])})
    assert await adc._load_trade_days(db2, "2026-06-01", "2026-07-10") == ["2026-06-30"]
    assert await adc._load_trade_days(_DB({}), "2026-06-01", "2026-07-10") == []


@pytest.mark.asyncio
async def test_date_minmax_and_distinct_dates_in_window():
    col = _Col([{"trade_date": "2026-07-01"}, {"trade_date": "2026-07-03"}])
    assert await adc._date_minmax(col, "trade_date") == {"date_min": "2026-07-01", "date_max": "2026-07-03"}
    assert await adc._date_minmax(_Col(), "trade_date") == {}

    col2 = _Col(agg=lambda pipe: [{"_id": "20260701"}, {"_id": "2026-07-02"}, {"_id": None}])
    assert await adc._distinct_dates_in_window(col2, "trade_date", "2026-07-01", "2026-07-03") == [
        "2026-07-01", "2026-07-02"
    ]


@pytest.mark.asyncio
async def test_dup_in_window_branches():
    assert (await adc._dup_in_window(_Col(), [], "trade_date", "2026-01-01", "2026-07-01", large=False))["reason"] == "no_key"

    r = await adc._dup_in_window(_Col(), ["code"], None, "2026-01-01", "2026-07-01", large=True)
    assert r["checked"] is False
    assert r["reason"] == "large_without_date_field_skip_full_scan"

    facet = [{"stats": [{"dup_groups": 2, "extra_docs": 3}], "samples": [{"_id": {"code": "600000"}, "n": 3}]}]
    r2 = await adc._dup_in_window(
        _Col(agg=lambda pipe: facet), ["code"], "trade_date", "2026-01-01", "2026-07-01", large=True
    )
    assert r2["checked"] is True
    assert r2["scope"] == "window_tail_180d"
    assert r2["dup_groups"] == 2 and r2["extra_docs"] == 3
    assert r2["samples"][0]["n"] == 3

    r3 = await adc._dup_in_window(
        _Col(agg=lambda pipe: facet), ["code"], "trade_date", "2026-01-01", "2026-07-01", large=False
    )
    assert r3["scope"] == "full"
    assert r3["dup_groups"] == 2

    class _Boom(_Col):
        def aggregate(self, pipe, allowDiskUse=False):
            raise RuntimeError("mongo down")

    r4 = await adc._dup_in_window(_Boom(), ["code"], "trade_date", "2026-01-01", "2026-07-01", large=False)
    assert r4["checked"] is False and "mongo down" in r4["reason"]


@pytest.mark.asyncio
async def test_code_gaps_normal_and_timeout():
    col = _Col(agg=lambda pipe: [{"_id": "2026-07-01"}, {"_id": "20260702"}])
    out = await adc._code_gaps(
        col, "code", "trade_date", ["600000", "000001"],
        ["2026-07-01", "2026-07-02", "2026-07-03"], "2026-07-01", "2026-07-03",
    )
    assert out["checked"] is True
    assert out["codes_with_gaps"] == 2
    assert out["worst"][0]["missing_n"] == 1
    assert out["perfect"] == []

    perfect = await adc._code_gaps(
        col, "code", "trade_date", ["600000"],
        ["2026-07-01", "2026-07-02"], "2026-07-01", "2026-07-03",
    )
    assert perfect["perfect"] == ["600000"]

    timed = _Col(timeout=True)
    out2 = await adc._code_gaps(timed, "code", "trade_date", ["600000"], ["2026-07-01"], "2026-07-01", "2026-07-01")
    assert out2["worst"][0]["error"] == "timeout_60s"


@pytest.mark.asyncio
async def test_audit_one_system_and_error_paths():
    db = _DB({"broken": _Col(estimated_error=True)})
    assert (await adc.audit_one(db, "system.indexes", "2026-01-01", "2026-07-01", [], []))["skipped"] is True
    res = await adc.audit_one(db, "broken", "2026-01-01", "2026-07-01", [], [])
    assert "estimated_count" in res["error"]


@pytest.mark.asyncio
async def test_audit_one_full_flow_with_unique_index():
    col = _Col(
        [{"code": "600000", "trade_date": "2026-07-01"}],
        agg=lambda pipe: [{"_id": "2026-07-01"}],
    )
    async def _idx():
        return {"code_1": {"unique": True, "key": [("code", 1), ("trade_date", 1), ("period", 1)]}}
    col.index_information = _idx
    db = _DB({"zstock_ohlcv": col})
    res = await adc.audit_one(db, "zstock_ohlcv", "2026-07-01", "2026-07-01", ["2026-07-01"], ["600000"])
    assert res["count_mode"] == "exact"
    assert res["duplicates"]["unique_index"] == "code_1"
    assert res["calendar_coverage_pct"] == 100.0
    assert res["code_coverage"]["checked"] is True
    assert "null_key_docs" in res


@pytest.mark.asyncio
async def test_audit_one_large_table_and_index_error():
    # 用 estimated_document_count 近似大表，不真的构造十万行
    col = _Col([{"trade_date": "2026-07-01", "code": "600000"}], index_error=True)
    async def _est():
        return adc.LARGE_N + 1
    col.estimated_document_count = _est
    db = _DB({"unknown_large": col})
    res = await adc.audit_one(db, "unknown_large", "2026-07-01", "2026-07-01", ["2026-07-01"], ["600000"])
    assert res["large"] is True
    assert res["count_mode"] == "estimated"
    assert "indexes_error" in res
    assert "null_key_docs" not in res
    assert res["duplicates"]["scope"] == "window_tail_180d"


@pytest.mark.asyncio
async def test_quick_completeness_check_branches(monkeypatch):
    from zstock.common.utils import db_utils

    db = _DB({
        "zstock_factor_market": _Col([{"trade_date": "2026-07-01"}, {"trade_date": "2026-07-02"}]),
        "zstock_ohlcv": _Col(agg=lambda pipe: [{"_id": "2026-07-01", "n": 5000}]),
    })

    async def _init():
        return None

    monkeypatch.setattr(db_utils, "init_zstock_database", _init)
    monkeypatch.setattr(db_utils, "get_database", lambda: db)

    res = await adc.quick_completeness_check("2026-07-02", min_docs_per_day=200)
    assert res["ok"] is False
    assert res["thin_days"] == ["2026-07-02"]
    assert res["calendar_coverage_pct"] == 50.0

    db_full = _DB({
        "zstock_factor_market": _Col([{"trade_date": "2026-07-01"}, {"trade_date": "2026-07-02"}]),
        "zstock_ohlcv": _Col(agg=lambda pipe: [{"_id": "2026-07-01", "n": 5000}, {"_id": "2026-07-02", "n": 5000}]),
    })
    monkeypatch.setattr(db_utils, "get_database", lambda: db_full)
    res2 = await adc.quick_completeness_check("2026-07-02", min_docs_per_day=100)
    assert res2["ok"] is True

    db_empty = _DB({})
    monkeypatch.setattr(db_utils, "get_database", lambda: db_empty)
    res3 = await adc.quick_completeness_check("2026-07-02")
    assert res3["reason"] == "no_trade_calendar_in_window"


@pytest.mark.asyncio
async def test_main_async_writes_reports_and_issues(tmp_path, monkeypatch):
    from zstock.common.logging_setup import setup_logging
    from zstock.common.utils import db_utils

    db = _DB(
        {
            "zstock_factor_market": _Col([{"trade_date": "2026-07-01"}]),
            "zstock_ohlcv": _Col(
                [{"code": "600000", "trade_date": "2026-07-01"}],
                agg=lambda pipe: [{"_id": "2026-07-01"}],
            ),
        },
        names=["zstock_factor_market", "zstock_ohlcv", "system.namespaces"],
    )
    async def _init():
        return None
    async def _close():
        return None

    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(db_utils, "init_zstock_database", _init)
    monkeypatch.setattr(db_utils, "close_zstock_database", _close)
    monkeypatch.setattr(db_utils, "get_database", lambda: db)
    monkeypatch.setattr(adc, "audit_one", lambda *a, **k: _fake_audit(*a, **k))

    out = tmp_path / "audit.json"
    assert await adc.main_async(["--start", "2026-07-01", "--end", "2026-07-01", "--out", str(out)]) == 0
    summary = json.loads(out.read_text(encoding="utf-8"))
    assert summary["n_collections"] == 2
    assert len(summary["reports"]) == 2
    issues = json.loads(out.with_name("audit_issues.json").read_text(encoding="utf-8"))
    assert issues[0]["collection"] == "zstock_ohlcv"
    assert out.with_name("audit_compact.json").is_file()


async def _fake_audit(db, name, start, end, trade_days, probe_codes):
    if name == "zstock_ohlcv":
        return {
            "collection": name, "count": 100, "large": False,
            "date_min": "2026-07-01", "date_max": "2026-07-01",
            "calendar_coverage_pct": 100.0, "calendar_missing_days": 0,
            "duplicates": {"dup_groups": 1, "extra_docs": 1},
            "code_coverage": {"codes_with_gaps": 2},
        }
    return {"collection": name, "count": 1, "large": False}
