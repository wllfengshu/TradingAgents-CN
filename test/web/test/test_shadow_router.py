"""影子账户展示接口：从 MongoDB 读快照、按日期倒序、容错。

2026-12-19 迁库：原来 monkeypatch SHADOW_DIR/REBALANCE_DIR 写临时 JSON，
现在统一 monkeypatch shadow_store._db_override 注入内存 FakeDB。
"""
import pytest

from test.shadow_store_fake import FakeShadowDB

from web.backend.routers import shadow as shadow_mod
from zstock.data_management import shadow_store
from zstock.strategy_management.market_book import (
    VolatilityDaySnapshot,
    replay_volatility_brake,
    resolve_volatility_brake,
)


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
    # 只展示最终结论：无盘后终态时早盘 submitted/failed 都收敛成“待执行”
    assert {h["code"]: h["rebalance_status"] for h in done["holdings"]} == {
        "511090": "pending", "511260": "pending",
    }
    assert {h["code"]: h["rebalance_detail"]["early"] for h in done["holdings"]} == {
        "511090": "submitted", "511260": "failed",
    }
    pending = by_date["2026-12-14"]
    assert pending["rebalance"]["executed"] is False
    assert pending["holdings"][0]["rebalance_status"] == "pending"


def test_rebalance_conclusion_prefers_postmarket_over_early(monkeypatch):
    """“是否完成调仓”展示最终结论：盘后终态优先，早盘兜底，细节留 rebalance_detail。"""
    db = _use_db(monkeypatch)
    _seed(db, snapshots=[
        {"trade_date": "2026-12-21",
         "holdings": [{"code": "511090", "weight": 0.5}, {"code": "511260", "weight": 0.5}]},
    ], receipts=[{
        "snapshot_date": "2026-12-21", "status": "failed",
        "by_code": {"511090": "submitted", "511260": "deferred"},
        "postmarket_by_code": {"511090": "filled", "511260": "cancel_failed"},
    }])

    snap = shadow_mod.load_shadow_snapshots()["latest"]
    by_code = {h["code"]: h for h in snap["holdings"]}
    assert by_code["511090"]["rebalance_status"] == "completed"
    assert by_code["511090"]["rebalance_result_label"] == "完成调仓"
    assert by_code["511260"]["rebalance_status"] == "failed"
    assert by_code["511260"]["rebalance_result_label"] == "调仓失败"
    # 细节仍在，供排查 tooltip；主表不展示
    assert by_code["511260"]["rebalance_detail"] == {"early": "deferred", "postmarket": "cancel_failed"}


def test_rebalance_conclusion_maps_all_postmarket_states():
    """盘后终态完整映射：拒单/撤单失败/涨跌停=失败，未成交/撤单=未成交，不能落到待执行。"""
    cases = {
        "filled": "completed", "partial": "partial", "unchanged": "unchanged",
        "rejected": "failed", "cancel_failed": "failed", "limit_blocked": "failed",
        "unfilled": "unfilled", "cancelled": "unfilled", "no_order": "pending",
    }
    for postmarket, expected in cases.items():
        assert shadow_mod._conclude_rebalance(postmarket, "submitted") == expected, postmarket
        assert shadow_mod._REBALANCE_RESULT_LABELS[expected]


def test_rebalance_conclusion_falls_back_to_early_status(monkeypatch):
    """历史快照没有 postmarket_by_code：early=unchanged 显示无需调仓，其余待执行。"""
    db = _use_db(monkeypatch)
    _seed(db, snapshots=[
        {"trade_date": "2026-12-18", "holdings": [
            {"code": "511090", "weight": 0.5}, {"code": "511260", "weight": 0.5},
        ]},
    ], receipts=[{
        "snapshot_date": "2026-12-18", "status": "success",
        "by_code": {"511090": "unchanged", "511260": "submitted"},
    }])
    snap = shadow_mod.load_shadow_snapshots()["latest"]
    by_code = {h["code"]: h["rebalance_status"] for h in snap["holdings"]}
    assert by_code == {"511090": "unchanged", "511260": "pending"}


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


# ---------- 2026-12-21 市场灯色/波动与检测脚本口径一致 ----------
def test_load_snapshots_recomputes_status_from_index_like_detector(monkeypatch):
    """影子账按 signal_trade_date 截到当日收盘重算，覆盖快照里旧/缺失字段。"""
    db = _use_db(monkeypatch)
    _seed(db, snapshots=[
        # 旧快照：缺 volatility_regime；市场灯色/波动先故意存错，应被重算覆盖
        {"trade_date": "2026-12-18", "signal_trade_date": "2026-12-17",
         "market_grade": "green", "volatility_regime": "high",
         "holdings": [{"code": "511090", "weight": 1.0}]},
        {"trade_date": "2026-12-21", "signal_trade_date": "2026-12-18",
         "market_grade": "red", "volatility_regime": "normal",
         "holdings": [{"code": "511090", "weight": 0.5}]},
    ])
    dates = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]
    closes = [1.0, 2.0, 3.0, 9.0, 10.0]
    monkeypatch.setattr(shadow_mod, "_load_index_closes", lambda: (dates, closes))
    monkeypatch.setattr(
        shadow_mod, "_volatility_brake_cfg",
        lambda: {"vol_window": 1, "confirm_days": 1},
    )

    grade_calls, replay_calls, vol_calls = [], [], []

    def _fake_score(series, *, params=None):
        grade_calls.append(list(series))
        return {
            "market_risk_level": "green" if series[-1] >= 10.0 else "red",
            "detail": {},
        }

    def _fake_replay(series, brake):
        replay_calls.append((list(series), dict(brake)))
        return [
            VolatilityDaySnapshot(
                percentile=0.5,
                raw_regime="normal",
                confirmed_regime="high" if v >= 10.0 else "normal",
                scale=0.5,
            )
            for v in series
        ]

    def _fake_vol(series, brake):
        vol_calls.append((list(series), brake))
        return 0.5, "high" if series[-1] >= 10.0 else "normal"

    monkeypatch.setattr(shadow_mod, "score_market_from_closes", _fake_score)
    monkeypatch.setattr(shadow_mod, "replay_volatility_brake", _fake_replay)
    monkeypatch.setattr(shadow_mod, "resolve_volatility_brake", _fake_vol)

    result = shadow_mod.load_shadow_snapshots()
    by_date = {x["trade_date"]: x for x in result["history"]}
    old = by_date["2026-12-18"]   # signal 12-17 → 截止 12-17
    new = by_date["2026-12-21"]   # signal 12-18 → 截止 12-18
    assert old["market_grade"] == "red"
    assert old["book_state"] == "defense"
    assert old["volatility_regime"] == "normal"
    assert old["volatility_regime_label"] == "常态"
    assert new["market_grade"] == "green"
    assert new["book_state"] == "attack"
    assert new["market_grade_label"] == "绿灯（进攻）"
    assert new["volatility_regime"] == "high"
    assert new["volatility_regime_label"] == "高波"
    # history 最新在前：先算 12-21(signal 12-18)，再算 12-18(signal 12-17)
    assert grade_calls == [[1.0, 2.0, 3.0, 9.0, 10.0], [1.0, 2.0, 3.0, 9.0]]
    # 整条序列只重放一次，不再按快照逐份重算（性能回归）
    assert replay_calls == [(closes, {"vol_window": 1, "confirm_days": 1, "enabled": True})]
    assert vol_calls == []


def test_vol_path_reuse_matches_per_snapshot_recompute():
    """一次重放按索引取档位，必须与逐份截断重放完全一致（复用正确的前提）。"""
    import math

    closes = [100.0 + 5.0 * math.sin(i / 7.0) + 0.3 * i for i in range(120)]
    brake = {
        "enabled": True, "vol_window": 5, "lookback_days": 20,
        "confirm_days": 3, "regime_low_max": 0.5, "regime_high_min": 0.7,
    }
    path = replay_volatility_brake(closes, brake)
    for idx in (30, 45, 60, 80, 119):
        snap = path[idx]
        assert snap is not None
        assert snap.confirmed_regime == resolve_volatility_brake(closes[: idx + 1], brake)[1]


def test_load_snapshots_falls_back_to_stored_status_when_index_unavailable(monkeypatch):
    """指数行情缺失/异常时保留快照存储字段，不影响影子账展示。"""
    db = _use_db(monkeypatch)
    _seed(db, snapshots=[
        {"trade_date": "2026-12-21", "signal_trade_date": "2026-12-18",
         "market_grade": "red", "book_state": "defense",
         "volatility_regime": "high",
         "holdings": [{"code": "511090", "weight": 1.0}]},
    ])

    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(shadow_mod, "_load_index_closes", _boom)
    result = shadow_mod.load_shadow_snapshots()
    snap = result["latest"]
    assert snap["market_grade"] == "red"
    assert snap["volatility_regime"] == "high"
    assert snap["volatility_regime_label"] == "高波"


def test_load_snapshots_keeps_stored_status_when_score_data_insufficient(monkeypatch):
    """检测函数返回数据不足/异常 → 回退快照存储值，不写错档位。"""
    db = _use_db(monkeypatch)
    _seed(db, snapshots=[
        {"trade_date": "2026-12-21", "signal_trade_date": "2026-12-18",
         "market_grade": "red", "book_state": "defense",
         "volatility_regime": "high",
         "holdings": [{"code": "511090", "weight": 1.0}]},
    ])
    monkeypatch.setattr(shadow_mod, "_load_index_closes", lambda: (["2026-12-18"], [10.0]))
    monkeypatch.setattr(
        shadow_mod, "score_market_from_closes",
        lambda series, params=None: {
            "market_risk_level": "yellow",
            "detail": {"reason": "data_insufficient"},
        },
    )
    out = shadow_mod.load_shadow_snapshots()["latest"]
    assert out["market_grade"] == "red"
    assert out["volatility_regime"] == "high"

    # 检测函数抛异常也同样回退
    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(shadow_mod, "score_market_from_closes", _boom)
    out2 = shadow_mod.load_shadow_snapshots()["latest"]
    assert out2["market_grade"] == "red"
    assert out2["volatility_regime"] == "high"


def test_load_snapshots_skips_recompute_when_too_few_bars(monkeypatch):
    db = _use_db(monkeypatch)
    _seed(db, snapshots=[
        {"trade_date": "2026-12-21", "signal_trade_date": "2026-12-18",
         "market_grade": "red", "volatility_regime": "high",
         "holdings": []},
    ])
    monkeypatch.setattr(shadow_mod, "_load_index_closes", lambda: (["2026-12-18"], [10.0]))
    monkeypatch.setattr(
        shadow_mod, "score_market_from_closes",
        lambda series, params=None: {"market_risk_level": "green", "detail": {}},
    )
    called = []
    monkeypatch.setattr(
        shadow_mod, "resolve_volatility_brake",
        lambda series, brake: (called.append(True) or (1.0, "normal")),
    )
    out = shadow_mod.load_shadow_snapshots()["latest"]
    # 样本不足 vol_window+confirm+2（默认 27）→ 不重算波动、回退 stored high
    assert out["volatility_regime"] == "high"
    assert called == []


def test_load_snapshots_skips_recompute_before_index_history(monkeypatch):
    """signal_trade_date 早于指数行情起点 → 保持快照存储状态。"""
    db = _use_db(monkeypatch)
    _seed(db, snapshots=[
        {"trade_date": "2020-01-01", "signal_trade_date": "2019-12-31",
         "market_grade": "red", "volatility_regime": "normal",
         "holdings": []},
    ])
    monkeypatch.setattr(shadow_mod, "_load_index_closes", lambda: (["2026-12-18"], [10.0]))
    out = shadow_mod.load_shadow_snapshots()["latest"]
    assert out["market_grade"] == "red"
    assert out["volatility_regime"] == "normal"


def test_load_index_closes_reads_sorted_positive_close(monkeypatch):
    """_load_index_closes：按日期排序、跳过坏 close；读库异常返回空序列。"""
    db = _use_db(monkeypatch)
    col = db["zstock_ohlcv"]
    col.docs.update({
        1: {"code": "399300", "period": "D", "trade_date": "2026-12-18", "close": 3990.7},
        2: {"code": "399300", "period": "D", "trade_date": "2026-12-17", "close": "bad"},
        3: {"code": "399300", "period": "D", "trade_date": "2026-12-16", "close": 3995.2},
        4: {"code": "399300", "period": "D", "trade_date": "2026-12-15", "close": 0},
        5: {"code": "399300", "period": "D", "trade_date": "2026-12-14", "close": 3991.3},
    })
    dates, closes = shadow_mod._load_index_closes()
    assert dates == ["2026-12-14", "2026-12-16", "2026-12-18"]
    assert closes == [3991.3, 3995.2, 3990.7]

    def _boom():
        raise RuntimeError("mongo down")

    monkeypatch.setattr(shadow_store, "get_sync_database", _boom)
    assert shadow_mod._load_index_closes() == ([], [])
