from __future__ import annotations

import json

from web.backend.job_scripts import morning_wecom as mw


def test_load_premarket_brief_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(mw, "PREMARKET_JSON_DIR", tmp_path)
    brief = mw.load_premarket_brief("2026-12-17")
    assert brief["available"] is False


def test_format_includes_premarket_high_warning(tmp_path, monkeypatch):
    monkeypatch.setattr(mw, "PREMARKET_JSON_DIR", tmp_path)
    tmp_path.joinpath("2026-12-17.json").write_text(
        json.dumps(
            {
                "analysis": {"risk_level": "high", "summary": "测试摘要"},
                "rules": {"pass_count": 4, "warn_count": 0, "fail_count": 1, "risk_floor": "high"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    brief = mw.load_premarket_brief("2026-12-17")
    msg = mw.format_morning_wecom_message(
        {"status": "ok", "trade_date": "2026-12-17", "target_count": 2, "orders_submitted": 2},
        {"signal_trade_date": "2026-12-16", "market_grade": "red"},
        {"511090": "submitted"},
        "2026-12-16",
        brief,
    )
    assert "未阻断下单" in msg
    assert "风险偏高" in msg or "fail" in msg
    assert "9:15 早盘任务" in msg


def test_push_morning_wecom_calls_sender(monkeypatch, tmp_path):
    monkeypatch.setattr(mw, "PREMARKET_JSON_DIR", tmp_path)
    sent = {}

    def _send(md):
        sent["body"] = md

    monkeypatch.setattr(
        "zstock.monitor_management.wecom_sender.send_markdown", _send
    )
    monkeypatch.setattr(
        "zstock.monitor_management.event_log.record_event", lambda *a, **k: None
    )
    ok, reason = mw.push_morning_wecom(
        {"status": "error", "trade_date": "2026-12-17", "error": "影子账缺失"},
        {},
        {},
        "",
        trade_date="2026-12-17",
    )
    assert ok is True
    assert reason is None
    assert "未找到" in sent["body"] or "未跑" in sent["body"]

