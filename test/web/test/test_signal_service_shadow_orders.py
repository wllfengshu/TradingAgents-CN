"""手动下单须读影子账，与早盘 09:25 同源。"""
from __future__ import annotations

import pytest
import pandas as pd


@pytest.mark.asyncio
async def test_execute_orders_loads_shadow_not_live_strategy(monkeypatch):
    from web.backend.signal_service import StrategySignalService

    svc = StrategySignalService.instance()
    called = {"signals": False, "pipeline": False}

    async def _fake_targets(trade_date: str):
        frame = pd.DataFrame([{"code": "600000", "weight": 0.5}])
        return frame, {
            "meta": {"source": "shadow", "trade_date": trade_date},
            "targets": [{"code": "600000", "weight": 0.5}],
        }

    async def _fake_get_daily_signals(*args, **kwargs):
        called["signals"] = True
        return {}

    class FakePipe:
        def __init__(self, **kwargs):
            called["reconcile_after_execution"] = kwargs.get("reconcile_after_execution")

        async def execute_full_pipeline(self, target_positions, trade_date, strategy=None):
            called["pipeline"] = True
            called["strategy"] = strategy
            assert len(target_positions) == 1
            return {"status": "success", "statistics": {"orders_submitted": 0}}

    def _fake_pipeline_factory():
        return FakePipe(reconcile_after_execution=False)

    monkeypatch.setattr(svc, "_targets_from_shadow_snapshot", _fake_targets)
    monkeypatch.setattr(svc, "get_daily_signals", _fake_get_daily_signals)
    monkeypatch.setattr(
        "web.backend.job_scripts._base.pipeline_for_shadow_live_submit",
        _fake_pipeline_factory,
    )
    monkeypatch.setattr(
        "zstock.common.logging_setup.attach_file_log",
        lambda name: "/tmp/test-order.log",
    )

    out = await svc.execute_orders("2026-12-17")
    assert called["pipeline"] and not called["signals"]
    assert called["strategy"] == "twap_buy"
    assert called["reconcile_after_execution"] is False
    assert out["execution"]["status"] == "success"
    assert out["signals"]["meta"]["source"] == "shadow"


@pytest.mark.asyncio
async def test_targets_from_shadow_rejects_stale_signal(monkeypatch):
    from web.backend.signal_service import StrategySignalService

    svc = StrategySignalService.instance()

    def _load(_day, **kw):
        return (
            {
                "trade_date": "2026-12-17",
                "signal_trade_date": "2026-12-15",
                "holdings": [{"code": "600000", "weight": 1.0}],
            },
            None,
        )

    async def _market():
        return "2026-12-16"

    monkeypatch.setattr(
        "web.backend.job_scripts._base.load_shadow_for_calendar_day", _load
    )
    monkeypatch.setattr(svc, "_latest_market_day", _market)

    with pytest.raises(ValueError, match="signal_trade_date"):
        await svc._targets_from_shadow_snapshot("2026-12-17")

