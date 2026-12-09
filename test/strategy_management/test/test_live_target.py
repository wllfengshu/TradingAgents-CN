"""影子账快照：必须把上一交易日的影子持仓当作 current_positions 传进
execute_full_pipeline，否则硬止损/移动止盈/换手缓冲这些规则永远不会在
影子账里触发（见 live_target.py 的说明）。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pandas as pd
import pytest

from zstock.strategy_management import live_target


@pytest.fixture(autouse=True)
def _isolated_shadow_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(live_target, "SHADOW_DIR", tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def _fake_book_inputs(monkeypatch):
    async def _fake_load_book_market_inputs(trade_date, **kwargs):
        return SimpleNamespace(index_bars=[{"close": 1.0}], index_closes=[1.0], asset_closes={})

    monkeypatch.setattr(
        "zstock.strategy_management.market_book.load_book_market_inputs",
        _fake_load_book_market_inputs,
    )


def test_no_previous_shadow_means_no_current_positions(tmp_path):
    assert live_target._load_previous_shadow_positions("2026-01-10") is None


def test_previous_shadow_feeds_current_positions(tmp_path):
    (tmp_path / "2026-01-09.json").write_text(
        json.dumps({"holdings": [{"code": "600000", "weight": 0.2}]}),
        encoding="utf-8",
    )
    out = live_target._load_previous_shadow_positions("2026-01-10")
    assert out is not None
    assert out.iloc[0]["code"] == "600000"
    assert out.iloc[0]["weight"] == pytest.approx(0.2)


def test_later_dated_files_are_ignored(tmp_path):
    (tmp_path / "2026-01-11.json").write_text(
        json.dumps({"holdings": [{"code": "600000", "weight": 0.9}]}),
        encoding="utf-8",
    )
    assert live_target._load_previous_shadow_positions("2026-01-10") is None


@pytest.mark.asyncio
async def test_write_shadow_snapshot_passes_context_through(tmp_path, monkeypatch):
    (tmp_path / "2026-01-09.json").write_text(
        json.dumps({"holdings": [{"code": "600000", "weight": 0.2}]}),
        encoding="utf-8",
    )

    captured = {}

    async def _fake_run_daily_target(trade_date, **kwargs):
        captured["trade_date"] = trade_date
        captured.update(kwargs)
        return {
            "market_grade": "green",
            "book_state": "attack",
            "regime": "momentum",
            "results": {
                "final_holdings": pd.DataFrame([{"code": "600001", "weight": 0.5}])
            },
        }

    monkeypatch.setattr(live_target, "run_daily_target", _fake_run_daily_target)

    payload = await live_target.write_shadow_snapshot("2026-01-10")

    assert captured["trade_date"] == "2026-01-10"
    assert captured["total_capital"] == live_target.SHADOW_REFERENCE_CAPITAL
    assert captured["current_positions"].iloc[0]["code"] == "600000"
    assert captured["index_closes"] == [1.0]
    assert payload["holdings"] == [{"code": "600001", "weight": 0.5}]

    # 同一交易日已有记录：第二次调用不应该再跑一遍（否则买入确认天数会被算两次）。
    captured.clear()
    again = await live_target.write_shadow_snapshot("2026-01-10")
    assert captured == {}
    assert again == payload
