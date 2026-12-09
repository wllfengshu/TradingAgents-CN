"""再挤几条分支：overnight init 回退、selection by_regime、execution 列级 grade。"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pandas as pd
import pytest

from zstock.strategy_management.strategy_section.schema import extract_market_grade
from zstock.strategy_management.script import overnight_backtest as ob
from zstock.strategy_management.strategy_section.selection import (
    _normalize_sector_ranks,
    resolve_force_gate_settings,
    score_and_compose_final,
)


def test_extract_grade_from_column():
    df = pd.DataFrame({"market_grade": ["green", "green"]})
    assert extract_market_grade(df) == "green"
    df2 = pd.DataFrame({"market_grade": [None]})
    assert extract_market_grade(df2) == "unknown"


def test_normalize_ranks():
    assert _normalize_sector_ranks([]) == {}
    assert _normalize_sector_ranks([("S1", 1.0)]) == {"S1": 100.0}


def test_resolve_gate_by_regime_partial_keys():
    thr, mode, sus = resolve_force_gate_settings(
        {
            "threshold_pct": 0.02,
            "gate_mode": "inflow",
            "min_sustained_days": 1,
            "by_regime": {
                "momentum": {
                    # 只改 mode，threshold/min_sustained 走全局（覆盖 209/211/213 跳过臂）
                    "gate_mode": "outflow",
                }
            },
        },
        "momentum",
        "green",
    )
    assert thr == pytest.approx(0.02)
    assert mode == "outflow"
    assert sus == 1


@pytest.mark.asyncio
async def test_async_main_init_fallback(tmp_path, monkeypatch):
    args = ob.build_parser().parse_args(
        [
            "--year",
            "2024",
            "--end-date",
            "2024-03-31",
            "--skip-precompute",
            "--skip-eval",
            "--skip-grid",
            "--skip-sensitivity",
            "--no-quarters",
            "--output",
            str(tmp_path),
        ]
    )

    async def _fail_init():
        raise RuntimeError("init fail")

    class DB:
        async def init_mongodb(self):
            return None

    async def _ok_close():
        return None

    monkeypatch.setattr(
        "zstock.common.utils.db_utils.init_zstock_database",
        _fail_init,
    )
    import zstock.common.utils.db_utils as db_mod

    monkeypatch.setattr(db_mod, "db_manager", DB())
    monkeypatch.setattr(db_mod, "close_zstock_database", _ok_close)
    monkeypatch.setattr(ob, "preflight_checks", AsyncMock(return_value={"ok": True, "issues": []}))
    monkeypatch.setattr(ob, "backup_strategy_params", lambda d: d / "bak.json")
    monkeypatch.setattr(
        ob, "check_factor_coverage_by_year", AsyncMock(return_value={"by_year": {}})
    )

    async def _empty(*a, **k):
        return {}

    monkeypatch.setattr(
        "zstock.strategy_management.script.grid_search_real.load_ohlcv",
        _empty,
    )
    # empty ohlcv → 1
    assert await ob.async_main(args) == 1
