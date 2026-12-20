"""影子账户展示接口：从 MongoDB 读快照、按日期倒序、容错。

2026-12-19 迁库：原来 monkeypatch SHADOW_DIR/REBALANCE_DIR 写临时 JSON，
现在统一 monkeypatch shadow_store._db_override 注入内存 FakeDB。
"""
import pytest

from test.shadow_store_fake import FakeShadowDB

from web.backend.routers import shadow as shadow_mod
from zstock.data_management import shadow_store


def _seed(db, snapshots=None, receipts=None):
    snapshots = snapshots or []
    receipts = receipts or []
    for s in snapshots:
        doc = dict(s)
        doc["_id"] = doc.get("trade_date")
        db[shadow_store.COL_SNAPSHOTS].docs[doc["_id"]] = doc
    for r in receipts:
        doc = dict(r)
        doc["_id"] = doc.get("snapshot_date")
        db[shadow_store.COL_RECEIPTS].docs[doc["_id"]] = doc


def _use_db(monkeypatch):
    db = FakeShadowDB()
    monkeypatch.setattr(shadow_store, "_db_override", db)
    return db


def test_load_snapshots_sorted_and_labeled(monkeypatch):
    db = _use_db(monkeypatch)
    _seed(db, snapshots=[
        {"trade_date": "2026-12-10", "market_grade": "red",
         "book_state": "defense", "volatility_regime": "high",
         "holdings": [{"code": "518880", "weight": 0.3}, {"code": "511090", "weight": 0.7}]},
        {"trade_date": "2026-12-15", "market_grade": "green",
         "book_state": "attack", "volatility_regime": "normal",
         "holdings": [{"code": "999999", "weight": 1.0}]},
    ])

    result = shadow_mod.load_shadow_snapshots()
    assert result["available"] is True
    assert [s["trade_date"] for s in result["history"]] == ["2026-12-15", "2026-12-10"]
    assert result["latest"] is result["history"][0]
    latest = result["latest"]
    assert latest["market_grade_label"] == "绿灯（进攻）"
    assert latest["book_state_label"] == "进攻"
    assert latest["volatility_regime"] == "normal"
    assert latest["volatility_regime_label"] == "常态"
    assert latest["holdings"][0]["name"] == "999999"
    older = result["history"][1]
    assert older["market_grade_label"] == "红灯（防守）"
    assert older["volatility_regime"] == "high"
    assert older["volatility_regime_label"] == "高波"
    assert older["holdings"][0]["code"] == "511090"
    assert older["holdings"][0]["name"] == "30年国债 ETF"


def test_rebalance_status_from_receipt(monkeypatch):
    """有回执的快照：每行按 by_code 标注调仓状态；无回执标 pending。"""
    db = _use_db(monkeypatch)
    _seed(
        db,
        snapshots=[
            {"trade_date": "2026-12-15", "market_grade": "red",
             "holdings": [{"code": "511090", "weight": 0.6}, {"code": "511260", "weight": 0.4}]},
            {"trade_date": "2026-12-14",
             "holdings": [{"code": "511090", "weight": 1.0}]},
        ],
        receipts=[{
            "snapshot_date": "2026-12-15", "execution_date": "2026-12-16",
            "executed_at": "2026-12-16 09:27:10", "status": "success",
            "by_code": {"511090": "submitted", "511260": "failed"},
        }],
    )

    result = shadow_mod.load_shadow_snapshots()
    by_date = {s["trade_date"]: s for s in result["history"]}
    done = by_date["2026-12-15"]
    assert done["rebalance"]["executed"] is True
    assert done["rebalance"]["execution_date"] == "2026-12-16"
    assert {h["code"]: h["rebalance_status"] for h in done["holdings"]} == {
        "511090": "submitted", "511260": "failed",
    }
    pending = by_date["2026-12-14"]
    assert pending["rebalance"]["executed"] is False
    assert pending["holdings"][0]["rebalance_status"] == "pending"


def test_load_snapshots_no_snapshots(monkeypatch):
    """MongoDB 里没有任何快照：available=False。"""
    _use_db(monkeypatch)
    result = shadow_mod.load_shadow_snapshots()
    assert result["available"] is False
    assert result["latest"] is None and result["history"] == []
    assert "没有快照" in result["error"]


def test_load_snapshots_skips_corrupt_snapshot(monkeypatch):
    """单份快照字段异常不拖垮整体：坏的那份被跳过，其余正常展示。"""
    db = _use_db(monkeypatch)
    _seed(db, snapshots=[
        {"trade_date": "2026-12-16", "holdings": "bad-type"},
        {"trade_date": "2026-12-15",
         "holdings": [{"code": "511090", "weight": 1.0}]},
    ])
    result = shadow_mod.load_shadow_snapshots()
    assert result["available"] is True
    assert len(result["history"]) == 1
    assert result["history"][0]["trade_date"] == "2026-12-15"
    assert "读取失败" in result["error"]


def test_router_registered():
    assert shadow_mod.router.prefix == "/api/trade/shadow"
    assert any(getattr(r, "path", "") == "/api/trade/shadow" and "GET" in getattr(r, "methods", set())
               for r in shadow_mod.router.routes)
    from pathlib import Path

    main_src = (Path(__file__).resolve().parents[3] / "web" / "backend" / "main.py").read_text(encoding="utf-8")
    assert "app.include_router(shadow.router)" in main_src
