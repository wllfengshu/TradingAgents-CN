"""工作台今日状态汇总：不连生产库，日历/影子账/订单/桥全部用桩。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from web.backend import workbench_trust as wt


SH = timezone(timedelta(hours=8))


def _run(coro):
    return asyncio.run(coro)


def _patch_common(monkeypatch, *, today_trading, snapshot=None, snapshot_error=None, orders=None, orders_error=None):
    async def _trading(_day, timeout=5.0):
        return today_trading

    monkeypatch.setattr(
        "zstock.common.utils.common_utils.trading_day_status_async",
        _trading,
    )
    monkeypatch.setattr(wt, "_ping_db", lambda: None)
    monkeypatch.setattr(wt, "_calendar_years", lambda: [2026, 2027])
    monkeypatch.setattr(wt, "_next_day", lambda day: "2027-01-04" if day == "2027-01-01" else "2027-01-05")
    monkeypatch.setattr(wt, "_prev_day", lambda day: "2026-12-31")
    monkeypatch.setattr(wt, "_scheduler_rows", lambda: [
        {
            "key": "nightly",
            "name": "夜跑",
            "enabled": True,
            "status": "Ready",
            "last_status": "ok",
            "last_run": "2026-12-31 20:00:00",
            "next_run": "2027-01-04 20:00:00",
            "last_message": "",
        }
    ])
    monkeypatch.setattr(wt, "check_bridge", lambda force=False: {"ok": True, "status": "正常", "message": "ping=ok"})
    monkeypatch.setattr(wt, "scan_backup", lambda root=wt.PROJECT_ROOT: {
        "configured": False,
        "latest_path": None,
        "latest_at": None,
        "level": "warn",
        "detail": "未配置自动备份",
    })
    monkeypatch.setattr(wt, "_disk_one", lambda label, path: {
        "label": label,
        "path": str(path),
        "free_gb": 80.0,
        "level": "ok",
        "error": None,
    })

    def _load(day):
        if snapshot_error:
            raise RuntimeError(snapshot_error)
        return snapshot

    def _orders(day):
        if orders_error:
            raise RuntimeError(orders_error)
        return list(orders or [])

    monkeypatch.setattr(wt, "_load_snapshot_strict", _load)
    monkeypatch.setattr(wt, "_orders_on_day", _orders)


def test_holiday_expects_next_trading_shadow(monkeypatch):
    _patch_common(
        monkeypatch,
        today_trading=False,
        snapshot={
            "trade_date": "2027-01-04",
            "signal_trade_date": "2026-12-31",
            "market_grade": "red",
            "book_state": "defense",
            "holdings": [{"code": "511090"}],
        },
        orders=[{"order_id": "20261231-511090-S", "stock_code": "511090", "status": "filled"}],
    )
    out = _run(wt.build_trust(now=datetime(2027, 1, 1, 10, 0, tzinfo=SH)))
    assert out["session"]["label"] == "休市"
    assert out["session"]["expected_shadow_date"] == "2027-01-04"
    assert out["shadow"]["exists"] is True
    assert out["shadow"]["trade_date"] == "2027-01-04"
    assert out["execution"]["trade_date"] == "2026-12-31"
    assert out["runtime"]["backup"]["configured"] is False
    assert any(a["title"] == "未配置自动备份" and a["level"] == "warn" for a in out["actions"])
    assert out["trust"]["level"] == "warn"


def test_calendar_unknown_is_bad(monkeypatch):
    _patch_common(monkeypatch, today_trading=None, snapshot=None, orders=[])
    out = _run(wt.build_trust(now=datetime(2027, 1, 4, 10, 0, tzinfo=SH)))
    assert out["session"]["trading"] is None
    assert out["trust"]["level"] == "bad"
    assert any(a["title"] == "交易日历未知" for a in out["actions"])


def test_shadow_read_error_is_not_missing(monkeypatch):
    _patch_common(
        monkeypatch,
        today_trading=True,
        snapshot_error="too many clients",
        orders=[],
    )
    out = _run(wt.build_trust(now=datetime(2027, 1, 4, 10, 0, tzinfo=SH)))
    assert out["shadow"]["read_error"]
    assert out["shadow"]["exists"] is False
    assert any(a["title"] == "影子账读库失败" for a in out["actions"])
    assert not any(a["title"] == "应有影子账不存在" for a in out["actions"])
    assert out["trust"]["level"] == "bad"


def test_rejected_order_is_bad_even_without_job_status(monkeypatch):
    _patch_common(
        monkeypatch,
        today_trading=True,
        snapshot={
            "trade_date": "2027-01-04",
            "signal_trade_date": "2026-12-31",
            "holdings": [],
        },
        orders=[{
            "order_id": "20270104-511260-S",
            "stock_code": "511260",
            "status": "rejected",
            "rejection_reason": "未进柜台",
        }],
    )
    out = _run(wt.build_trust(now=datetime(2027, 1, 4, 10, 30, tzinfo=SH)))
    assert out["execution"]["failed_count"] == 1
    assert out["execution"]["failures"][0]["reason"] == "未进柜台"
    assert out["trust"]["level"] == "bad"
    assert any(a["title"] == "当日委托未完成" for a in out["actions"])


def test_database_down_marks_bad(monkeypatch):
    def _boom():
        raise RuntimeError("connection refused")

    monkeypatch.setattr(wt, "_ping_db", _boom)
    monkeypatch.setattr(wt, "_scheduler_rows", lambda: [])
    monkeypatch.setattr(wt, "check_bridge", lambda force=False: {"ok": True, "status": "正常", "message": ""})
    monkeypatch.setattr(wt, "scan_backup", lambda root=wt.PROJECT_ROOT: {
        "configured": True,
        "latest_path": "x",
        "latest_at": "2027-01-01T00:00:00+08:00",
        "level": "ok",
        "detail": "最近备份",
    })
    monkeypatch.setattr(wt, "_disk_one", lambda label, path: {
        "label": label, "path": str(path), "free_gb": 40.0, "level": "ok", "error": None,
    })
    out = _run(wt.build_trust(now=datetime(2027, 1, 4, 10, 0, tzinfo=SH)))
    assert out["runtime"]["database"]["ok"] is False
    assert out["trust"]["level"] == "bad"
    assert any(a["title"] == "数据库不可用" for a in out["actions"])


def test_classify_partial_before_close_is_warn():
    level, key = wt.classify_order({"status": "partial"}, after_close=False)
    assert level == "warn" and key == "partial"
    level2, _ = wt.classify_order({"status": "partial", "reconcile_status": "partial"}, after_close=True)
    assert level2 == "bad"
