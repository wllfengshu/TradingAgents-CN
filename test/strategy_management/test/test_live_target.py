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

    captured = []
    calls = {"n": 0}

    async def _fake_run_daily_target(trade_date, **kwargs):
        calls["n"] += 1
        captured.append({"trade_date": trade_date, **kwargs})
        code = f"60000{calls['n']}"
        return {
            "market_grade": "green",
            "book_state": "attack",
            "regime": "momentum",
            "results": {
                "final_holdings": pd.DataFrame([{"code": code, "weight": 0.5}])
            },
        }

    monkeypatch.setattr(live_target, "run_daily_target", _fake_run_daily_target)

    payload = await live_target.write_shadow_snapshot("2026-01-10")

    assert captured[0]["trade_date"] == "2026-01-10"
    assert captured[0]["total_capital"] == live_target.SHADOW_REFERENCE_CAPITAL
    assert captured[0]["current_positions"].iloc[0]["code"] == "600000"
    assert captured[0]["index_closes"] == [1.0]
    assert payload["holdings"] == [{"code": "600001", "weight": 0.5}]

    # 同一交易日已有记录也必须重算并覆盖（用户明确要求不跳过）。
    again = await live_target.write_shadow_snapshot("2026-01-10")
    assert calls["n"] == 2
    assert again["holdings"] == [{"code": "600002", "weight": 0.5}]
    on_disk = json.loads((tmp_path / "2026-01-10.json").read_text(encoding="utf-8"))
    assert on_disk == again


@pytest.mark.asyncio
async def test_existing_shadow_snapshot_is_recomputed_and_overwritten(tmp_path, monkeypatch, caplog):
    """同交易日已有快照也必须重算覆盖，并显式记日志。"""
    day = "2026-01-10"
    old = {"trade_date": day, "holdings": [{"code": "600001", "weight": 0.5}]}
    (tmp_path / f"{day}.json").write_text(
        json.dumps(old, ensure_ascii=False), encoding="utf-8"
    )

    async def _fake_run(trade_date, **kwargs):
        return {
            "market_grade": "green",
            "book_state": "attack",
            "regime": "momentum",
            "results": {
                "final_holdings": pd.DataFrame([{"code": "600002", "weight": 0.7}])
            },
        }

    monkeypatch.setattr(live_target, "run_daily_target", _fake_run)

    with caplog.at_level("INFO", logger="zstock.strategy_management.live_target"):
        out = await live_target.write_shadow_snapshot(day)

    assert out["holdings"] == [{"code": "600002", "weight": 0.7}]
    assert json.loads((tmp_path / f"{day}.json").read_text(encoding="utf-8")) == out
    assert "强制重算并覆盖" in caplog.text
    assert "已覆盖写入" in caplog.text
