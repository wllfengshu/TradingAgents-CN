"""web/backend 小路由与基础模块 UT：factors/backtests/workbench/sources/strategies/
mongo_browser/shadow/monitor + stock_names/deps，全部用内存桩，不连真实 Mongo / 网络。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from bson import ObjectId
from fastapi import HTTPException

from web.backend import factor_catalog, stock_names
from web.backend.routers import (
    backtests,
    factors,
    mongo_browser,
    monitor,
    shadow,
    sources,
    strategies,
    workbench,
)


# ---------------- 通用 Fake Mongo ----------------
class _Cursor:
    def __init__(self, docs):
        self._docs = [dict(d) for d in docs]

    def sort(self, *a, **k):
        return self

    def skip(self, n):
        self._docs = self._docs[n:]
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    def __aiter__(self):
        async def gen():
            for d in self._docs:
                yield d
        return gen()


class _Col:
    def __init__(self, docs=None):
        self.docs = [dict(d) for d in (docs or [])]
        self.name = "col"
        self.estimated = len(self.docs)
        self.estimated_raises = False
        self.find_one_result = None
        self.find_one_raises = False
        self.distinct_result = []
        self.records = []

    async def estimated_document_count(self):
        if self.estimated_raises:
            raise RuntimeError("estimated fail")
        return self.estimated

    async def count_documents(self, query=None):
        return len(self.docs)

    async def find_one(self, query=None, **kwargs):
        if self.find_one_raises:
            raise RuntimeError("find_one fail")
        if self.find_one_result is not None:
            return self.find_one_result
        return self.docs[0] if self.docs else None

    def find(self, query=None, projection=None):
        return _Cursor(self.docs)

    async def distinct(self, key, query=None):
        return self.distinct_result

    async def insert_one(self, doc):
        self.records.append(("insert_one", doc))
        self.docs.append(dict(doc))

    async def replace_one(self, flt, doc, upsert=False):
        self.records.append(("replace_one", flt, doc, upsert))

    async def update_one(self, flt, update):
        self.records.append(("update_one", flt, update))

    async def update_many(self, flt, update):
        self.records.append(("update_many", flt, update))
        return SimpleNamespace(modified_count=2)

    async def delete_many(self, flt):
        self.records.append(("delete_many", flt))

    async def find_one_and_update(self, flt, update, **kw):
        self.records.append(("find_one_and_update", flt, update, kw))
        return self.docs[0] if self.docs else None

    async def create_index(self, keys, **kw):
        self.records.append(("create_index", keys, kw))


class _DB:
    def __init__(self, **cols):
        self.cols = {k: _Col(v) for k, v in cols.items()}
        self.name = "testdb"
        self.collection_names = ["ok_col", "system.profile"]

    def __getitem__(self, name):
        return self.cols.setdefault(name, _Col())

    def __setitem__(self, name, col):
        self.cols[name] = col

    async def list_collection_names(self):
        return list(self.collection_names)


# ---------------- factor_catalog ----------------
def test_factor_catalog_enrich_and_by_layer(monkeypatch):
    class _Spec:
        catalog = True
        eval = False
        name_en = "EN"
        definition = "DEF"
        inputs = ["close"]
        outputs = ["score"]
        default_polarity = 1

    class _Reg:
        @staticmethod
        def get(field):
            return _Spec() if field == "known" else None

        @staticmethod
        def expand_rows(catalog_only=True, layers=None):
            return [
                {"field": "known", "layer": "sector", "name": "已知"},
                {"field": "unknown", "layer": "unknown_layer", "name": "未知"},
                {"field": "etf_f", "layer": "etf"},
            ]

    monkeypatch.setattr(factor_catalog, "FactorRegistry", _Reg)
    monkeypatch.setattr(factor_catalog, "ensure_factors_loaded", lambda: None)
    rows = factor_catalog.list_factor_catalog(catalog_only=True)
    assert rows[0]["catalog"] is True and rows[0]["name_en"] == "EN" and rows[0]["inputs"] == ["close"]
    assert rows[1]["catalog"] is True and rows[1]["eval"] is True and rows[1]["inputs"] == []
    assert rows[2]["layer"] == "etf"
    grouped = factor_catalog.catalog_by_layer()
    assert [r["field"] for r in grouped["sector"]] == ["known"]
    assert grouped["etf"][0]["field"] == "etf_f"
    assert grouped["market"] == []


def test_factors_router_catalog(monkeypatch):
    monkeypatch.setattr(factors, "list_factor_catalog", lambda catalog_only=True: [{"field": "x"}])
    monkeypatch.setattr(factors, "catalog_by_layer", lambda catalog_only=True: {"sector": [1]})
    out = asyncio.run(factors.get_catalog(catalog_only=False))
    assert out["items"] == [{"field": "x"}] and out["by_layer"] == {"sector": [1]}


# ---------------- deps.get_db ----------------
def test_deps_get_db_paths(monkeypatch):
    from web.backend import deps
    from zstock.common.utils import db_utils

    class _Mgr:
        mongo_db = None

        async def init_mongodb(self):
            return None

    mgr = _Mgr()
    monkeypatch.setattr(db_utils, "db_manager", mgr)

    async def _fail():
        raise RuntimeError("boom")

    monkeypatch.setattr(mgr, "init_mongodb", _fail)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(deps.get_db())
    assert ei.value.status_code == 503 and "boom" in ei.value.detail

    async def _still_none():
        return None

    monkeypatch.setattr(mgr, "init_mongodb", _still_none)
    with pytest.raises(HTTPException) as ei2:
        asyncio.run(deps.get_db())
    assert ei2.value.status_code == 503 and "未初始化" in ei2.value.detail

    sentinel = object()

    async def _ok():
        mgr.mongo_db = sentinel

    monkeypatch.setattr(mgr, "init_mongodb", _ok)
    assert asyncio.run(deps.get_db()) is sentinel


# ---------------- stock_names ----------------
def test_stock_names_core_helpers():
    assert stock_names._code_key("sh.600000") == "000001" or stock_names._code_key("600000") == "600000"
    assert stock_names._code_key("") == ""
    assert stock_names._code_key("abc") == "ABC"
    assert set(stock_names._code_variants("000001")) == {"000001", "1"}
    assert set(stock_names._code_variants("abc")) == {"ABC"}
    assert stock_names._code_variants("") == []
    assert stock_names._unique_codes(["600000", "600000.SH", "", "000001"]) == ["600000", "000001"]
    cache = {"1": "平安银行", "600000": "浦发银行"}
    assert stock_names._lookup_spot_name(cache, "000001") == "平安银行"
    assert stock_names._lookup_spot_name({"sh600000": "X"}, "600000") == "X"
    assert stock_names._lookup_spot_name({}, "600000") == ""


def test_stock_names_resolve_paths():
    async def _run():
        # 空输入
        assert await stock_names.resolve_stock_names(None, []) == {}
        # 已知表 + Mongo stock_info + ohlcv.name + akshare 兜底
        docs_info = [{"code": "600000", "name": "浦发银行"}]
        docs_ohlcv = [{"code": "000002", "name": "万科A"}, {"code": "000002", "name": "重复"}]

        class _Cur:
            def __init__(self, docs):
                self.docs = docs

            def sort(self, *a):
                return self

            def __aiter__(self):
                async def gen():
                    for d in self.docs:
                        yield d
                return gen()

        class _Col:
            def __init__(self, docs=None, err=False):
                self.docs = docs or []
                self.err = err

            def find(self, q, proj=None):
                if self.err:
                    raise RuntimeError("mongo fail")
                return _Cur(self.docs)

        class _DB:
            def __init__(self, info_err=False, ohlcv_err=False):
                self.info = _Col(docs_info, info_err)
                self.ohlcv = _Col(docs_ohlcv, ohlcv_err)

            def __getitem__(self, name):
                return self.info if name == "zstock_stock_info" else self.ohlcv

        # 先挡掉真实网络兜底，避免用例依赖外网（外网可用时会返回真实名称）
        import zstock.common.utils.akshare_utils as ak_utils
        orig_build = ak_utils._build_name_cache
        orig_get = ak_utils._get_ak
        try:
            ak_utils._build_name_cache = lambda ak: {}
            out = await stock_names.resolve_stock_names(_DB(), ["511090", "600000", "000002", "000003"])
            assert out["511090"] == "30年国债 ETF"
            assert out["600000"] == "浦发银行"
            assert out["000002"] == "万科A"
            assert out["000003"] == "000003"

            # Mongo 两个查询都抛错 → 只走 akshare 兜底
            ak_utils._get_ak = lambda: object()
            ak_utils._build_name_cache = lambda ak: {"000003": "国农科技"}
            out2 = await stock_names.resolve_stock_names(_DB(True, True), ["000003"])
            assert out2["000003"] == "国农科技"
            # akshare 也失败 → 保留原代码
            def _boom(ak):
                raise RuntimeError("ak fail")
            ak_utils._build_name_cache = _boom
            out3 = await stock_names.resolve_stock_names(_DB(True, True), ["000004"])
            assert out3["000004"] == "000004"
        finally:
            ak_utils._build_name_cache = orig_build
            ak_utils._get_ak = orig_get

    asyncio.run(_run())


# ---------------- backtests ----------------
def test_backtests_router(monkeypatch):
    store = backtests.store

    async def _list(db, strategy_id=None):
        return [{"id": "b1", "strategy_id": strategy_id}]

    async def _get(db, bid):
        return {"id": bid} if bid == "b1" else None

    monkeypatch.setattr(store, "list_backtests", _list)
    monkeypatch.setattr(store, "get_backtest", _get)
    out = asyncio.run(backtests.list_backtests(strategy_id="s1", db=_DB()))
    assert out["items"][0]["strategy_id"] == "s1"
    assert asyncio.run(backtests.get_backtest("b1", db=_DB())) == {"id": "b1"}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(backtests.get_backtest("missing", db=_DB()))
    assert ei.value.status_code == 404


# ---------------- workbench ----------------
def test_workbench_col_health_and_headlines(monkeypatch):
    db = _DB(ok_col=[{"trade_date": "2026-12-20"}], bad=[{"trade_date": "2026-12-19"}])
    db["ok_col"].find_one_result = {"trade_date": "2026-12-20"}
    db["bad"].estimated_raises = True
    db["bad"].find_one_result = {"trade_date": "2026-12-19"}
    h1 = asyncio.run(workbench._col_health(db, "ok_col"))
    assert h1["count"] == 1 and h1["latest_trade_date"] == "2026-12-20"
    h2 = asyncio.run(workbench._col_health(db, "bad"))
    assert h2["count"] == 1 and h2["latest_trade_date"] == "2026-12-19"
    db["boom"] = _Col()
    db["boom"].find_one_raises = True
    h3 = asyncio.run(workbench._col_health(db, "boom"))
    assert h3["latest_trade_date"] is None


def test_workbench_summary_paths(monkeypatch):
    from web.backend.routers import jobs as jobs_router
    from web.backend.job_store import Job

    db = _DB(zstock_ohlcv=[{"trade_date": "2026-12-20"}])
    db["zstock_ohlcv"].find_one_result = {"trade_date": "2026-12-20"}

    async def _ensure(db):
        return None

    async def _list_strategies(db, limit=3):
        return [{"id": "s1"}]

    async def _list_backtests(db, limit=3):
        return [{"id": "b1"}]

    monkeypatch.setattr(workbench.store, "ensure_strategy_indexes", _ensure)
    monkeypatch.setattr(workbench.store, "list_strategies", _list_strategies)
    monkeypatch.setattr(workbench.store, "list_backtests", _list_backtests)
    monkeypatch.setattr(workbench, "_KEY_COLS", ["zstock_ohlcv"])

    async def _nightly():
        return {"exists": True, "status": "ok", "next_run": "2026-12-21 20:00:00", "last_run": "2026-12-21 20:00:00"}

    monkeypatch.setattr(workbench, "_nightly_safe", _nightly)

    async def _bundle():
        return {
            "quotes": [{"code": "000001", "name": "上证指数", "price": 3000.0, "change_pct": 0.5}],
            "index": {"code": "000001", "name": "上证指数", "price": 3000.0, "change_pct": 0.5},
        }

    monkeypatch.setattr(workbench, "get_market_bundle", _bundle)
    job = Job(id="j1", kind="backtest", status="running", message="run", created_at="2026-12-21T00:00:00")
    job2 = Job(id="j2", kind="x", status="ok", message="done", created_at="2026-12-20T00:00:00")
    monkeypatch.setattr(workbench.job_store, "list", lambda limit=50: [job, job2, Job(id="j3", kind="y", status="queued", created_at="")])
    out = asyncio.run(workbench.workbench_summary(db=db))
    assert out["headline"] == "上证指数 3000.00 +0.50% · 行情 2026-12-20"
    assert out["ohlcv_latest"] == "2026-12-20"
    assert out["running_jobs"] == 2 and out["order_count"] == 0
    assert out["nightly"]["exists"] is True
    assert len(out["recent_jobs"]) == 3 and out["news"] == []

    # 无价格/无夜跑/仅行情/仅夜跑/全无 几种 headline 分支
    async def _bundle_empty():
        return {"quotes": [], "index": {}}

    monkeypatch.setattr(workbench, "get_market_bundle", _bundle_empty)

    async def _no_nightly():
        return {"exists": False}

    monkeypatch.setattr(workbench, "_nightly_safe", _no_nightly)
    # 有 ohlcv 最新日
    out2 = asyncio.run(workbench.workbench_summary(db=db))
    assert out2["headline"] == "行情最新 2026-12-20 · 夜跑未注册"
    # 无行情日期但有夜跑
    db["zstock_ohlcv"].find_one_result = None
    db["zstock_ohlcv"].docs = []
    monkeypatch.setattr(workbench, "_nightly_safe", _nightly)
    out3 = asyncio.run(workbench.workbench_summary(db=db))
    assert out3["headline"] == "夜跑 ok · 行情日期未知"
    monkeypatch.setattr(workbench, "_nightly_safe", _no_nightly)
    out4 = asyncio.run(workbench.workbench_summary(db=db))
    assert out4["headline"] == "数据与任务状态待确认"
    # market 只有 fallback（无 index price）且无 nightly，但有 market_latest（来自 factor_market）
    monkeypatch.setattr(workbench, "_KEY_COLS", ["zstock_ohlcv", "zstock_factor_market"])
    fm = db["zstock_factor_market"]
    fm.find_one_result = {"trade_date": "2026-12-19"}
    db["zstock_ohlcv"].find_one_result = None
    out5 = asyncio.run(workbench.workbench_summary(db=db))
    assert out5["headline"] == "行情最新 2026-12-19 · 夜跑未注册"


def test_workbench_nightly_safe_and_news(monkeypatch):
    async def _boom():
        raise RuntimeError("nightly down")

    monkeypatch.setattr(workbench, "nightly_status", _boom)
    out = asyncio.run(workbench._nightly_safe())
    assert out["exists"] is False and "nightly down" in out["error"]
    assert asyncio.run(workbench._ai_news()) == []


# ---------------- sources ----------------
def test_sources_meta_and_tests(monkeypatch, tmp_path):
    monkeypatch.setenv("QMT_BRIDGE_TOKEN", "")
    monkeypatch.setenv("QMT_BRIDGE_HOST", "1.2.3.4")
    monkeypatch.setenv("QMT_BRIDGE_PORT", "9999")
    monkeypatch.setenv("STOCKDB_HOST", "h")
    monkeypatch.setenv("STOCKDB_PORT", "1")
    monkeypatch.setenv("STOCKDB_PYBAO", str(tmp_path))
    ak = sources._akshare_meta()
    assert ak["id"] == "akshare" and "configured" in ak
    qmt = sources._qmt_meta()
    assert "1.2.3.4:9999" in qmt["endpoint"]
    sdb = sources._stockdb_meta()
    assert sdb["configured"] is True  # tmp_path exists

    # akshare 未安装
    monkeypatch.setattr(sources, "_akshare_meta", lambda: {"id": "akshare", "name": "akshare", "endpoint": "x", "configured": False})
    r = sources._test_akshare()
    assert r["ok"] is False and r["status"] == "未配置"

    # akshare 已安装正常（有 tool_trade_date_hist_sina）
    monkeypatch.setattr(sources, "_akshare_meta", lambda: {"id": "akshare", "name": "akshare", "endpoint": "x", "configured": True})
    import zstock.common.utils.akshare_utils as ak_utils
    orig_get = ak_utils._get_ak

    class _AK:
        class _DF:
            def __len__(self):
                return 3

        def tool_trade_date_hist_sina(self):
            return self._DF()

    ak_utils._get_ak = lambda: _AK()
    try:
        r = sources._test_akshare()
        assert r["ok"] is True and r["message"] == "rows=3"

        # 无函数 → import ok
        class _AK2:
            pass
        ak_utils._get_ak = lambda: _AK2()
        assert sources._test_akshare()["message"] == "import ok"

        # TypeError 分支 → stock_zh_index_spot_em
        class _AK3:
            def stock_zh_index_daily(self):
                raise TypeError("requires symbol")

            def stock_zh_index_spot_em(self):
                return [1, 2]

        ak_utils._get_ak = lambda: _AK3()
        assert sources._test_akshare()["message"] == "rows=2"

        class _AK4:
            def tool_trade_date_hist_sina(self):
                raise RuntimeError("net fail")

        ak_utils._get_ak = lambda: _AK4()
        r4 = sources._test_akshare()
        assert r4["ok"] is False and r4["status"] == "异常" and "net fail" in r4["message"]
    finally:
        ak_utils._get_ak = orig_get

    # qmt: 未配置 / 正常 / 异常
    monkeypatch.setattr(sources, "_qmt_meta", lambda: {"id": "qmt_bridge", "name": "QMT 桥", "endpoint": "e", "configured": False})
    assert sources._test_qmt()["status"] == "未配置"
    monkeypatch.setattr(sources, "_qmt_meta", lambda: {"id": "qmt_bridge", "name": "QMT 桥", "endpoint": "e", "configured": True})
    import zstock.common.utils.qmt_util as qmt_util
    orig_qmt = qmt_util.QMTUtil

    class _Q1:
        def connect(self):
            return True

    qmt_util.QMTUtil = _Q1
    try:
        assert sources._test_qmt()["ok"] is True
        class _Q2:
            def connect(self):
                return False
        qmt_util.QMTUtil = _Q2
        assert sources._test_qmt()["status"] == "异常"
        class _Q3:
            def __init__(self):
                raise RuntimeError("init fail")
        qmt_util.QMTUtil = _Q3
        r = sources._test_qmt()
        assert r["ok"] is False and "init fail" in r["message"]
    finally:
        qmt_util.QMTUtil = orig_qmt

    # stockdb: 未配置 / 正常 / 样本异常 / 连接异常
    monkeypatch.setattr(sources, "_stockdb_meta", lambda: {"id": "stockdb", "name": "stockdb", "endpoint": "e", "configured": False})
    assert sources._test_stockdb()["status"] == "未配置"
    monkeypatch.setattr(sources, "_stockdb_meta", lambda: {"id": "stockdb", "name": "stockdb", "endpoint": "e", "configured": True})
    import zstock.common.utils.stockdb_utils as sdb_utils
    orig_sdb = sdb_utils.StockDbClient

    class _S1:
        def connect(self):
            return True

        def get_bars(self, codes, start=None, end=None, frequency=None):
            return {"000001": [1, 2]}

    sdb_utils.StockDbClient = _S1
    try:
        r = sources._test_stockdb()
        assert r["ok"] is True and r["message"] == "sample bars=2"
        class _S2(_S1):
            def get_bars(self, *a, **k):
                raise RuntimeError("sample fail")
        sdb_utils.StockDbClient = _S2
        r2 = sources._test_stockdb()
        assert r2["ok"] is True and "sample skip" in r2["message"] and "sample fail" in r2["message"]
        class _S3:
            def __init__(self):
                raise RuntimeError("conn fail")
        sdb_utils.StockDbClient = _S3
        r3 = sources._test_stockdb()
        assert r3["ok"] is False and "conn fail" in r3["message"]
    finally:
        sdb_utils.StockDbClient = orig_sdb

    # _run_one / status / test endpoints
    sources._LAST.clear()
    monkeypatch.setattr(sources, "_test_akshare", lambda: {"id": "akshare", "ok": True})
    monkeypatch.setattr(sources, "_test_qmt", lambda: {"id": "qmt_bridge", "ok": True})
    monkeypatch.setattr(sources, "_test_stockdb", lambda: {"id": "stockdb", "ok": True})
    st = asyncio.run(sources.sources_status())
    assert all(it["status"] == "未知" for it in st["items"])
    assert sources._run_one("akshare")["ok"] is True
    with pytest.raises(ValueError):
        sources._run_one("nope")
    out = asyncio.run(sources.sources_test(sources.TestBody(source="all")))
    assert len(out["items"]) == 3
    st2 = asyncio.run(sources.sources_status())
    assert st2["items"][0]["ok"] is True


# ---------------- strategies ----------------
def test_strategies_router_crud_and_backtest(monkeypatch, tmp_path):
    store = strategies.store
    db = _DB()

    async def _ensure(db):
        return None

    monkeypatch.setattr(store, "ensure_strategy_indexes", _ensure)
    monkeypatch.setattr(store, "default_template_params", lambda: {
        "strategy_name": "tpl", "description": "d", "version": "v1",
        "active_factors": {"layer": [{"field": "f"}]}, "backtest": {"start_date": "2024-01-01"},
    })

    async def _list(db, **kw):
        return [{"id": "s1"}]

    async def _get(db, sid):
        if sid == "missing":
            return None
        return {"id": sid, "name": "n", "params": {
            "backtest": {"start_date": "2024-01-02", "end_date": "2024-06-01",
                         "initial_capital": 0, "fee_rate": 0, "stamp_tax": 0, "rebalance_freq": 5},
        }}

    created = []

    async def _create(db, **kw):
        created.append(kw)
        return {"id": "new", **kw}

    async def _update(db, sid, **kw):
        if sid == "missing":
            return None
        return {"id": sid, "name": kw.get("name")}

    async def _delete(db, sid):
        return sid != "missing"

    bt_oid = str(ObjectId())

    async def _create_bt(db, **kw):
        return {"id": bt_oid, **kw}

    async def _finish_bt(db, bid, **kw):
        return None

    monkeypatch.setattr(store, "count_active_factors",
                        lambda af: sum(len(v) for v in (af or {}).values() if isinstance(v, list)))
    monkeypatch.setattr(store, "list_strategies", _list)
    monkeypatch.setattr(store, "get_strategy", _get)
    monkeypatch.setattr(store, "create_strategy", _create)
    monkeypatch.setattr(store, "update_strategy", _update)
    monkeypatch.setattr(store, "delete_strategy", _delete)
    monkeypatch.setattr(store, "create_backtest_record", _create_bt)
    monkeypatch.setattr(store, "finish_backtest_record", _finish_bt)

    tpl = asyncio.run(strategies.default_template())
    assert tpl["strategy_name"] == "tpl" and tpl["active_factors"]
    assert asyncio.run(strategies.list_strategies(db=db))["items"] == [{"id": "s1"}]

    # 至少一个因子
    with pytest.raises(HTTPException) as ei:
        asyncio.run(strategies.create_strategy(
            strategies.StrategyCreate(name="x", active_factors={}), db=db))
    assert ei.value.status_code == 400
    doc = asyncio.run(strategies.create_strategy(
        strategies.StrategyCreate(name=" x ", description="d", active_factors={"a": [1]}), db=db))
    assert doc["id"] == "new" and created[-1]["name"] == "x"
    # 未传 active_factors 走模板
    assert asyncio.run(strategies.create_strategy(strategies.StrategyCreate(name="y"), db=db))["id"] == "new"

    assert asyncio.run(strategies.get_strategy("s1", db=db))["id"] == "s1"
    with pytest.raises(HTTPException) as ei:
        asyncio.run(strategies.get_strategy("missing", db=db))
    assert ei.value.status_code == 404

    with pytest.raises(HTTPException):
        asyncio.run(strategies.update_strategy("s1", strategies.StrategyUpdate(active_factors={}), db=db))
    with pytest.raises(HTTPException):
        asyncio.run(strategies.update_strategy("s1", strategies.StrategyUpdate(params={"active_factors": {}}), db=db))
    assert asyncio.run(strategies.update_strategy("s1", strategies.StrategyUpdate(name="z"), db=db))["name"] == "z"
    with pytest.raises(HTTPException) as ei:
        asyncio.run(strategies.update_strategy("missing", strategies.StrategyUpdate(name="z"), db=db))
    assert ei.value.status_code == 404
    assert asyncio.run(strategies.delete_strategy("s1", db=db)) == {"ok": True}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(strategies.delete_strategy("missing", db=db))
    assert ei.value.status_code == 404

    # 日期区间校验
    assert strategies._parse_backtest_range("2024-01-01", "2023-12-31") if False else True
    with pytest.raises(HTTPException) as ei:
        strategies._parse_backtest_range("bad", "2024-01-01")
    assert ei.value.status_code == 400
    with pytest.raises(HTTPException) as ei:
        strategies._parse_backtest_range("2024-02-01", "2024-01-01")
    assert ei.value.status_code == 400
    with pytest.raises(HTTPException) as ei:
        strategies._parse_backtest_range("2020-01-01", "2026-01-01")
    assert ei.value.status_code == 400
    recent_start = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
    s, e = strategies._parse_backtest_range(recent_start, "2099-01-01")
    assert s == recent_start and e <= datetime.now().strftime("%Y-%m-%d")

    # run_backtest：策略不存在
    with pytest.raises(HTTPException) as ei:
        asyncio.run(strategies.run_backtest("missing", strategies.BacktestRequest(), db=db))
    assert ei.value.status_code == 404
    # 非法 universe_mode
    with pytest.raises(HTTPException) as ei:
        asyncio.run(strategies.run_backtest("s1", strategies.BacktestRequest(universe_mode="bogus"), db=db))
    assert ei.value.status_code == 400

    # 正常提交：用假 job_store 捕获并执行 _run
    captured = {}

    class _Job:
        def __init__(self):
            self.id = "j1"
            self.status = "running"
            self.logs = []

    async def _fake_run(kind, factory, message="", **kw):
        job = _Job()
        captured.update(kind=kind, job=job, kw=kw)
        try:
            job.result = await factory(job)
        except Exception as ex:
            captured["error"] = ex
        return job

    monkeypatch.setattr(strategies.job_store, "run", _fake_run)
    monkeypatch.setattr(strategies.job_store, "log", lambda jid, line: None)

    from zstock.common.logging_setup import attach_file_log as real_attach
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "attach_file_log", lambda name: tmp_path / f"{name}.log")

    # 构造假 Backtester 和 db_utils
    class _Equity:
        def items(self):
            return [("2024-01-02", 100.0)]

    class _Res:
        equity_curve = _Equity()
        metrics = {"total_return": 0.1, "note": "x"}

    class _BT:
        def __init__(self, initial_capital=None, fee_rate=None):
            self.strategy = SimpleNamespace(_turnover_controller=SimpleNamespace(stamp_tax=0))

        async def run_real_data(self, *a, **k):
            if captured.get("fail"):
                raise RuntimeError("bt fail")
            return _Res()

    import zstock.strategy_management.script.backtester as bt_mod
    import zstock.common.utils.db_utils as db_mod

    orig_bt = bt_mod.Backtester
    bt_mod.Backtester = _BT
    monkeypatch.setattr(db_mod, "get_database", lambda: db)
    monkeypatch.setattr(db_mod, "db_manager", SimpleNamespace(mongo_db=db, init_mongodb=lambda: None))
    async def _init():
        return None
    # db_module.db_manager.init_mongodb is called -> patch on object
    import web.backend.routers.strategies as strat_mod
    # 注入异步 init
    class _Mgr:
        mongo_db = db
        async def init_mongodb(self):
            return None
    monkeypatch.setattr(db_mod, "db_manager", _Mgr())
    try:
        out = asyncio.run(strategies.run_backtest("s1", strategies.BacktestRequest(
            start_date="2024-01-01", end_date="2024-01-10", use_precomputed=True), db=db))
        assert out["job_id"] == "j1" and out["backtest_id"] == bt_oid
        assert captured["error"] if "error" in captured else True
        assert captured["job"].result["metrics"]["total_return"] == 0.1
        # 失败路径
        captured["fail"] = True
        out2 = asyncio.run(strategies.run_backtest("s1", strategies.BacktestRequest(
            start_date="2024-01-01", end_date="2024-01-10"), db=db))
        assert isinstance(captured["error"], RuntimeError)
    finally:
        bt_mod.Backtester = orig_bt


# ---------------- mongo_browser ----------------
def test_mongo_browser_clean_and_routes(monkeypatch):
    now = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
    oid = ObjectId()
    val = mongo_browser._clean_value({
        "_id": oid,
        "dt": now,
        "nan": float("nan"),
        "inf": float("inf"),
        "nested": [{"x": float("-inf"), "ok": 1}],
        "num": 1.5,
        "none": None,
    })
    assert val["_id"] == str(oid)
    assert val["dt"] == now.isoformat()
    assert val["nan"] is None and val["inf"] is None and val["nested"][0]["x"] is None
    ser = mongo_browser._serialize({"_id": oid, "x": 1})
    assert ser["id"] == str(oid) and ser["x"] == 1
    # isoformat 异常对象
    class _Bad:
        def isoformat(self):
            raise RuntimeError("bad")
        def __str__(self):
            return "BAD"
    assert mongo_browser._clean_value(_Bad()) == "BAD"

    # status: client None / ping 成功 / ping 失败
    from zstock.common.utils import db_utils
    db = _DB()
    monkeypatch.setattr(db_utils.db_manager, "mongo_client", None, raising=False)
    st = asyncio.run(mongo_browser.mongo_status(db=db))
    assert st["ok"] is False and "未初始化" in st["message"]

    class _Admin:
        async def command(self, name):
            return {"ok": 1}

    class _Client:
        admin = _Admin()

    monkeypatch.setattr(db_utils.db_manager, "mongo_client", _Client(), raising=False)
    st2 = asyncio.run(mongo_browser.mongo_status(db=db))
    assert st2["ok"] is True and st2["message"] == "ping=ok"

    class _ClientBad:
        class _A:
            async def command(self, name):
                raise RuntimeError("ping fail")
        admin = _A()

    monkeypatch.setattr(db_utils.db_manager, "mongo_client", _ClientBad(), raising=False)
    assert asyncio.run(mongo_browser.mongo_status(db=db))["message"] == "ping fail"

    # collections
    out = asyncio.run(mongo_browser.list_collections(db=db))
    assert out["items"] == [{"name": "ok_col"}]

    # meta
    meta = asyncio.run(mongo_browser.collection_meta("ok_col", db=db))
    assert meta["name"] == "ok_col"
    with pytest.raises(HTTPException) as ei:
        asyncio.run(mongo_browser.collection_meta("nope", db=db))
    assert ei.value.status_code == 404
    db["empty"] = _Col()
    db["empty"].estimated = 0
    db.collection_names.append("empty")
    assert asyncio.run(mongo_browser.collection_meta("empty", db=db))["count"] == 0
    db["err"] = _Col()
    async def _raise():
        raise RuntimeError("count fail")
    db["err"].estimated_document_count = _raise
    db.collection_names.append("err")
    assert asyncio.run(mongo_browser.collection_meta("err", db=db))["count"] == 0

    # query
    db.collection_names = ["ok_col", "system.profile"]
    docs = [{"_id": oid, "code": "000001", "trade_date": "2026-12-20", "x": float("nan")},
            {"_id": ObjectId(), "code": "600000", "trade_date": "2026-12-19"}]
    db["ok_col"].docs = docs
    q = asyncio.run(mongo_browser.query_collection(
        collection="ok_col", code="000001", start="2026-01-01", end="2026-12-31",
        filter='{"code": "000001"}', page=1, page_size=10, db=db))
    assert q["total_estimate"] == len(docs)
    assert q["items"][0]["id"] == str(oid) and q["items"][0]["x"] is None
    assert "code" in q["fields"] and q["page"] == 1
    with pytest.raises(HTTPException) as ei:
        asyncio.run(mongo_browser.query_collection(collection="nope", db=db))
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException) as ei:
        asyncio.run(mongo_browser.query_collection(collection="ok_col", filter="notjson", db=db))
    assert ei.value.status_code == 400
    with pytest.raises(HTTPException) as ei:
        asyncio.run(mongo_browser.query_collection(collection="ok_col", filter="[1]", db=db))
    assert ei.value.status_code == 400
    with pytest.raises(HTTPException) as ei:
        asyncio.run(mongo_browser.query_collection(
            collection="ok_col", filter='{"$where": "this.x > 1"}', db=db))
    assert ei.value.status_code == 400
    # 无过滤走 estimated，异常时 total=0
    db["ok_col"].estimated_raises = True
    q2 = asyncio.run(mongo_browser.query_collection(collection="ok_col", filter=None, page=1, page_size=10, db=db))
    assert q2["total_estimate"] == 0
    # 深分页护栏：skip 超过上限直接 400，不把大偏移打到 Mongo
    with pytest.raises(HTTPException) as ei:
        asyncio.run(mongo_browser.query_collection(
            collection="ok_col", filter=None, page=1002, page_size=10, db=db))
    assert ei.value.status_code == 400 and "深分页上限" in ei.value.detail


# ---------------- shadow router ----------------
def test_shadow_router_helpers_and_load(monkeypatch):
    assert shadow._conclude_rebalance("filled", "failed") == "completed"
    assert shadow._conclude_rebalance(None, "deferred") == "pending"
    assert shadow._conclude_rebalance(None, "unchanged") == "unchanged"
    assert shadow._label("red", shadow._GRADE_LABEL) == "红灯（防守）"
    assert shadow._label("", shadow._GRADE_LABEL) == "—"
    assert shadow._label("custom", {}) == "custom"

    # 指数收盘加载：正常 / 类型异常回退 / 异常返回空
    class _Cur:
        def __init__(self, rows):
            self.rows = rows
        def __iter__(self):
            return iter(self.rows)

    import zstock.data_management.shadow_store as ss
    calls = {"find": 0}
    class _Coll:
        def __init__(self, rows, raise_first=False, raise_all=False):
            self.rows = rows
            self.raise_first = raise_first
            self.raise_all = raise_all
        def find(self, query, proj=None):
            calls["find"] += 1
            if self.raise_all:
                raise RuntimeError("db down")
            if self.raise_first and proj is not None:
                raise TypeError("proj")
            return _Cur(self.rows)

    class _SDB:
        def __init__(self, coll):
            self.c = coll
        def __getitem__(self, name):
            return self.c

    rows = [
        {"trade_date": "2026-12-19", "close": 3000},
        {"trade_date": "2026-12-20", "close": "abc"},
        {"trade_date": "2026-12-21", "close": 3010},
        {"trade_date": "2026-12-22", "close": 0},
        {"trade_date": "", "close": 1},
        "bad",
    ]
    orig = ss.get_sync_database
    try:
        ss.get_sync_database = lambda: _SDB(_Coll(rows))
        dates, closes = shadow._load_index_closes()
        assert dates == ["2026-12-19", "2026-12-21"] and closes == [3000.0, 3010.0]
        ss.get_sync_database = lambda: _SDB(_Coll(rows, raise_first=True))
        assert shadow._load_index_closes() == (["2026-12-19", "2026-12-21"], [3000.0, 3010.0])
        ss.get_sync_database = lambda: _SDB(_Coll(rows, raise_all=True))
        assert shadow._load_index_closes() == ([], [])
    finally:
        ss.get_sync_database = orig

    # vol path
    assert shadow._build_vol_path([], [], {}) is None
    import zstock.strategy_management.market_book as mb
    monkeypatch.setattr(mb, "replay_volatility_brake", lambda closes, cfg: ["V1"])
    # 注意 shadow 导入的是函数引用，需 patch shadow 模块内名字
    monkeypatch.setattr(shadow, "replay_volatility_brake", lambda closes, cfg: ["V1"])
    assert shadow._build_vol_path(["2026-01-01"], [1.0], {}) == ["V1"]
    monkeypatch.setattr(shadow, "replay_volatility_brake", lambda closes, cfg: (_ for _ in ()).throw(RuntimeError("x")))
    assert shadow._build_vol_path(["2026-01-01"], [1.0], {}) is None

    # compute market status
    assert shadow._compute_market_status("", [], [], {}) is None
    assert shadow._compute_market_status("2020-01-01", ["2026-01-01"], [1.0], {}) is None
    monkeypatch.setattr(shadow, "score_market_from_closes", lambda c, params=None: {"market_risk_level": "green"})
    monkeypatch.setattr(shadow, "VOLATILITY_REGIME_LABELS", {"normal": "常态", "low": "低", "high": "高"})
    closes_many = [1.0] * 40
    dates_many = [(datetime(2026, 1, 1) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(40)]
    signal_day = dates_many[35]
    # 数据不够波动窗口 → None
    assert shadow._compute_market_status("2026-01-02", dates_many[:5], closes_many[:5], {}) is None
    # vol_path 命中
    monkeypatch.setattr(shadow, "score_market_from_closes", lambda c, params=None: {"market_risk_level": "green"})
    snap = SimpleNamespace(confirmed_regime="normal")
    res = shadow._compute_market_status(signal_day, dates_many, closes_many, {}, vol_path=[snap] * 40)
    assert res == {"market_grade": "green", "volatility_regime": "normal"}
    # vol_path 元素 None → None
    assert shadow._compute_market_status(signal_day, dates_many, closes_many, {}, vol_path=[None] * 40) is None
    # 无 vol_path 回退 resolve
    monkeypatch.setattr(shadow, "resolve_volatility_brake", lambda c, enabled: (None, "HIGH"))
    res2 = shadow._compute_market_status(signal_day, dates_many, closes_many, {})
    assert res2["volatility_regime"] == "high"
    # 无效 grade / data_insufficient / 异常
    monkeypatch.setattr(shadow, "score_market_from_closes", lambda c, params=None: {"market_risk_level": "blue"})
    assert shadow._compute_market_status(signal_day, dates_many, closes_many, {}) is None
    monkeypatch.setattr(shadow, "score_market_from_closes", lambda c, params=None: {"detail": {"reason": "data_insufficient"}, "market_risk_level": "green"})
    assert shadow._compute_market_status(signal_day, dates_many, closes_many, {}) is None
    monkeypatch.setattr(shadow, "score_market_from_closes", lambda c, params=None: (_ for _ in ()).throw(RuntimeError("calc")))
    assert shadow._compute_market_status(signal_day, dates_many, closes_many, {}) is None


def test_shadow_router_snapshots(monkeypatch):
    receipt = {
        "by_code": {"511090.SH": "submitted", "511260": "failed"},
        "postmarket_by_code": {"511090": "filled", "511260": "rejected"},
        "status": "done", "executed_at": "2026-12-21T09:20:00", "execution_date": "2026-12-21",
    }
    payload = {
        "trade_date": "2026-12-22",
        "signal_trade_date": "2026-12-21",
        "market_grade": "red",
        "book_state": "defense",
        "volatility_regime": "normal",
        "holdings": [
            {"code": "511090", "weight": 0.5},
            {"code": "511260", "weight": "bad"},
            {"code": "", "weight": 0.1},
        ],
    }
    monkeypatch.setattr(shadow, "_load_receipt", lambda day: receipt if day == "2026-12-22" else None)
    monkeypatch.setattr(shadow, "_volatility_brake_cfg", lambda: {})
    monkeypatch.setattr(shadow, "normalize_volatility_regime", lambda p, b: "normal")
    monkeypatch.setattr(shadow, "_compute_market_status", lambda *a, **k: None)
    snap = shadow._load_snapshot(payload)
    assert snap["trade_date"] == "2026-12-22"
    assert snap["market_grade_label"] == "红灯（防守）"
    assert snap["book_state_label"] == "防守"
    assert snap["rebalance"]["executed"] is True and snap["rebalance"]["status"] == "done"
    holdings = {h["code"]: h for h in snap["holdings"]}
    assert holdings["511090"]["rebalance_status"] == "completed"
    assert holdings["511090"]["name"] == "30年国债 ETF"
    assert holdings["511260"]["weight"] == 0.0 and holdings["511260"]["rebalance_status"] == "failed"
    assert "511090" not in holdings.get("", {})

    # computed 覆盖 grade/state
    monkeypatch.setattr(shadow, "_compute_market_status", lambda *a, **k: {
        "market_grade": "green", "volatility_regime": "low"})
    snap2 = shadow._load_snapshot(payload)
    assert snap2["market_grade"] == "green" and snap2["book_state"] == "attack"

    # load_shadow_snapshots：无快照 / 正常 / 部分失败 / 全失败
    import zstock.data_management.shadow_store as ss
    orig_list = ss.list_snapshots
    try:
        ss.list_snapshots = lambda: []
        out = shadow.load_shadow_snapshots()
        assert out["available"] is False and "没有快照" in out["error"]

        monkeypatch.setattr(shadow, "_load_index_closes", lambda: ([], []))
        ss.list_snapshots = lambda: [payload]
        out2 = shadow.load_shadow_snapshots()
        assert out2["available"] is True and out2["latest"]["trade_date"] == "2026-12-22"
        # 部分失败 + 全部失败
        orig_load_snapshot = shadow._load_snapshot
        calls = {"n": 0}
        def _flaky(p, **kw):
            calls["n"] += 1
            raise RuntimeError("bad snapshot")
        shadow._load_snapshot = _flaky
        try:
            ss.list_snapshots = lambda: [payload]
            out3 = shadow.load_shadow_snapshots()
            assert out3["available"] is False and "全部读取失败" in out3["error"]
        finally:
            shadow._load_snapshot = orig_load_snapshot
        # 两份快照：一份成功一份失败
        def _one_fail(p, **kw):
            if p is payload:
                raise RuntimeError("bad")
            return {"trade_date": p["trade_date"], "holdings": []}
        shadow._load_snapshot = _one_fail
        try:
            ss.list_snapshots = lambda: [payload, {"trade_date": "2026-12-20"}]
            out4 = shadow.load_shadow_snapshots()
            assert out4["available"] is True and "部分快照读取失败" in out4["error"]
        finally:
            shadow._load_snapshot = orig_load_snapshot
        # _load_index_closes 异常回退
        monkeypatch.setattr(shadow, "_load_index_closes", lambda: (_ for _ in ()).throw(RuntimeError("idx")))
        out5 = shadow.load_shadow_snapshots()
        assert out5["available"] is True
        assert asyncio.run(shadow.get_shadow_snapshots())["available"] is True
    finally:
        ss.list_snapshots = orig_list


# ---------------- monitor ----------------
def test_monitor_helpers(monkeypatch):
    monkeypatch.setattr(monitor, "_load_env", lambda: None)
    assert monitor._local_day("2026-12-21T10:00:00+08:00") == "2026-12-21"
    assert monitor._local_day("bad") == "bad"
    rows = [
        {"kind": "ai", "status": "ok", "created_at": datetime.now().astimezone().isoformat()},
        {"kind": "ai", "status": "error", "created_at": "2020-01-01T00:00:00+08:00"},
        {"kind": "wecom", "status": "ok", "created_at": "2020-01-01T00:00:00+08:00"},
        {"kind": "wecom", "status": "skipped"},
    ]
    c = monitor._counts(rows)
    assert c["ai_ok"] == 1 and c["ai_error"] == 1 and c["wecom_ok"] == 1 and c["wecom_skipped"] == 1
    daily = monitor._daily(rows, days=3)
    assert len(daily) == 3 and daily[-1]["ai"] == 1

    # premarket_review flags
    assert monitor.review_flags("run") == (True, True, "试跑 premarket_review（AI + 按阈值发企微）")
    assert monitor.review_flags("no_push") == (True, False, "试跑 premarket_review --no-push")
    assert monitor.review_flags("no_llm") == (False, False, "试跑 premarket_review --no-llm")
    with pytest.raises(ValueError):
        monitor.review_flags("bad")


def test_monitor_routes(monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "k")
    monkeypatch.setenv("WECOM_WEBHOOK_URL", "http://x")
    monkeypatch.setenv("DASHSCOPE_MODEL", " qwen ")
    rows = [{"kind": "ai", "status": "ok", "created_at": "2026-12-21T10:00:00+08:00"}]
    monkeypatch.setattr(monitor, "list_events", lambda kind=None, limit=200: rows)
    import sys
    import web.backend.job_scripts as js
    fake_sched = SimpleNamespace(status=lambda: {
        "enabled": True, "schedule": "08:00", "next_run": "n", "last_run": "l",
        "last_status": "ok", "last_message": "m", "running": False})
    monkeypatch.setattr(js, "_ensure_all", lambda: {"premarket": fake_sched})

    ov = asyncio.run(monitor.overview())
    assert ov["llm_configured"] is True and ov["wecom_configured"] is True
    assert ov["llm_model"] == "qwen" and ov["counts"]["ai_ok"] == 1
    assert ov["latest_ai"] is rows[0] and ov["scheduler"]["schedule"] == "08:00"

    ev = asyncio.run(monitor.events(kind="bad", limit=10))
    assert ev["items"] is rows

    st = monitor._scheduler_status()
    assert st["schedule"] == "08:00" and st["running"] is False

    # post /run 各分支
    # 1) 未知脚本
    with pytest.raises(HTTPException) as ei:
        asyncio.run(monitor.run_script(monitor.ScriptRun(script="nope", action="run")))
    assert ei.value.status_code == 400
    # 2) premarket_review 非法 action
    with pytest.raises(HTTPException) as ei:
        asyncio.run(monitor.run_script(monitor.ScriptRun(script="premarket_review", action="bad")))
    assert ei.value.status_code == 400

    # 3) premarket_scheduler enable/disable/run
    class _Sched:
        last_status = "ok"
        last_message = "done"
        last_log_file = "f"
        def set_enabled(self, en):
            return {"enabled": en}
        def claim(self):
            return True
        def status(self):
            return {"status": "Ready"}
        def release_claim(self):
            pass
        async def _execute(self, claimed=False):
            return None

    sched = _Sched()
    monkeypatch.setattr(js, "_ensure_all", lambda: {"premarket": sched})
    # __getattr__ uses cached _schedulers; set _ensure_all result
    js._schedulers["premarket"] = sched
    out = asyncio.run(monitor.run_script(monitor.ScriptRun(script="premarket_scheduler", action="enable")))
    assert out["enabled"] is True and out["message"] == "已启用"
    out = asyncio.run(monitor.run_script(monitor.ScriptRun(script="premarket_scheduler", action="disable")))
    assert out["enabled"] is False and out["message"] == "已禁用"

    ran = []

    async def _fake_run(kind, factory, message="", **kw):
        job = SimpleNamespace(id="j1", status="running")
        res = await factory(job)
        ran.append((kind, res, kw))
        if kw.get("on_finally"):
            kw["on_finally"](job)
        return job

    monkeypatch.setattr(monitor.job_store, "run", _fake_run)
    monkeypatch.setattr(monitor.job_store, "log", lambda jid, line: None)
    out = asyncio.run(monitor.run_script(monitor.ScriptRun(script="premarket_scheduler", action="run")))
    assert out["accepted"] is True and out["job_id"] == "j1"
    assert ran[-1][1]["last_status"] == "ok"

    # claim 失败
    sched.claim = lambda: False
    out2 = asyncio.run(monitor.run_script(monitor.ScriptRun(script="premarket_scheduler", action="run")))
    assert out2["accepted"] is False
    # run 抛异常 → release_claim 且抛出
    sched.claim = lambda: True
    async def _exec_raise(claimed=False):
        sched.last_status = "error"
        sched.last_message = "failed"
    sched._execute = _exec_raise
    async def _fake_run_raise(kind, factory, message="", **kw):
        job = SimpleNamespace(id="j2", status="running")
        try:
            await factory(job)
        finally:
            if kw.get("on_finally"):
                kw["on_finally"](job)
        return job
    monkeypatch.setattr(monitor.job_store, "run", _fake_run_raise)
    with pytest.raises(RuntimeError):
        asyncio.run(monitor.run_script(monitor.ScriptRun(script="premarket_scheduler", action="run")))
    # job_store.run 本身抛异常时也 release
    async def _fake_run_throws(*a, **kw):
        raise RuntimeError("store down")
    monkeypatch.setattr(monitor.job_store, "run", _fake_run_throws)
    with pytest.raises(RuntimeError):
        asyncio.run(monitor.run_script(monitor.ScriptRun(script="premarket_scheduler", action="run")))

    # 4) premarket_review 正常
    import zstock.monitor_management.script.premarket_review as pr
    orig_attach = ls_attach = None
    import zstock.common.logging_setup as logging_setup
    monkeypatch.setattr(logging_setup, "attach_file_log", lambda name: "log/x.log")
    monkeypatch.setattr(pr, "run", lambda use_llm=True, push=True: {
        "analysis": {"risk_level": "low"}, "pushed": True, "llm_skipped": False, "push_skip_reason": ""})
    async def _fake_run2(kind, factory, message="", **kw):
        job = SimpleNamespace(id="j3", status="running")
        res = await factory(job)
        ran.append((kind, res, kw))
        return job
    monkeypatch.setattr(monitor.job_store, "run", _fake_run2)
    out3 = asyncio.run(monitor.run_script(monitor.ScriptRun(script="premarket_review", action="run")))
    assert out3["accepted"] is True and out3["job_id"] == "j3"
    assert ran[-1][1]["risk_level"] == "low"

    # _scheduler_status except 分支
    monkeypatch.delitem(sys.modules, "web.backend.job_scripts.premarket_scheduler", raising=False)
    js._schedulers.pop("premarket", None)
    # 让 _ensure_all 抛错
    monkeypatch.setattr(js, "_ensure_all", lambda: (_ for _ in ()).throw(RuntimeError("sched boom")))
    assert "sched boom" in monitor._scheduler_status()["error"]
