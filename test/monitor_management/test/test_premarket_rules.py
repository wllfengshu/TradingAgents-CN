"""premarket_rules：risk floor 与规则评估（Mongo/QMT 可 mock）。"""

from __future__ import annotations

import asyncio

import pytest

from zstock.monitor_management import premarket_rules as rules


def test_bump_risk_and_apply_floor():
    assert rules.bump_risk("none", "high") == "high"
    assert rules.bump_risk("medium", "low") == "medium"
    assert rules.apply_risk_floor("low", "high") == "high"


@pytest.mark.parametrize(
    "signal_day,market_day,expect_status,expect_floor_at_least",
    [
        ("2026-12-16", "2026-12-16", "pass", "none"),
        ("2026-12-15", "2026-12-16", "fail", "high"),
        ("", "2026-12-16", "warn", "medium"),
    ],
)
def test_evaluate_signal_freshness(
    monkeypatch, signal_day, market_day, expect_status, expect_floor_at_least
):
    async def _market(*args, **kwargs):
        return market_day

    def _qmt():
        return True, "ok"

    monkeypatch.setattr(rules, "latest_market_trade_date", _market)
    monkeypatch.setattr(rules, "check_qmt_ping_sync", _qmt)

    targets = {
        "available": True,
        "signal_trade_date": signal_day,
        "market_grade": "green",
        "book_state": "attack",
        "holdings": [{"code": "511090", "weight": 1.0}],
    }
    health = {
        "nightly_scheduler": {
            "available": True,
            "last_status": "ok",
            "last_run": "2026-12-16 20:00:00",
            "last_message": "",
        },
        "trading_tasks": {
            "available": True,
            "tasks": {"morning": {"available": True, "enabled": True}},
        },
    }
    out = asyncio.run(
        rules.evaluate_premarket_rules(targets, health, calendar_shadow_day="2026-12-17")
    )
    fresh = next(c for c in out["checks"] if c["id"] == "signal_fresh")
    assert fresh["status"] == expect_status
    if expect_floor_at_least == "high":
        assert out["risk_floor"] == "high"


def test_latest_market_trade_date_logs_exception(monkeypatch, caplog):
    from zstock.data_management import shadow_store

    class _BrokenDB:
        def __getitem__(self, name):
            raise RuntimeError("跨 event loop 的旧错误")

    monkeypatch.setattr(shadow_store, "_db_override", _BrokenDB())
    with caplog.at_level("WARNING", logger="zstock.monitor_management.premarket_rules"):
        assert asyncio.run(rules.latest_market_trade_date()) == ""
    assert "查询全市场最新行情日失败" in caplog.text
    assert "跨 event loop 的旧错误" in caplog.text


def test_qmt_ping_fail_is_validation_fail(monkeypatch):
    async def _market(*args, **kwargs):
        return "2026-12-17"

    def _qmt():
        return False, "connect 返回 False"

    monkeypatch.setattr(rules, "latest_market_trade_date", _market)
    monkeypatch.setattr(rules, "check_qmt_ping_sync", _qmt)

    targets = {
        "available": True,
        "signal_trade_date": "2026-12-17",
        "market_grade": "red",
        "book_state": "defense",
        "holdings": [{"code": "511090", "weight": 1.0}],
    }
    health = {
        "nightly_scheduler": {"available": True, "last_status": "ok", "last_run": "x"},
        "trading_tasks": {
            "available": True,
            "tasks": {"morning": {"available": True, "enabled": True}},
        },
    }
    out = asyncio.run(
        rules.evaluate_premarket_rules(targets, health, calendar_shadow_day="2026-12-18")
    )
    qmt = next(c for c in out["checks"] if c["id"] == "qmt_ping")
    assert qmt["status"] == "fail"
    assert rules.has_validation_failure(out) is True


def test_format_rules_for_prompt_shows_floor():
    blob = {
        "pass_count": 2,
        "warn_count": 1,
        "fail_count": 0,
        "risk_floor": "medium",
        "checks": [{"status": "warn", "name": "x", "detail": "d"}],
        "nightly_log_filter": {"filtered_after": "2026-12-16 20:05:00"},
    }
    text = "\n".join(rules.format_rules_for_prompt(blob))
    assert "risk_floor=medium" in text
    assert "20:05:00" in text


def test_latest_market_trade_date_bounds_query_to_before(monkeypatch):
    """补跑历史交易日时行情库已同步进执行日当天（甚至之后）的行情，
    最新行情日必须按 before 截断到执行日开盘前可得的行情，否则
    signal_trade_date 必然被判过旧。实时运行（不传 before）口径不变。
    """
    from zstock.data_management import shadow_store

    captured = {}

    class FakeCollection:
        def find_one(self, query, projection=None, sort=None):
            captured.update(query=query, projection=projection, sort=sort)
            return {"trade_date": "2026-12-17"}

    class FakeDB:
        def __getitem__(self, key):
            captured["collection"] = key
            return FakeCollection()

    monkeypatch.setattr(shadow_store, "_db_override", FakeDB())

    assert asyncio.run(rules.latest_market_trade_date(before="2026-12-18")) == "2026-12-17"
    assert captured["collection"] == "zstock_ohlcv"
    assert captured["query"] == {"period": "D", "trade_date": {"$lt": "2026-12-18"}}
    assert captured["sort"] == [("trade_date", -1)]
    assert captured["projection"] == {"trade_date": 1}

    assert asyncio.run(rules.latest_market_trade_date()) == "2026-12-17"
    assert captured["query"] == {"period": "D"}


def test_evaluate_passes_market_day_before_for_backfill(monkeypatch):
    """盘前体检补跑必须把目标交易日透传成行情日上界；否则规则引擎会把
    signal 判成 fail、risk_floor 抬到 high，写出错误的「严重」报告并推企微。
    """
    seen = {}

    async def _market(*, before=None):
        seen["before"] = before
        # 模拟库里已有 12-18 行情；按 12-18 截断后只能拿到 12-17。
        return "2026-12-17" if before == "2026-12-18" else "2026-12-18"

    monkeypatch.setattr(rules, "latest_market_trade_date", _market)
    monkeypatch.setattr(rules, "check_qmt_ping_sync", lambda: (True, "ok"))

    targets = {
        "available": True,
        "signal_trade_date": "2026-12-17",
        "market_grade": "green",
        "book_state": "attack",
        "holdings": [{"code": "511090", "weight": 1.0}],
    }
    health = {
        "nightly_scheduler": {
            "available": True, "last_status": "ok",
            "last_run": "2026-12-17 20:00:00", "last_message": "",
        },
        "trading_tasks": {
            "available": True,
            "tasks": {"morning": {"available": True, "enabled": True}},
        },
    }
    out = asyncio.run(rules.evaluate_premarket_rules(
        targets, health, calendar_shadow_day="2026-12-18",
        market_day_before="2026-12-18",
    ))
    assert seen["before"] == "2026-12-18"
    fresh = next(c for c in out["checks"] if c["id"] == "signal_fresh")
    assert fresh["status"] == "pass"
    assert out["market_day"] == "2026-12-17"
    assert out["risk_floor"] == "none"

    # 不传上界就退回实时口径，同一份 signal 会被判过旧（护栏用）。
    out_live = asyncio.run(rules.evaluate_premarket_rules(
        targets, health, calendar_shadow_day="2026-12-18",
    ))
    assert seen["before"] is None
    assert out_live["risk_floor"] == "high"


def test_evaluate_backfill_skips_realtime_qmt_ping(monkeypatch):
    """补跑历史日不 ping 当前 QMT 桥：桥状态属于运行时刻、不可回溯，
    不能生成一个 qmt_ping 检查项，更不能让它把 risk_floor 抬到 high。
    """
    async def _market(*, before=None):
        return "2026-12-17"

    def _should_not_ping():
        raise AssertionError("补跑时不该 ping 当前 QMT 桥")

    monkeypatch.setattr(rules, "latest_market_trade_date", _market)
    monkeypatch.setattr(rules, "check_qmt_ping_sync", _should_not_ping)

    targets = {
        "available": True,
        "signal_trade_date": "2026-12-17",
        "market_grade": "green",
        "book_state": "attack",
        "holdings": [{"code": "511090", "weight": 1.0}],
    }
    health = {
        "nightly_scheduler": {
            "available": True, "last_status": "ok",
            "last_run": "2026-12-17 20:00:00", "last_message": "",
        },
        "trading_tasks": {
            "available": True,
            "tasks": {"morning": {"available": True, "enabled": True}},
        },
    }
    out = asyncio.run(rules.evaluate_premarket_rules(
        targets, health, calendar_shadow_day="2026-12-18",
        market_day_before="2026-12-18", backfill=True,
    ))
    assert not any(c["id"] == "qmt_ping" for c in out["checks"])
    assert out["qmt_ok"] is None
    assert out["risk_floor"] == "none"
    assert out["market_day_before"] == "2026-12-18"
    # 规则引擎结论要写明行情日被截断到执行日之前，别让 AI 误读成全库最新。
    assert "截至 2026-12-18 之前" in "\n".join(rules.format_rules_for_prompt(out))
