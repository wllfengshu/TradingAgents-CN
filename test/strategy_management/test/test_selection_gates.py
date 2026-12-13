"""selection：M4 outflow/inflow 门禁与异常值。"""

from __future__ import annotations

import pytest

from zstock.strategy_management.strategy_section.selection import (
    _passes_m4_gate,
    pick_one_force_per_sector,
    score_and_compose_final,
)


def test_outflow_uses_negative_threshold():
    # threshold=0.02 → outflow 要求 fcoop1 <= -0.02
    doc_pass = {"fcoop1_main_net_ratio": -0.05, "fcoop3_sustained_days": 3}
    doc_fail_mild = {"fcoop1_main_net_ratio": -0.01, "fcoop3_sustained_days": 3}
    doc_fail_inflow = {"fcoop1_main_net_ratio": 0.05, "fcoop3_sustained_days": 3}
    assert _passes_m4_gate(doc_pass, 0.02, "outflow", min_sustained_days=2)
    assert not _passes_m4_gate(doc_fail_mild, 0.02, "outflow", min_sustained_days=2)
    assert not _passes_m4_gate(doc_fail_inflow, 0.02, "invert", min_sustained_days=2)
    assert _passes_m4_gate(doc_fail_inflow, 0.02, "off")


def test_inflow_and_bad_values():
    good = {"fcoop1_main_net_ratio": 0.05, "fcoop3_sustained_days": 2}
    assert _passes_m4_gate(good, 0.03, "inflow", min_sustained_days=1)
    assert not _passes_m4_gate(
        {"fcoop1_main_net_ratio": "bad", "fcoop3_sustained_days": 2},
        0.01,
        "inflow",
    )
    assert not _passes_m4_gate(
        {"fcoop1_main_net_ratio": 0.05, "fcoop3_sustained_days": None},
        0.01,
        "inflow",
        min_sustained_days=1,
    )
    assert not _passes_m4_gate(
        {"fcoop1_main_net_ratio": "x", "fcoop3_sustained_days": 2},
        0.0,
        "outflow",
    )


def test_compose_final_force_raw_and_missing_active():
    cands = [
        {"code": "600000", "sector_code": "S1", "dragon_score": 80.0},
        {"code": "600001", "sector_code": "S1", "dragon_score": 60.0},
        {"code": None, "sector_code": "S1", "dragon_score": 10.0},
    ]
    force_raw = [
        {
            "code": "600000",
            "fcoop1_main_net_ratio": 0.05,
            "fcoop3_sustained_days": 3,
            "fcoop1_main_net_ratio": 0.05,
        },
        {
            "code": "600001",
            "fcoop1_main_net_ratio": -0.01,
            "fcoop3_sustained_days": 1,
        },
    ]
    # duplicate key in first dict is fine; ensure field present
    force_raw[0]["fcoop1_main_net_ratio"] = 0.05
    ranked = score_and_compose_final(
        candidates=cands,
        top_sectors=[("S1", 1.0)],
        m5_weights={"sector": 0.4, "dragon": 0.35, "cooperative": 0.25},
        style_info={"regime": "momentum"},
        active_factors=None,  # 合力分退化 50
        force_raw=force_raw,
        m4_threshold=0.0,
        gate_mode="inflow",
        min_sustained_days=0,
    )
    assert len(ranked) == 1  # 600001 fails inflow if threshold>ratio? -0.01 < 0 with gate?
    # threshold 0.0: -0.01 < 0 fails inflow
    assert ranked[0]["code"] == "600000"
    assert ranked[0]["force_composite_score"] == pytest.approx(50.0)


def test_one_force_name_per_sector_skips_a_sector_that_failed_the_gate():
    rows = [
        {"code": "600001", "sector_code": "A", "force_passed": True, "force_composite_score": 80, "final_score": 90},
        {"code": "600002", "sector_code": "A", "force_passed": True, "force_composite_score": 60, "final_score": 10},
        {"code": "600003", "sector_code": "B", "force_passed": False, "force_composite_score": 90, "final_score": 99},
        {"code": "600004", "sector_code": "C", "force_passed": True, "force_composite_score": 70, "final_score": 85},
    ]
    picked = pick_one_force_per_sector(rows, ["A", "B", "C"])
    assert [row["code"] for row in picked] == ["600001", "600004"]


def test_one_force_name_per_sector_orders_by_final_score_not_sector_rank():
    """2026-12-12 回归：修复前这里按 sector_order（板块名次）排序，不是按
    final_score。板块 Z 在 sector_order 里排最后（M2 名次最差），但它选出的
    这只股票 final_score 最高，修复后必须排在第一位，不能因为板块名次靠后
    就把它排到后面——下游 rank_to_signals_df 的 rank 赋值依赖这个顺序。"""
    rows = [
        {"code": "A1", "sector_code": "X", "force_passed": True, "force_composite_score": 50, "final_score": 20},
        {"code": "B1", "sector_code": "Y", "force_passed": True, "force_composite_score": 50, "final_score": 50},
        {"code": "Z1", "sector_code": "Z", "force_passed": True, "force_composite_score": 50, "final_score": 95},
    ]
    # sector_order 按 M2 板块名次排列：X 第一名，Y 第二名，Z 最后一名
    picked = pick_one_force_per_sector(rows, ["X", "Y", "Z"])
    assert [row["code"] for row in picked] == ["Z1", "B1", "A1"]


def test_one_force_name_per_sector_filters_sector_outside_order():
    """没有出现在 sector_order 里的板块（理论上不该发生，但做防御性过滤）
    不会被选中，即便它的 final_score 更高。"""
    rows = [
        {"code": "A1", "sector_code": "X", "force_passed": True, "force_composite_score": 50, "final_score": 20},
        {"code": "W1", "sector_code": "W", "force_passed": True, "force_composite_score": 50, "final_score": 999},
    ]
    picked = pick_one_force_per_sector(rows, ["X"])
    assert [row["code"] for row in picked] == ["A1"]
