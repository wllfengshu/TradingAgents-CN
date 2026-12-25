"""行业 ETF：持有侧 MA20 出场 + 主题簇持仓上限。"""

from __future__ import annotations

import pytest

from zstock.strategy_management.strategy_etf.clusters import apply_cluster_cap
from zstock.factor_management.factors_etf import EtfFactors
from zstock.strategy_management.market_book import end_i
from zstock.strategy_management.strategy_etf.rotation import (
    _gate_fail_streak,
    _held_ma20_exit_triggered,
    industry_targets,
)


def _flat_closes(level: float = 100.0, n: int = 100) -> list[float]:
    return [level] * n


def _mom_ok_series(n: int = 100, start: float = 1.0, step: float = 0.01) -> list[float]:
    out = [start]
    for _ in range(n - 1):
        out.append(out[-1] * (1.0 + step))
    return out


def _build_closes(
    etf_map: dict[str, list[float]], *, index: list[float]
) -> dict[str, list[float]]:
    closes = dict(etf_map)
    closes["399300"] = index
    return closes


def test_cluster_cap_limits_two_per_group():
    ranked = [
        (0.5, "512880"),
        (0.4, "512800"),
        (0.3, "512480"),
    ]
    cluster_of = {"512880": "finance", "512800": "finance", "512480": "growth"}
    picked = apply_cluster_cap(
        ["512880", "512800", "512480"],
        ranked,
        top_n=3,
        cluster_of=cluster_of,
        max_per_cluster=2,
    )
    finance_n = sum(1 for c in picked if c in ("512880", "512800"))
    assert finance_n <= 2
    assert "512480" in picked
    assert len(picked) == 3


def test_held_ma20_exit_triggered_on_two_down_closes():
    series = [100.0] * 85 + [92.0, 88.0]
    closes = {"512880": series}
    assert _held_ma20_exit_triggered(
        closes,
        "512880",
        held_set={"512880"},
        ma_window=20,
        confirm_days=2,
        enabled=True,
    )


def test_held_ma20_exit_drops_from_targets():
    """持有侧 MA20 出场触发后，不参与 industry_targets 排序。"""
    idx = _mom_ok_series(90, step=0.002)
    good = _mom_ok_series(90, step=0.015)
    held_etf = [100.0] * 85 + [92.0, 88.0]
    closes = _build_closes(
        {"512480": good, "512880": held_etf}, index=idx
    )
    params = {
        "book_regime": {
            "industry_etfs": ["512480", "512880"],
            "industry_exit_below_ma20": True,
            "industry_exit_below_ma20_confirm_days": 2,
            "industry_cluster_cap_enabled": False,
            "top_n": 2,
            "rank_buffer": 0,
            "mom_window": 20,
            "vol_window": 20,
            "min_history": 60,
            "industry_rel_index_gate": 0.0,
            "industry_exit_confirm_days": 0,
        }
    }
    weights = industry_targets(
        closes, held=["512880"], params=params, exclude=set(), protected=set()
    )
    assert "512880" not in weights


def test_exit_confirm_grace_keeps_held_when_ranked_outside_buffer():
    """退出确认首日：held 门槛失败且排名垫不出 rank_buffer，仍应强制留在 chosen。"""
    n = 100
    mom_window = 20
    idx = [100.0] * n
    for k in range(80, n):
        idx[k] = idx[k - 1] * 1.008
    strong = [100.0] * n
    for k in range(60, n):
        strong[k] = strong[k - 1] * 1.02
    held = list(idx)
    held[-1] = held[-2] * 0.92
    closes = _build_closes({"512480": strong, "512880": held}, index=idx)
    i = end_i(closes, "512880")
    rel_gate = 0.0
    streak = _gate_fail_streak(closes, "512880", i, idx, i, mom_window, rel_gate, 2)
    assert 0 < streak < 2
    params = {
        "book_regime": {
            "industry_etfs": ["512480", "512880"],
            "industry_exit_confirm_days": 2,
            "industry_cluster_cap_enabled": False,
            "top_n": 1,
            "rank_buffer": 0,
            "mom_window": mom_window,
            "vol_window": 20,
            "min_history": 60,
            "max_weight": 1.0,
            "vol_target": 1.0,
            "industry_rel_index_gate": rel_gate,
        }
    }
    weights = industry_targets(
        closes, held=["512880"], params=params, exclude=set(), protected=set()
    )
    assert "512880" in weights


def test_cluster_cap_keeps_forced_codes_even_when_not_ranked():
    """forced（最短持有/退出宽限）优先级高于排名与 top_n，不会被选簇挤掉。"""
    ranked = [(0.5, "512480"), (0.4, "512660")]
    cluster_of = {"512480": "growth", "512660": "growth", "512880": "finance"}
    picked = apply_cluster_cap(
        ["512480", "512660", "512880"],
        ranked,
        top_n=1,
        cluster_of=cluster_of,
        max_per_cluster=2,
        forced={"512880"},
    )
    assert "512880" in picked
    assert len(picked) == 1


def test_exit_confirm_grace_survives_cluster_cap():
    """簇上限开启时，退出确认宽限期内的已持有 ETF 仍必须留在目标里。"""
    n = 100
    mom_window = 20
    idx = [100.0] * n
    for k in range(80, n):
        idx[k] = idx[k - 1] * 1.008
    strong = [100.0] * n
    for k in range(60, n):
        strong[k] = strong[k - 1] * 1.02
    held = list(idx)
    held[-1] = held[-2] * 0.92
    closes = _build_closes({"512480": strong, "512880": held}, index=idx)
    params = {
        "book_regime": {
            "industry_etfs": ["512480", "512880"],
            "industry_exit_confirm_days": 2,
            "industry_cluster_cap_enabled": True,
            "industry_cluster_max_per_group": 2,
            "top_n": 1,
            "rank_buffer": 0,
            "mom_window": mom_window,
            "vol_window": 20,
            "min_history": 60,
            "max_weight": 1.0,
            "vol_target": 1.0,
            "industry_rel_index_gate": 0.0,
        }
    }
    weights = industry_targets(
        closes, held=["512880"], params=params, exclude=set(), protected=set()
    )
    assert "512880" in weights
