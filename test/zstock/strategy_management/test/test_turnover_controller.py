"""换手控制：buffer / 最短持有 / 成本。持仓代码与分数来自真实截面。"""

import numpy as np
import pandas as pd
import pytest

from zstock.strategy_management.strategy_section.turnover_controller import TurnoverController


def _optimize(signals, strategy_params, max_holdings=5):
    """按分数从高到低取前 n 只，按分数比例分配权重，单票不超过 cap。

    只是本文件测试用来构造一份真实的加权持仓，不是在测算法本身——
    PortfolioOptimizer 已删除（从未被 pipeline.py 消费，真正的仓位分配在
    sleeve_combine.py），这里保留等价的最小实现。
    """
    cap = float(strategy_params["portfolio"]["max_weight_per_stock"])
    df = signals.copy()
    if "final_score" not in df.columns:
        df["final_score"] = 0.0
    df = df.sort_values("final_score", ascending=False).reset_index(drop=True)
    n = min(len(df), max_holdings)
    df = df.head(n).copy()
    scores = df["final_score"].astype(float).values
    shifted = scores - scores.min() + 1e-6
    w = shifted / shifted.sum()
    for _ in range(10):
        over = w > cap + 1e-12
        if not over.any():
            break
        excess = (w[over] - cap).sum()
        w[over] = cap
        under = ~over
        if not under.any() or w[under].sum() <= 0:
            break
        w[under] = w[under] + excess * (w[under] / w[under].sum())
    w = np.clip(w, 0.0, cap)
    df["weight"] = w
    df = df[df["weight"] > 1e-6].copy()
    w = df["weight"].values
    n_eff = len(df)
    target_sum = min(1.0, n_eff * cap)
    wsum = float(w.sum())
    if wsum > 1e-9 and wsum < target_sum - 1e-9:
        w = w / wsum * target_sum
        df["weight"] = w
    if float(w.sum()) > 1.0 + 1e-9:
        df["weight"] = w / w.sum()
    return df[["code", "final_score", "weight"]].rename(columns={"final_score": "score"})


def test_trading_days_between():
    assert TurnoverController._trading_days_between("2024-01-02", "2024-01-05") == 3
    assert TurnoverController._trading_days_between("bad", "2024-01-05") == 0


def test_first_entry_adopts_new(real_signals, strategy_params):
    tov = strategy_params["turnover_control"]
    ctrl = TurnoverController(
        buffer_threshold=float(tov["buffer_threshold"]),
        min_hold_days=int(tov["min_hold_days"]),
    )
    new_h = _optimize(real_signals, strategy_params)
    out = ctrl.apply_buffer_mechanism(new_h, current_holdings=None)
    assert set(out["code"]) == set(new_h["code"])
    assert float(out["weight"].sum()) <= 1.0 + 1e-9


def test_buffer_rejects_weak_newcomer(signals_bundle, strategy_params):
    jan2 = signals_bundle["days"]["2024-01-02"]
    jan3 = signals_bundle["days"]["2024-01-03"]
    from test.zstock.strategy_management.test.conftest import signals_from_payload

    cur_sig = signals_from_payload(jan2)
    new_sig = signals_from_payload(jan3)
    cap = float(strategy_params["portfolio"]["max_weight_per_stock"])
    current = _optimize(cur_sig, strategy_params)
    target = _optimize(new_sig, strategy_params)
    current = current.copy()
    current["score"] = current["code"].map(cur_sig.set_index("code")["final_score"])
    target = target.copy()
    target["score"] = target["code"].map(new_sig.set_index("code")["final_score"])

    ctrl = TurnoverController(buffer_threshold=0.25, min_hold_days=3)
    out = ctrl.apply_buffer_mechanism(target, current, trade_date="2024-01-03")
    min_cur = float(current["score"].min())
    threshold = min_cur * 1.25
    added = set(out["code"]) - set(current["code"])
    for code in added:
        assert float(target.set_index("code").loc[code, "score"]) >= threshold


def test_min_hold_protects_and_force_exit_overrides(real_signals, strategy_params):
    ctrl = TurnoverController(buffer_threshold=0.25, min_hold_days=3)
    current = _optimize(real_signals, strategy_params).copy()
    current["score"] = current["code"].map(real_signals.set_index("code")["final_score"])
    current["entry_date"] = "2024-01-02"
    # 全新目标：一只当日未持有的真实票（2024-01-03 的 600812）
    new = pd.DataFrame([{"code": "600812", "weight": 0.2, "score": 86.55822569772339}])
    protected = ctrl.apply_buffer_mechanism(
        new, current, trade_date="2024-01-03", min_hold_days=3
    )
    assert set(current["code"]).issubset(set(protected["code"]))

    forced = ctrl.apply_buffer_mechanism(
        new,
        current,
        trade_date="2024-01-03",
        min_hold_days=3,
        force_exit_codes=set(current["code"].astype(str)),
    )
    assert set(current["code"]).isdisjoint(set(forced["code"]))


def test_empty_new_keeps_protected(real_signals, strategy_params):
    ctrl = TurnoverController(buffer_threshold=0.25, min_hold_days=3)
    current = _optimize(real_signals, strategy_params).copy()
    current["entry_date"] = "2024-01-02"
    out = ctrl.apply_buffer_mechanism(
        pd.DataFrame(), current, trade_date="2024-01-03", min_hold_days=3
    )
    assert not out.empty
    assert set(out["code"]) == set(current["code"])


def test_normalize_only_downscales():
    ctrl = TurnoverController()
    df = pd.DataFrame([{"code": "601107", "weight": 0.7}, {"code": "000060", "weight": 0.5}])
    out = ctrl._normalize(df)
    assert abs(float(out["weight"].sum()) - 1.0) < 1e-9
    under = pd.DataFrame([{"code": "601107", "weight": 0.2}])
    assert float(ctrl._normalize(under)["weight"].sum()) == 0.2


def test_estimate_costs_and_positions(real_signals, strategy_params):
    ctrl = TurnoverController(fee_rate=0.0015, stamp_tax=0.0005)
    new_h = _optimize(real_signals, strategy_params)
    costs = ctrl.estimate_trading_costs(None, new_h, total_capital=1e7)
    buy_w = float(new_h["weight"].astype(float).sum())
    assert costs["turnover"] == pytest.approx(0.5 * buy_w, abs=1e-9)
    # 从空仓买入：只有买入腿，不含印花税
    assert costs["cost_pct"] == pytest.approx(buy_w * 0.0015, abs=1e-12)
    # 清仓：卖出腿含印花税
    flat = pd.DataFrame(columns=["code", "weight"])
    sell_costs = ctrl.estimate_trading_costs(new_h, flat, total_capital=1e7)
    assert sell_costs["cost_pct"] == pytest.approx(buy_w * (0.0015 + 0.0005), abs=1e-12)


def test_fee_free_bond_and_gold_zero_cost():
    """债/金免佣是账务事实（固定常量 FEE_FREE_CODES）：2026-12-26 起策略配置
    不再暴露 fee_free_codes 键，但成本模型内部仍对国债/政金债/黄金免佣。"""
    ctrl = TurnoverController(fee_rate=0.0015, stamp_tax=0.0005)
    bond = pd.DataFrame([{"code": "511260", "weight": 1.0}])
    gold = pd.DataFrame([{"code": "518880", "weight": 0.3}, {"code": "511520", "weight": 0.7}])
    assert ctrl.estimate_trading_costs(None, bond, 1e7)["cost_pct"] == 0.0
    assert ctrl.estimate_trading_costs(bond, gold, 1e7)["cost_pct"] == 0.0
    stock = pd.DataFrame([{"code": "600000", "weight": 1.0}])
    mixed = pd.DataFrame(
        [{"code": "511260", "weight": 0.5}, {"code": "600000", "weight": 0.5}]
    )
    # 仅股票腿收费：买入 0.5 * fee
    c = ctrl.estimate_trading_costs(bond, mixed, 1e7)
    assert c["cost_pct"] == pytest.approx(0.5 * 0.0015, abs=1e-12)
    assert ctrl.estimate_trading_costs(stock, bond, 1e7)["cost_pct"] == pytest.approx(
        1.0 * (0.0015 + 0.0005), abs=1e-12
    )


def test_sleeve_breakdown_sums_to_total():
    """2026-12-12 新增：sleeve_breakdown 把同一笔总量拆到三类，三类之和要等于
    对应的总量字段，不能是另算了一份、和总量脱节的数字。"""
    ctrl = TurnoverController(fee_rate=0.0015, stamp_tax=0.0005)
    cur = pd.DataFrame(
        [
            {"code": "600000", "weight": 0.1},   # 股票，全卖
            {"code": "511260", "weight": 0.3},   # 国债，不动
            {"code": "512010", "weight": 0.1},   # 行业ETF，加仓
        ]
    )
    new = pd.DataFrame(
        [
            {"code": "511260", "weight": 0.3},
            {"code": "512010", "weight": 0.2},
            {"code": "000001", "weight": 0.1},   # 股票，新买
        ]
    )
    result = ctrl.estimate_trading_costs(cur, new, total_capital=1e7)
    breakdown = result["sleeve_breakdown"]
    assert set(breakdown) == {"stock", "industry_etf", "low_vol_or_bond_or_gold"}
    assert sum(v["turnover"] for v in breakdown.values()) == pytest.approx(
        result["turnover"], abs=1e-12
    )
    assert sum(v["cost_pct"] for v in breakdown.values()) == pytest.approx(
        result["cost_pct"], abs=1e-12
    )
    # 股票腿：卖 600000（印花税）+ 买 000001（无印花税）
    assert breakdown["stock"]["cost_pct"] == pytest.approx(
        0.1 * (0.0015 + 0.0005) + 0.1 * 0.0015, abs=1e-12
    )
    # 行业 ETF 加仓 0.1：只收佣金，不收印花税
    assert breakdown["industry_etf"]["cost_pct"] == pytest.approx(0.1 * 0.0015, abs=1e-12)
    # 国债没动：换手和成本都是 0
    assert breakdown["low_vol_or_bond_or_gold"]["turnover"] == 0.0
    assert breakdown["low_vol_or_bond_or_gold"]["cost_pct"] == 0.0


def test_sleeve_breakdown_fee_free_codes_zero_cost():
    """低波 sleeve 里真正免佣免税的标的（国债/黄金，不含银行 ETF——512800
    走正常 ETF 佣金，不在 FEE_FREE_CODES 里），sleeve_breakdown 这一档成本
    恒为 0，即便换手不为 0（买卖都发生了，只是不收费）。"""
    ctrl = TurnoverController(fee_rate=0.0015, stamp_tax=0.0005)
    cur = pd.DataFrame([{"code": "511260", "weight": 0.5}, {"code": "518880", "weight": 0.5}])
    new = pd.DataFrame([{"code": "511090", "weight": 0.5}, {"code": "511260", "weight": 0.5}])
    result = ctrl.estimate_trading_costs(cur, new, total_capital=1e7)
    breakdown = result["sleeve_breakdown"]
    assert breakdown["low_vol_or_bond_or_gold"]["turnover"] > 0.0
    assert breakdown["low_vol_or_bond_or_gold"]["cost_pct"] == 0.0
    assert result["cost_pct"] == 0.0


def test_etf_fee_rate_defaults_to_fee_rate_when_not_given():
    """2026-12-12 新增：没有显式传 etf_fee_rate 时，落回和股票同一个 fee_rate
    ——保持老调用方（没升级传参的脚本/单测）行为不变。"""
    ctrl = TurnoverController(fee_rate=0.0015, stamp_tax=0.0005)
    assert ctrl.etf_fee_rate == pytest.approx(0.0015)


def test_etf_fee_rate_independent_from_stock_fee_rate():
    """股票和 ETF 分别用各自的佣金率，不是同一个数——用真实场景的费率
    （股票万0.85、ETF万0.5）验证两者确实互不影响。"""
    ctrl = TurnoverController(fee_rate=0.000085, etf_fee_rate=0.00005, stamp_tax=0.0005)
    stock = pd.DataFrame([{"code": "600000", "weight": 1.0}])
    etf = pd.DataFrame([{"code": "512010", "weight": 1.0}])  # 医药ETF，行业轮动池成员
    flat = pd.DataFrame(columns=["code", "weight"])

    stock_cost = ctrl.estimate_trading_costs(flat, stock, total_capital=1e7)
    etf_cost = ctrl.estimate_trading_costs(flat, etf, total_capital=1e7)

    # 股票买入只收股票佣金（0.000085），不是 ETF 的 0.00005
    assert stock_cost["cost_pct"] == pytest.approx(0.000085, abs=1e-12)
    # ETF 买入只收 ETF 佣金（0.00005），不是股票的 0.000085
    assert etf_cost["cost_pct"] == pytest.approx(0.00005, abs=1e-12)
    # 两者不相等，证明确实是两个独立的费率在起作用，不是同一个数
    assert stock_cost["cost_pct"] != pytest.approx(etf_cost["cost_pct"])

    # 卖出腿：股票多收印花税，ETF 不收
    stock_sell = ctrl.estimate_trading_costs(stock, flat, total_capital=1e7)
    etf_sell = ctrl.estimate_trading_costs(etf, flat, total_capital=1e7)
    assert stock_sell["cost_pct"] == pytest.approx(0.000085 + 0.0005, abs=1e-12)
    assert etf_sell["cost_pct"] == pytest.approx(0.00005, abs=1e-12)
