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
    async def _market():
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


def test_qmt_ping_fail_is_validation_fail(monkeypatch):
    async def _market():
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
