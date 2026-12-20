from zstock.strategy_management.sleeve_combine import (
    RISK_GATE_CLOSED,
    RISK_GATE_OPEN,
    RISK_GATE_REDUCE_ONLY,
    RISK_GATE_STOCK_NO_NEW,
    combine_grade_for_gate,
    equity_budget,
    macro_risk_cap,
    resolve_risk_gate,
    risk_gate_display_grade,
)


def test_resolve_risk_gate_matrix():
    assert resolve_risk_gate("red") == RISK_GATE_CLOSED
    assert resolve_risk_gate("yellow") == RISK_GATE_STOCK_NO_NEW
    assert resolve_risk_gate("green") == RISK_GATE_OPEN
    # 风格不再参与闸门
    assert resolve_risk_gate("green", "reversal") == RISK_GATE_OPEN


def test_display_and_combine_grade():
    assert risk_gate_display_grade(RISK_GATE_CLOSED) == "red"
    assert risk_gate_display_grade(RISK_GATE_REDUCE_ONLY) == "yellow"
    assert risk_gate_display_grade(RISK_GATE_STOCK_NO_NEW) == "yellow"
    assert risk_gate_display_grade(RISK_GATE_OPEN) == "green"
    assert combine_grade_for_gate(RISK_GATE_CLOSED) == "red"
    assert combine_grade_for_gate(RISK_GATE_OPEN) == "green"
    assert combine_grade_for_gate(RISK_GATE_STOCK_NO_NEW) == "green"


def test_macro_risk_cap():
    assert macro_risk_cap(RISK_GATE_CLOSED, {"cap": 0.4}) == 0.0
    assert macro_risk_cap(RISK_GATE_OPEN, {"cap": 0.4}) == 1.0
    assert macro_risk_cap(RISK_GATE_STOCK_NO_NEW, {"cap": 0.35}) == 1.0
    assert equity_budget("green", "momentum", {"cap": 0.35}) == 1.0
    assert equity_budget("yellow", "reversal", {"cap": 0.35}) == 1.0
    assert equity_budget("red", "momentum", {"cap": 0.35}) == 0.0
