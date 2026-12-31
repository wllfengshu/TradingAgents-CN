"""交易日历解析与影子账标签日。不连 stockdb，不写生产库。"""
from __future__ import annotations

from datetime import datetime

import pytest

from zstock.data_management.script.sync_trade_calendar import parse_calendar_payload
from zstock.monitor_management import collectors


def test_parse_calendar_payload_reads_dates():
    days = parse_calendar_payload(
        {"dates": ["2026-12-31", "20261230", "2026-12-31"]},
        2026,
    )
    assert days == ["2026-12-31", "2026-12-30", "2026-12-31"]


def test_parse_calendar_payload_rejects_other_year():
    with pytest.raises(RuntimeError):
        parse_calendar_payload({"dates": ["2027-01-04"]}, 2026)


def test_parse_calendar_payload_rejects_error_dict():
    with pytest.raises(RuntimeError):
        parse_calendar_payload({"error": "HTTP 502: online request failed"}, 2026)


def test_label_day_skips_holiday_when_calendar_available(monkeypatch):
    def _next(day, limit_days=40):
        assert str(day)[:10] == "2026-12-31"
        return "2027-01-04"

    monkeypatch.setattr(
        "zstock.data_management.stores.calendar_store.next_trading_day_after",
        _next,
    )
    assert collectors.label_day_after_signal_day("2026-12-31") == "2027-01-04"


def test_label_day_fails_when_calendar_missing(monkeypatch):
    monkeypatch.setattr(
        "zstock.data_management.stores.calendar_store.next_trading_day_after",
        lambda day, limit_days=40: None,
    )
    with pytest.raises(RuntimeError, match="交易日历未覆盖"):
        collectors.label_day_after_signal_day("2026-12-31")


def test_previous_trading_day_skips_holiday(monkeypatch):
    monkeypatch.setattr(
        "zstock.data_management.stores.calendar_store.previous_trading_day_before",
        lambda day, limit_days=40: "2026-12-31",
    )
    assert collectors.previous_trading_day_before(datetime(2027, 1, 4, 8, 0)) == "2026-12-31"
