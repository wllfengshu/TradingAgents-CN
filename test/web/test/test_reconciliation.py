"""18:00 盘后对账落库：订单级回写 + 组合级一天一条 + 查询 API。

方案 3 的 UT：拦截留痕带 order_id、reconcile_status 分类与回写、
daily_reconciliation upsert / 历史查询、/api/reconciliation 路由。
Mongo 全部用内存 FakeDB 顶掉，不碰真实库、不碰策略逻辑。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from web.backend import daily_reconciliation as daily
from web.backend import limit_order_audit as audit
from web.backend import order_reconciliation as recon
from web.backend.routers import reconciliation as router


class _Cursor:
    def __init__(self, docs):
        self.docs = [dict(d) for d in docs]

    def sort(self, *args, **kwargs):
        if args and isinstance(args[0], str):
            reverse = len(args) > 1 and args[1] == -1
            self.docs.sort(key=lambda d: str(d.get(args[0]) or ""), reverse=reverse)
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
        self.updates = []

    def find(self, query=None):
        return _Cursor(self.docs)

    async def find_one(self, query):
        for d in self.docs:
            if all(d.get(k) == v for k, v in (query or {}).items()):
                return dict(d)
        return None

    async def update_one(self, key, payload, upsert=False):
        self.updates.append((key, payload, upsert))
        for d in self.docs:
            if all(d.get(k) == v for k, v in key.items()):
                d.update(payload.get("$set", {}))
                return
        if upsert:
            new = dict(key)
            new.update(payload.get("$set", {}))
            new["_id"] = "generated"
            self.docs.append(new)


class _DB:
    def __init__(self, **collections):
        self.cols = {name: _Collection(docs) for name, docs in collections.items()}

    def __getitem__(self, name):
        return self.cols.setdefault(name, _Collection())


@pytest.fixture
def isolated_db(monkeypatch):
    """把 run_async_with_isolated_db 里的 get_database 换成内存库。"""
    holder = {}

    def bind(db):
        holder["db"] = db
        monkeypatch.setattr("zstock.common.utils.db_utils.get_database", lambda: db)
        monkeypatch.setattr(recon, "run_async_with_isolated_db", lambda fn: asyncio.run(fn()))
        monkeypatch.setattr(daily, "run_async_with_isolated_db", lambda fn: asyncio.run(fn()))
        return db

    return bind, holder


# ---- 拦截留痕：order_id 写到顶层，供盘后精确回写 -----------------------------
def test_record_limit_block_puts_order_id_at_top_level(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "_LIMIT_LOG_DIR", tmp_path)
    audit.record_limit_block(
        code="511090", side="buy", reason="涨停不买", trade_date="2026-12-18",
        order_id="20261218-511090-B",
    )
    # 兼容老调用方把 order_id 塞在 extra 里（broker.py 三处）
    audit.record_limit_block(
        code="511260", side="sell", reason="跌停不卖", trade_date="2026-12-18",
        extra={"order_id": "20261218-511260-S", "price": 1.0},
    )
    rows = audit.load_limit_blocks("2026-12-18")
    assert len(rows) == 2
    assert rows[0]["order_id"] == "20261218-511090-B"
    assert rows[1]["order_id"] == "20261218-511260-S"
    assert rows[1]["extra"]["price"] == 1.0


def test_load_limit_blocks_tolerates_bad_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "_LIMIT_LOG_DIR", tmp_path)
    (tmp_path / "2026-12-18.jsonl").write_text(
        '{"at": "x", "reason": "涨停不买"}\nnot-json\n\n', encoding="utf-8"
    )
    rows = audit.load_limit_blocks("2026-12-18")
    assert len(rows) == 1 and rows[0]["reason"] == "涨停不买"
    assert audit.load_limit_blocks("2026-12-17") == []


def test_block_reason_maps_prefers_order_id_then_code_side():
    rows = [
        {"order_id": "A", "code": "511090", "side": "buy", "reason": "涨停不买"},
        {"code": "511260", "side": "SELL", "reason": "跌停不卖",
         "extra": {"order_id": "B"}},
        {"order_id": "A", "code": "511090", "side": "buy", "reason": "涨停不买(最新)"},
        {"code": "600000", "side": "buy", "reason": ""},
    ]
    by_order, by_code_side = recon.block_reason_maps(rows)
    assert by_order == {"A": "涨停不买(最新)", "B": "跌停不卖"}
    assert by_code_side == {("511090", "buy"): "涨停不买(最新)", ("511260", "sell"): "跌停不卖"}
    assert recon.block_reason_maps([]) == ({}, {})


# ---- 订单级终态分类 ----------------------------------------------------------
@pytest.mark.parametrize("doc,expected", [
    ({"status": "filled", "volume": 100, "filled_volume": 100}, "filled"),
    ({"status": "partial_filled", "volume": 100, "filled_volume": 40}, "partial"),
    ({"status": "pending", "volume": 100, "filled_volume": 0}, "unfilled"),
    ({"status": "rejected", "reject_reason": "资金不足"}, "rejected"),
    ({"status": "cancelled", "volume": 100}, "cancelled"),
    ({"status": "cancel_failed", "volume": 100}, "cancel_failed"),
    ({"status": "weird"}, "unknown"),
])
def test_classify_order(doc, expected):
    assert recon.classify_order(doc) == expected


def test_classify_order_block_reason_wins_and_equal_volume_is_filled():
    assert recon.classify_order({"status": "filled"}, "涨停不买") == "limit_blocked"
    # 状态没写 filled，但成交量已达目标量，也按已成交收口
    assert recon.classify_order({"status": "submitted", "volume": 100, "filled_volume": 120}) == "filled"


# ---- 订单级批量回写 ----------------------------------------------------------
def test_reconcile_today_orders_writes_payload_and_stats(isolated_db, monkeypatch):
    bind, _ = isolated_db
    db = bind(_DB(zstock_orders=[
        {"_id": "1", "order_id": "A", "stock_code": "511090", "direction": "buy",
         "status": "filled", "volume": 100, "filled_volume": 100},
        {"_id": "2", "order_id": "B", "code": "511260", "side": "sell",
         "status": "pending", "volume": 50, "filled_volume": 0},
        {"_id": "3", "status": "partial_filled", "volume": 10, "filled_volume": 4},
    ]))
    blocks = [
        {"order_id": "A", "code": "511090", "side": "buy", "reason": "涨停不买"},
        {"code": "511260", "side": "sell", "reason": "跌停不卖"},
    ]
    result = recon.reconcile_today_orders("2026-12-18", blocks=blocks)

    assert result["available"] is True
    assert result["total"] == 3
    assert result["by_status"] == {"limit_blocked": 2, "partial": 1}
    assert result["blocks_matched"] == 2
    assert result["blocks_exact_by_order_id"] == 1  # 只有 A 有 order_id
    col = db[recon.COL_ORDERS]
    assert len(col.updates) == 3
    assert col.updates[0][0] == {"order_id": "A"}
    assert col.updates[0][1]["$set"]["reconcile_status"] == "limit_blocked"
    assert col.updates[0][1]["$set"]["limit_block_reason"] == "涨停不买"
    assert col.updates[1][1]["$set"]["limit_block_reason"] == "跌停不卖"
    # 没有 order_id 的历史文档用 _id 兜底，不写空的 order_id 把库搞脏
    assert col.updates[2][0] == {"_id": "3"}
    for _, payload, _ in col.updates:
        assert payload["$set"]["reconcile_trade_date"] == "2026-12-18"
        assert payload["$set"]["reconciled_at"].endswith("+08:00")


def test_reconcile_today_orders_failure_is_contained(isolated_db):
    def boom(fn):
        raise RuntimeError("mongo down")

    bind, _ = isolated_db
    bind(_DB(zstock_orders=[]))
    import web.backend.order_reconciliation as mod
    from unittest.mock import patch
    with patch.object(mod, "run_async_with_isolated_db", boom):
        result = mod.reconcile_today_orders("2026-12-18", blocks=[])
    assert result["available"] is False
    assert "mongo down" in result["error"]


# ---- 组合级文档构造 ----------------------------------------------------------
def test_build_reconciliation_doc_merges_sources_without_bulk_items():
    summary = {
        "trade_date": "2026-12-18",
        "tasks": {"18:00盘后复盘": {"ran_today": True}},
        "orders": {"total": 3, "by_status": {"filled": 3}},
        "shadow": {"holding_count": 2},
        "shadow_tracking": {"l1_tracking_error": 0.718077, "rows": [{"code": "511090"}]},
        "limit_blocks": {"count": 2, "by_reason": {"涨停不买": 1, "跌停不卖": 1},
                         "items": [{"reason": "涨停不买"}]},
        "orders_unfilled_or_failed": [{"order_id": "A"}],
        "intraday_profit_note": "见 trading_intraday 日志",
    }
    analysis = {"risk_level": "medium", "summary": "有偏离", "issues": ["夜跑未运行"],
                "recommendation": "补跑"}
    result = {"status": "ok", "message": "已推送", "pushed": True,
              "daily_summary_path": "logs/daily_summary/2026-12-18.json",
              "prompt": "极长 prompt 不应进库"}
    order_recon = {"total": 3, "by_status": {"filled": 3}}

    doc = daily.build_reconciliation_doc(
        "2026-12-18", summary=summary, analysis=analysis,
        result=result, order_reconciliation=order_recon,
    )
    assert doc["trade_date"] == "2026-12-18"
    assert doc["analysis"]["risk_level"] == "medium"
    assert doc["analysis"]["issues"] == ["夜跑未运行"]
    assert doc["shadow_tracking"]["l1_tracking_error"] == 0.718077
    assert doc["limit_blocks"] == {"count": 1, "by_reason": {"涨停不买": 1, "跌停不卖": 1}}
    assert "items" not in doc["limit_blocks"]
    assert doc["order_reconciliation"]["total"] == 3
    assert doc["pushed"] is True and doc["daily_summary_path"].endswith(".json")
    # 完整 prompt / 逐笔拦截明细不进一天一条的文档
    body = json.dumps(doc, ensure_ascii=False)
    assert "极长 prompt" not in body


def test_build_reconciliation_doc_drops_order_items_keeps_summary():
    """逐笔委托明细不进对账文档（订单表是权威源），但 orders 汇总要保留。"""
    items = [
        {"order_id": "20261217-511090-S", "stock_code": "511090", "direction": "sell",
         "volume": 2900, "price": None, "status": "created"},
        {"order_id": "20261217-511260-B", "stock_code": "511260", "direction": "buy",
         "volume": 2600, "price": None, "status": "created"},
    ]
    summary = {"orders": {"total": 2, "by_status": {"created": 2},
                          "by_direction": {"sell": 1, "buy": 1}, "items": items},
               "shadow_tracking": {"rows": []}}
    doc = daily.build_reconciliation_doc("2026-12-17", summary=summary)
    assert "items" not in doc["orders"], "逐笔明细不应再写入日结文档"
    assert doc["orders"]["total"] == 2
    assert doc["orders"]["by_status"] == {"created": 2}
    assert doc["orders"]["by_direction"] == {"sell": 1, "buy": 1}


def test_build_reconciliation_doc_handles_empty_inputs():
    doc = daily.build_reconciliation_doc("2026-12-18")
    assert doc["trade_date"] == "2026-12-18"
    assert doc["analysis"]["issues"] == []
    assert doc["limit_blocks"] == {"count": 0, "by_reason": {}}
    assert doc["order_reconciliation"] == {}


def test_save_daily_reconciliation_upserts_by_trade_date(isolated_db):
    bind, _ = isolated_db
    db = bind(_DB())
    result = daily.save_daily_reconciliation({"trade_date": "2026-12-18", "pushed": True})
    assert result == {"available": True, "trade_date": "2026-12-18"}
    col = db[daily.DAILY_RECON_COLLECTION]
    assert len(col.updates) == 1
    key, payload, upsert = col.updates[0]
    assert key == {"trade_date": "2026-12-18"} and upsert is True
    assert payload["$set"]["pushed"] is True


def test_save_daily_reconciliation_skips_error_status(isolated_db):
    """失败运行的复盘不能污染 daily_reconciliation（影子账缺失时 L1 是伪值）。"""
    bind, _ = isolated_db
    db = bind(_DB())
    result = daily.save_daily_reconciliation({
        "trade_date": "2026-12-19", "status": "error",
        "message": "影子账缺失，报告已生成",
        "shadow_tracking": {"l1_tracking_error": 0.99, "total_value": 1002972.22},
    })
    assert result["available"] is False and "复盘状态=error" in result["skipped"]
    # 一次 update_one 都不能发
    assert db[daily.DAILY_RECON_COLLECTION].updates == []
    # 大小写/空值容错，且正常状态仍可写
    assert daily.save_daily_reconciliation({"trade_date": "2026-12-19", "status": "ERROR"})["available"] is False
    assert daily.save_daily_reconciliation({"trade_date": "2026-12-18", "status": "ok"})["available"] is True
    assert len(db[daily.DAILY_RECON_COLLECTION].updates) == 1


def test_save_daily_reconciliation_failure_is_contained(isolated_db):
    bind, _ = isolated_db
    bind(_DB())
    from unittest.mock import patch

    def boom(fn):
        raise RuntimeError("mongo down")

    with patch.object(daily, "run_async_with_isolated_db", boom):
        result = daily.save_daily_reconciliation({"trade_date": "2026-12-18"})
    assert result["available"] is False and "mongo down" in result["error"]


def test_save_daily_reconciliation_rejects_unavailable_actual(isolated_db):
    """QMT 实盘取数失败时 total_value=0/L1=1 都是伪值，不允许写入权威源。"""
    bind, _ = isolated_db
    db = bind(_DB())
    r1 = daily.save_daily_reconciliation({
        "trade_date": "2026-12-23", "status": "ok",
        "shadow_tracking": {"actual_available": False, "actual_error": "QMT 桥不可用", "total_value": 0.0},
    })
    assert r1["available"] is False and "QMT 桥不可用" in r1["skipped"]
    r2 = daily.save_daily_reconciliation({
        "trade_date": "2026-12-23", "status": "ok",
        "shadow_tracking": {"total_value": 0.0},
    })
    assert r2["available"] is False and "total_value<=0" in r2["skipped"]
    assert db[daily.DAILY_RECON_COLLECTION].updates == []


# ---- 历史查询：倒序 + limit + _id→id -----------------------------------------
def test_list_reconciliations_is_descending_and_limited():
    db = _DB(daily_reconciliation=[
        {"_id": "a", "trade_date": "2026-12-16"},
        {"_id": "b", "trade_date": "2026-12-18"},
        {"_id": "c", "trade_date": "2026-12-17"},
    ])
    items = asyncio.run(daily.list_reconciliations(db, 2))
    assert [i["trade_date"] for i in items] == ["2026-12-18", "2026-12-17"]
    assert all(i["id"] and "_id" not in i for i in items)
    assert len(asyncio.run(daily.list_reconciliations(db, 999))) == 3  # MAX_HISTORY 截断


def test_get_reconciliation_hit_and_miss():
    db = _DB(daily_reconciliation=[{"_id": "x", "trade_date": "2026-12-18"}])
    doc = asyncio.run(daily.get_reconciliation(db, "2026-12-18"))
    assert doc["id"] == "x"
    assert asyncio.run(daily.get_reconciliation(db, "2026-12-17")) is None


# ---- API 路由 ---------------------------------------------------------------
def test_router_list_and_detail():
    from fastapi import HTTPException

    db = _DB(daily_reconciliation=[
        {"_id": "a", "trade_date": "2026-12-18", "analysis": {"risk_level": "medium"}},
        {"_id": "b", "trade_date": "2026-12-17"},
    ])
    listed = asyncio.run(router.list_reconciliations(30, db))
    assert listed["count"] == 2
    assert listed["items"][0]["trade_date"] == "2026-12-18"
    detail = asyncio.run(router.reconciliation_detail("2026-12-18", db))
    assert detail["analysis"]["risk_level"] == "medium"
    with pytest.raises(HTTPException) as exc:
        asyncio.run(router.reconciliation_detail("2026-01-01", db))
    assert exc.value.status_code == 404
