"""订单页聚合视图：6 个新增列字段 + 影子账 1:1 关联 + 委托/成交 1:N 明细。

2026-12-18 起订单时间统一上海时间、委托台账内嵌 commissions[]。
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from web.backend.routers import orders as order_router


@pytest.fixture(autouse=True)
def _shadow_db(monkeypatch):
    """2026-12-19 迁库：影子账权重从 MongoDB 读，注入内存 FakeDB。

    提供 2026-12-18 快照（511090 / 511260 各 0.5），供 _shadow_ref 关联测试用。
    """
    from test.shadow_store_fake import FakeShadowDB
    from zstock.data_management import shadow_store

    db = FakeShadowDB()
    monkeypatch.setattr(shadow_store, "_db_override", db)
    shadow_store.save_snapshot(
        {"trade_date": "2026-12-18",
         "holdings": [{"code": "511090", "weight": 0.5}, {"code": "511260", "weight": 0.5}]},
        db=db,
    )
    return db


def _fill(trade_id, price, volume, trade_time, commission_id="20261218-511090-B#01"):
    return {
        "broker_trade_id": trade_id,
        "filled_price": price,
        "filled_volume": volume,
        "filled_amount": price * volume,
        "trade_time": trade_time,
        "commission_id": commission_id,
        "xt_order_id": 10001,
    }


def _base_doc(**overrides):
    doc = {
        "order_id": "20261218-511090-B",
        "stock_code": "511090",
        "direction": "buy",
        "volume": 1000,
        "price": 100.0,
        "status": "partial_filled",
        "filled_volume": 300,
        "created_at": "2026-12-18T09:15:00+08:00",
        "submitted_at": "2026-12-18T09:16:00+08:00",
        "commissions": [
            {"commission_id": "20261218-511090-B#01", "xt_order_id": 10001,
             "submitted_at": "2026-12-18T09:16:00+08:00", "price": 100.0,
             "volume": 600, "status": "filled", "batch": "9:15 集合竞价", "fills": []},
            {"commission_id": "20261218-511090-B#02", "xt_order_id": 10002,
             "submitted_at": "2026-12-18T09:31:00+08:00", "price": 100.5,
             "volume": 400, "status": "pending", "batch": "9:30 批次续补", "fills": []},
        ],
        "fills": [],
    }
    doc.update(overrides)
    return doc


def test_aggregate_six_new_columns_and_weighted_average():
    doc = _base_doc(fills=[
        _fill("T1", 100.0, 200, "2026-12-18T09:25:01+08:00"),
        _fill("T2", 101.0, 100, "2026-12-18T09:31:02+08:00",
              commission_id="20261218-511090-B#02"),
    ])
    out = order_router.aggregate_order(doc)

    assert out["created_at"].endswith("+08:00")
    # 委托提交时间取最近一笔委托，配 commission_count 角标
    assert out["submitted_at"] == "2026-12-18T09:31:00+08:00"
    assert out["commission_count"] == 2
    assert out["fill_count"] == 2
    # 成交数量取顶层与逐笔汇总的较大值；均价是加权均价而非最后一笔价
    assert out["filled_volume"] == 300
    assert out["avg_fill_price"] == pytest.approx(30100.0 / 300)
    assert out["filled_amount"] == pytest.approx(30100.0)
    assert out["first_fill_at"] == "2026-12-18T09:25:01+08:00"
    assert out["last_fill_at"] == "2026-12-18T09:31:02+08:00"
    # 原文档字段完整保留，聚合只是叠加视图
    assert out["order_id"] == "20261218-511090-B"
    assert out["status"] == "partial_filled"
    assert len(out["commissions"]) == 2
    assert len(out["fills"]) == 2


def test_aggregate_no_fills_returns_empty_metrics():
    out = order_router.aggregate_order(_base_doc(fills=[], filled_volume=0))
    assert out["avg_fill_price"] is None
    assert out["filled_amount"] == 0
    assert out["first_fill_at"] is None
    assert out["last_fill_at"] is None
    assert out["filled_volume"] == 0
    assert out["fill_count"] == 0


def test_aggregate_legacy_utc_time_converted_to_shanghai():
    out = order_router.aggregate_order(_base_doc(
        created_at="2026-12-18T01:15:00+00:00",
        submitted_at="2026-12-18T01:16:00+00:00",
        commissions=[],
    ))
    assert out["created_at"].startswith("2026-12-18T09:15:00+08:00")
    assert out["submitted_at"].startswith("2026-12-18T09:16:00+08:00")


def test_fill_details_merges_commission_only_fills():
    doc = _base_doc(fills=[])
    doc["commissions"] = [
        {"commission_id": "C1", "fills": [_fill("A", 10.0, 100, "2026-12-18T09:25:00+08:00", "C1")]},
        {"commission_id": "C2", "fills": [_fill("B", 11.0, 200, "2026-12-18T09:31:00+08:00", "C2")]},
    ]
    fills = order_router._fill_details(doc)
    assert [f["broker_trade_id"] for f in fills] == ["A", "B"]
    assert fills[0]["commission_id"] == "C1"
    out = order_router.aggregate_order(doc)
    assert out["fill_count"] == 2
    assert out["filled_amount"] == pytest.approx(10.0 * 100 + 11.0 * 200)


def test_shadow_ref_matched_absent_none():
    # 真实影子账 2026-12-18.json：511090 / 511260 各 0.5
    matched = order_router._shadow_ref(_base_doc())
    assert matched["match"] == "matched"
    assert matched["weight"] == 0.5
    assert matched["trade_date"] == "2026-12-18"
    assert matched["snapshot_file"] == "zstock_shadow_snapshots/2026-12-18"

    # 卖出清仓单：影子账当天没有该 code，也是一条 1:1 关系
    absent = order_router._shadow_ref(_base_doc(
        order_id="20261218-600000-S", stock_code="600000", direction="sell",
    ))
    assert absent["match"] == "absent"
    assert absent["weight"] is None

    # 日内任务单：非影子账驱动
    none = order_router._shadow_ref(_base_doc(
        order_id="NOON-2026-12-18-0001-600000", stock_code="600000",
    ))
    assert none["match"] == "none"

    # TWAP 子单：给出父订单号
    twap = order_router._shadow_ref(_base_doc(
        order_id="20261218-511090-B_B0", stock_code="511090",
    ))
    assert twap["origin_order_id"] == "20261218-511090-B"


def test_shadow_ref_missing_snapshot_file_is_none():
    ref = order_router._shadow_ref(_base_doc(order_id="20260101-511090-B"))
    assert ref["match"] == "none"
    assert ref["trade_date"] == "2026-01-01"


def test_shadow_weights_reflects_db_upsert_immediately(_shadow_db):
    """2026-12-19 迁库：同日快照被夜跑覆盖后，订单对照的权重即时更新（无文件 mtime 缓存）。"""
    from zstock.data_management import shadow_store

    assert order_router._shadow_weights("2026-12-18") == {"511090": 0.5, "511260": 0.5}
    # 覆盖同日快照（upsert），下次读取必须拿到新权重
    shadow_store.save_snapshot(
        {"trade_date": "2026-12-18", "holdings": [{"code": "511090", "weight": 0.9}]},
        db=_shadow_db,
    )
    assert order_router._shadow_weights("2026-12-18") == {"511090": 0.9}


def test_aggregate_order_returns_shadow_ref_and_origin():
    out = order_router.aggregate_order(_base_doc(order_id="20261218-511090-B_B0"))
    assert out["shadow_ref"]["match"] == "none"
    assert out["origin_order_id"] == "20261218-511090-B"


# ---- 订单 1:N：同一条影子账记录当天派生多个订单，按 order_group_key 归并 ----
def test_order_group_key_is_shadow_row_date_plus_code():
    out = order_router.aggregate_order(_base_doc())
    assert out["order_group_key"] == "2026-12-18|511090"
    # TWAP 子单与父单同属一条影子账行
    child = order_router.aggregate_order(_base_doc(order_id="20261218-511090-B_B0"))
    assert child["order_group_key"] == out["order_group_key"]


def test_order_group_key_merges_intraday_task_orders_by_shanghai_created_at():
    """NOON/INTRADAY/TAIL 任务单没有 YYYYMMDD 前缀，用 created_at 的上海自然日补日期。"""
    out = order_router.aggregate_order(_base_doc(
        order_id="NOON-2026-12-18-0001-511090",
        created_at="2026-12-18T14:00:00+08:00",
    ))
    assert out["shadow_ref"]["match"] == "none"
    assert out["order_group_key"] == "2026-12-18|511090"


def test_order_group_key_separates_day_and_code():
    other_day = order_router.aggregate_order(_base_doc(order_id="20261219-511090-B"))
    other_code = order_router.aggregate_order(_base_doc(order_id="20261218-511260-B", stock_code="511260"))
    assert other_day["order_group_key"] == "2026-12-19|511090"
    assert other_code["order_group_key"] == "2026-12-18|511260"
    assert len({other_day["order_group_key"], other_code["order_group_key"], "2026-12-18|511090"}) == 3


def test_order_group_key_falls_back_to_origin_then_order_id():
    # 无代码、无日期时退化为父单链，再退化为自身 order_id，保证每行都有组
    doc = {"order_id": "MISC-1", "created_at": None}
    assert order_router.order_group_key(doc) == "order|MISC-1"
    orphan = _base_doc(order_id="20261218-511090-B_B1", stock_code="")
    assert order_router.order_group_key(orphan) == "origin|20261218-511090-B"


def test_aggregate_synthesizes_commission_when_qmt_minus_one_has_no_ledger():
    """2026-12-21：QMT 返回 -1 的已提交委托曾出现 commissions 为空（只写了顶层
    xt_order_id），订单页委托台账显示 0 笔。现在应只读补齐一条委托记录展示。"""
    doc = {
        "order_id": "20261221-511090-S",
        "stock_code": "511090",
        "direction": "sell",
        "volume": 2900,
        "price": 123.96,
        "price_type": "limit",
        "status": "rejected",
        "xt_order_id": -1,
        "commissions": [],
        "fills": [],
        "filled_volume": 0,
        "rejection_reason": "桥队列序号 -1 超过 60 秒未出现在券商委托列表（柜台未受理/废单，模拟盘不接单也会触发）",
        "created_at": "2026-12-21T09:15:03.137626+08:00",
        "updated_at": "2026-12-21T13:00:01.364763+08:00",
    }
    out = order_router.aggregate_order(doc)
    assert out["commission_count"] == 1
    comm = out["commissions"][0]
    assert comm["commission_id"] == "20261221-511090-S#01"
    assert comm["xt_order_id"] == -1
    assert comm["status"] == "rejected"
    assert comm["synthesized"] is True
    assert comm["volume"] == 2900 and comm["price"] == 123.96
    assert comm["rejection_reason"]
    assert out["submitted_at"]


def test_aggregate_keeps_zero_commissions_for_unsubmitted_created_order():
    """从未报出的 created 单（无 xt_order_id / submitted_at）不应凭空补委托。"""
    doc = {
        "order_id": "20261221-511260-B",
        "stock_code": "511260",
        "direction": "buy",
        "volume": 100,
        "price": 100.0,
        "status": "created",
        "commissions": [],
        "fills": [],
        "created_at": "2026-12-21T09:15:03+08:00",
    }
    out = order_router.aggregate_order(doc)
    assert out["commission_count"] == 0
    assert out["commissions"] == []


def test_order_stock_code_and_shadow_weights_edges(monkeypatch):
    assert order_router._order_stock_code({"code": "600000.SH"}) == "600000"
    assert order_router._order_stock_code({"code": "CUSTOM-ID"}) == "CUSTOM-ID"
    assert order_router._order_stock_code({"broker_code": "000001.SZ"}) == "000001"
    assert order_router._shadow_weights("  ") == {}

    from zstock.data_management import shadow_store

    monkeypatch.setattr(
        shadow_store, "load_snapshot",
        lambda day: {"holdings": [{"code": "511090", "weight": "bad"}]},
    )
    assert order_router._shadow_weights("2026-12-18") == {}


def test_fill_details_dedup_and_aggregate_bad_numbers(monkeypatch):
    doc = {
        "order_id": "20261218-511090-B",
        "stock_code": "511090",
        "filled_volume": "bad",
        "commissions": [
            {"commission_id": "C1", "fills": [
                {"broker_trade_id": "T1", "filled_volume": 100, "filled_price": 10.0, "filled_amount": "bad"},
                {"broker_trade_id": "T1", "filled_volume": 999, "filled_price": 10.0},
                {"broker_trade_id": "T2", "filled_volume": "bad", "filled_price": 10.0},
                {"broker_trade_id": "T3", "filled_volume": 0, "filled_price": 10.0},
            ]},
        ],
    }
    fills = order_router._fill_details(doc)
    assert len(fills) == 3
    assert fills[0]["commission_id"] == "C1"

    def boom_infer(*a, **kw):
        raise RuntimeError("no infer")

    monkeypatch.setattr("zstock.order_management.broker.infer_batch", boom_infer)
    out = order_router.aggregate_order(doc)
    assert out["filled_volume"] == 100
    assert out["avg_fill_price"] == pytest.approx(10.0)
    assert out["commission_count"] == 1
    rebuilt = order_router._synthesize_commission(doc, fills, "2026-12-18T09:15:00+08:00")
    assert rebuilt["batch"] == "" and rebuilt["synthesized"] is True


def test_order_date_clause_bad_date_and_zoneinfo_fallback(monkeypatch):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        order_router.order_date_clause("not-a-date")
    assert ei.value.status_code == 400

    import zoneinfo

    def broken_zoneinfo(name):
        raise RuntimeError("no tzdata")

    monkeypatch.setattr(zoneinfo, "ZoneInfo", broken_zoneinfo)
    clause = order_router.order_date_clause("2026-12-18")
    assert clause["$or"][3]["created_at"]["$lt"].startswith("2026-12-18T16:00:00")


def test_and_query_branches():
    clause = {"trade_date": "2026-12-18"}
    assert order_router._and_query({}, clause) == clause
    assert order_router._and_query({"status": "filled"}, clause) == {
        "$and": [{"status": "filled"}, clause]
    }


class _FakeCursor:
    def __init__(self, docs):
        self._docs = docs

    def sort(self, *a, **kw):
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    def __aiter__(self):
        docs = self._docs

        async def gen():
            for d in docs:
                yield dict(d)

        return gen()


class _FakeOrdersDB:
    def __init__(self, docs):
        self._docs = docs
        self.queries = []

    def __getitem__(self, name):
        return self

    def find(self, query):
        self.queries.append(query)
        return _FakeCursor(self._docs)

    async def find_one(self, query):
        for d in self._docs:
            if d.get("order_id") == query.get("order_id"):
                return dict(d)
        return None


@pytest.mark.asyncio
async def test_list_orders_filters_and_raw_view(monkeypatch):
    db = _FakeOrdersDB([
        {"_id": 1, "order_id": "20261218-511090-B", "stock_code": "511090",
         "status": "filled", "env": "sim", "trade_date": "2026-12-18"},
        {"_id": 2, "order_id": "20261218-600000-S", "stock_code": "600000",
         "status": "filled", "env": "real", "trade_date": "2026-12-18"},
    ])
    monkeypatch.setattr(order_router, "resolve_stock_names", lambda d, codes: _async_return({}))

    async def _async_return(v):
        return v

    out = await order_router.list_orders(
        code="511090", status="filled", env="sim", trade_date="2026-12-18",
        view="raw", limit=10, db=db,
    )
    assert out["count"] == 2
    assert out["items"][0]["id"] == "1"
    assert out["items"][0]["stock_name"] == "511090"
    assert "$and" in db.queries[0]


@pytest.mark.asyncio
async def test_order_detail_found_and_missing(monkeypatch):
    monkeypatch.setattr(order_router, "_shadow_weights", lambda day: {"511090": 0.5})
    db = _FakeOrdersDB([{"_id": 1, "order_id": "20261218-511090-B", "stock_code": "511090"}])
    out = await order_router.order_detail("20261218-511090-B", db=db)
    assert out["id"] == "1" and out["order_group_key"] == "2026-12-18|511090"
    with pytest.raises(HTTPException) as ei:
        await order_router.order_detail("missing", db=db)
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_execute_orders_success_and_business_failure(monkeypatch):
    from web.backend.job_store import Job

    jobs = []

    async def fake_run(kind, coro, message, isolated, **kwargs):
        job = Job(id="j_test", kind=kind, message=message)
        jobs.append((job, coro))
        return job

    monkeypatch.setattr(order_router.job_store, "run", fake_run)
    monkeypatch.setattr(order_router.job_store, "log", lambda jid, msg: None)

    class FakeSvc:
        def __init__(self, payload):
            self.payload = payload

        @classmethod
        def instance(cls):
            return cls(cls._next)

        async def execute_orders(self, trade_date, prefer_precomputed=True):
            return self.payload

    # 成功分支
    FakeSvc._next = {"execution": {"status": "success"}}
    monkeypatch.setattr("web.backend.signal_service.StrategySignalService", FakeSvc)
    out = await order_router.execute_orders(order_router.ExecuteOrdersRequest(trade_date="2026-12-18"))
    assert out["trade_date"] == "2026-12-18" and "job_id" in out
    job, coro = jobs[-1]
    assert await coro(job) == {"execution": {"status": "success"}}

    # 业务失败分支：不抛异常也要让任务收口为 error
    FakeSvc._next = {"execution": {"status": "failed", "error": "桥不可用"}}
    job, coro = jobs[-1]
    with pytest.raises(RuntimeError, match="桥不可用"):
        await coro(job)

    # 默认日期 + 未知状态
    FakeSvc._next = {"execution": {"status": "weird"}}
    out = await order_router.execute_orders(order_router.ExecuteOrdersRequest())
    assert out["trade_date"]
    job, coro = jobs[-1]
    with pytest.raises(RuntimeError, match="下单执行失败"):
        await coro(job)
