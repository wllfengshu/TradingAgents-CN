"""影子账快照：必须把上一交易日的影子持仓当作 current_positions 传进
execute_full_pipeline，否则硬止损/移动止盈/换手缓冲这些规则永远不会在
影子账里触发（见 live_target.py 的说明）。

2026-12-27 起快照落 PostgreSQL：测试在仓储函数层注入内存 FakeShadowStore。
"""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from test.shadow_store_fake import install_fake_shadow_store
from zstock.data_management import shadow_store
from zstock.strategy_management import live_target


@pytest.fixture(autouse=True)
def _isolated_shadow_db(monkeypatch):
    return install_fake_shadow_store(monkeypatch)


@pytest.fixture(autouse=True)
def _fake_book_inputs(monkeypatch):
    async def _fake_load_index_closes(trade_date, **kwargs):
        return [1.0]

    monkeypatch.setattr(
        "zstock.strategy_management.market_book.load_index_closes",
        _fake_load_index_closes,
    )


def _seed_snapshot(db, day, holdings):
    shadow_store.save_snapshot(
        {"trade_date": day, "signal_trade_date": day, "holdings": holdings}, db=db
    )


def test_no_previous_shadow_means_no_current_positions():
    assert live_target._load_previous_shadow_positions("2026-01-10") is None


def test_previous_shadow_feeds_current_positions(_isolated_shadow_db):
    _seed_snapshot(_isolated_shadow_db, "2026-01-09", [{"code": "600000", "weight": 0.2}])
    out = live_target._load_previous_shadow_positions("2026-01-10")
    assert out is not None
    assert out.iloc[0]["code"] == "600000"
    assert out.iloc[0]["weight"] == pytest.approx(0.2)


def test_later_dated_snapshots_are_ignored(_isolated_shadow_db):
    _seed_snapshot(_isolated_shadow_db, "2026-01-11", [{"code": "600000", "weight": 0.9}])
    assert live_target._load_previous_shadow_positions("2026-01-10") is None


@pytest.mark.asyncio
async def test_write_shadow_snapshot_passes_context_through(_isolated_shadow_db, monkeypatch):
    _seed_snapshot(_isolated_shadow_db, "2026-01-09", [{"code": "600000", "weight": 0.2}])

    captured = []
    calls = {"n": 0}

    async def _fake_run_daily_target(trade_date, **kwargs):
        calls["n"] += 1
        captured.append({"trade_date": trade_date, **kwargs})
        code = f"60000{calls['n']}"
        return {
            "market_grade": "green",
            "book_state": "attack",
            "volatility_scale": 1.0,
            "volatility_percentile": 0.3,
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
    in_db = shadow_store.load_snapshot("2026-01-10", db=_isolated_shadow_db)
    assert in_db == again


@pytest.mark.asyncio
async def test_existing_shadow_snapshot_is_recomputed_and_overwritten(
    _isolated_shadow_db, monkeypatch, caplog
):
    """同交易日已有快照也必须重算覆盖，并显式记日志。"""
    day = "2026-01-10"
    _seed_snapshot(_isolated_shadow_db, day, [{"code": "600001", "weight": 0.5}])

    async def _fake_run(trade_date, **kwargs):
        return {
            "market_grade": "green",
            "book_state": "attack",
            "volatility_scale": 1.0,
            "volatility_percentile": 0.3,
            "results": {
                "final_holdings": pd.DataFrame([{"code": "600002", "weight": 0.7}])
            },
        }

    monkeypatch.setattr(live_target, "run_daily_target", _fake_run)

    with caplog.at_level("INFO", logger="zstock.strategy_management.live_target"):
        out = await live_target.write_shadow_snapshot(day)

    assert out["holdings"] == [{"code": "600002", "weight": 0.7}]
    assert shadow_store.load_snapshot(day, db=_isolated_shadow_db) == out
    assert "强制重算并覆盖" in caplog.text
    assert "已覆盖写入" in caplog.text


@pytest.mark.asyncio
async def test_write_shadow_snapshot_requests_inclusive_signal_day_data(
    _isolated_shadow_db, monkeypatch
):
    """夜跑写影子账必须让 book inputs 含 signal_day 收盘，与检测脚本口径一致。"""
    seen = {}

    async def _load(trade_date, **kwargs):
        seen["trade_date"] = trade_date
        seen.update(kwargs)
        return []

    monkeypatch.setattr(
        "zstock.strategy_management.market_book.load_index_closes", _load
    )

    async def _fake_run(trade_date, **kwargs):
        return {
            "market_grade": "red",
            "book_state": "defense",
            "volatility_regime": "high",
            "results": {"final_holdings": pd.DataFrame([{"code": "511090", "weight": 1.0}])},
        }

    monkeypatch.setattr(live_target, "run_daily_target", _fake_run)
    payload = await live_target.write_shadow_snapshot(
        "2026-12-18", snapshot_trade_date="2026-12-21"
    )
    assert seen == {"trade_date": "2026-12-18", "include_trade_date": True}
    assert payload["volatility_regime"] == "high"
    assert payload["trade_date"] == "2026-12-21"
    assert payload["signal_trade_date"] == "2026-12-18"


@pytest.mark.asyncio
async def test_broker_positions_override_shadow(_isolated_shadow_db, monkeypatch):
    _seed_snapshot(_isolated_shadow_db, "2026-12-25", [{"code": "511260", "weight": 1.0}])
    seen = {}

    async def _fake_run(trade_date, **kwargs):
        seen.update(kwargs)
        return {"results": {"final_holdings": pd.DataFrame()}}

    monkeypatch.setattr(live_target, "run_daily_target", _fake_run)
    account = {"holdings": [{"code": "511090", "weight": 0.36, "volume": 2900}]}
    payload = await live_target.write_shadow_snapshot(
        "2026-12-28", snapshot_trade_date="2026-12-29", broker_account=account
    )
    assert seen["current_positions"].to_dict("records") == [{"code": "511090", "weight": 0.36}]
    assert payload["positions_source"] == "broker"

    payload = await live_target.write_shadow_snapshot(
        "2026-12-28", snapshot_trade_date="2026-12-29"
    )
    assert seen["current_positions"]["code"].tolist() == ["511260"]
    assert payload["positions_source"] == "shadow"
