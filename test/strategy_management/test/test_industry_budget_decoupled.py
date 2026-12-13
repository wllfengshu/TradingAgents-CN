"""2026-12-10：行业ETF预算从"股票剩多少拿多少"改成"灯×风格独立算一次"。

验证：黄灯+反转风格下，股票把自己的预算(equity_budget)用满时，ETF 仍然能
拿到它自己独立算出的预算，不会被压到 0——这正是 2026-07-22~07-31 实测到的
问题场景（见 pipeline.py::_targets_by_light 的改动注释）。
"""

from __future__ import annotations

import pandas as pd
import pytest

from zstock.strategy_management.market_book import BookDecision
from test.strategy_management.test.conftest import make_offline_pipeline

EQUITY_SCALE = {
    "light": {"green": 1.0, "yellow": 0.5, "red": 0.0},
    "style": {"momentum": 1.0, "neutral": 0.7, "reversal": 0.4},
    "cap": 0.4,
}


def _four_stock_signals() -> pd.DataFrame:
    rows = [
        {
            "code": f"60000{i}",
            "signal_type": "buy",
            "final_score": 100.0 - i,
            "rank": i + 1,
            "sector_code": f"SEC{i}",
            "market_grade": "yellow",
        }
        for i in range(4)
    ]
    df = pd.DataFrame(rows)
    df.attrs["market_grade"] = "yellow"
    df.attrs["regime"] = "reversal"
    return df


@pytest.mark.asyncio
async def test_industry_room_independent_of_stock_budget_usage():
    pipe = make_offline_pipeline()

    def _step(**kwargs):
        return BookDecision(state="neutral", weights=None, grade="yellow", detail={})

    pipe.book.step = _step  # type: ignore[method-assign]
    pipe.book.prepare_for_date = lambda td: None  # type: ignore[method-assign]

    signals = _four_stock_signals()
    # 候选权重故意给得很大（每只 30%），验证即使候选本身"够多"，ETF 最终
    # 拿到的权重由 industry_room 这个独立预算决定，不会因为股票把自己的
    # 预算用满就被挤成 0。
    industry_candidates = {"159928": 0.3, "512010": 0.3, "515220": 0.3, "561170": 0.3}

    out = await pipe.execute_full_pipeline(
        trade_date="2024-01-02",
        precomputed_signals=signals,
        current_positions=None,
        total_capital=1e7,
        config={
            "book_regime": {
                "enabled": True,
                "equity_scale": EQUITY_SCALE,
                "industry_budget_cap": None,
            },
            "final_score": {"top_k": 4, "entry_confirm_days": 1},
            "portfolio": {"max_weight_per_stock": 0.1},
            "portfolio_optimization": {"max_weight_per_stock": 0.1},
        },
        industry_weights=industry_candidates,
        low_vol_weights={"511260": 1.0},
    )
    assert out["status"] == "success"

    holdings = out["results"]["final_holdings"]
    stock_codes = {f"60000{i}" for i in range(4)}
    etf_codes = {"159928", "512010", "515220", "561170"}

    stock_weight = float(
        holdings.loc[holdings["code"].astype(str).isin(stock_codes), "weight"].sum()
    )
    etf_weight = float(
        holdings.loc[holdings["code"].astype(str).isin(etf_codes), "weight"].sum()
    )

    # 股票按 equity_budget('yellow','reversal')=0.2 被压满
    assert stock_weight == pytest.approx(0.2, abs=1e-6)
    # 修复前：industry_room = max(0, 0.2 - 0.2) = 0，ETF 分到 0。
    # 修复后：ETF 独立算出同样的 0.2 预算，不受股票用掉多少影响。
    assert etf_weight == pytest.approx(0.2, abs=1e-6)


@pytest.mark.asyncio
async def test_industry_room_no_longer_widens_when_stock_sleeve_is_empty():
    """2026-12-13：删除了"股票 sleeve 当天空仓就把 ETF 预算放宽到
    industry_empty_stock_cap（0.8）"这条旁路。现在不管股票 sleeve 选出
    候选没有，ETF 预算永远只从 equity_budget(灯,风格) 这一个公式算出——
    这里股票候选为空，ETF 预算应该还是 0.2（和上面那条测试的正常路径
    完全一样的值），不会跳到 0.8。多出来的仓位（1-0.2-0.2=0.6）落给低波。
    """
    pipe = make_offline_pipeline()

    def _step(**kwargs):
        return BookDecision(state="neutral", weights=None, grade="yellow", detail={})

    pipe.book.step = _step  # type: ignore[method-assign]
    pipe.book.prepare_for_date = lambda td: None  # type: ignore[method-assign]

    empty_signals = pd.DataFrame(columns=["code", "signal_type", "final_score", "rank", "sector_code"])
    empty_signals.attrs["market_grade"] = "yellow"
    empty_signals.attrs["regime"] = "reversal"

    industry_candidates = {"159928": 0.3, "512010": 0.3, "515220": 0.3, "561170": 0.3}

    out = await pipe.execute_full_pipeline(
        trade_date="2024-01-02",
        precomputed_signals=empty_signals,
        current_positions=None,
        total_capital=1e7,
        config={
            "book_regime": {
                "enabled": True,
                "equity_scale": EQUITY_SCALE,
                "industry_budget_cap": None,
            },
            "final_score": {"top_k": 4, "entry_confirm_days": 1},
            "portfolio": {"max_weight_per_stock": 0.1},
        },
        industry_weights=industry_candidates,
        low_vol_weights={"511260": 1.0},
    )
    assert out["status"] == "success"

    holdings = out["results"]["final_holdings"]
    etf_codes = {"159928", "512010", "515220", "561170"}
    etf_weight = float(
        holdings.loc[holdings["code"].astype(str).isin(etf_codes), "weight"].sum()
    )
    low_vol_weight = float(
        holdings.loc[holdings["code"].astype(str) == "511260", "weight"].sum()
    )
    assert etf_weight == pytest.approx(0.2, abs=1e-6)
    assert low_vol_weight == pytest.approx(0.8, abs=1e-6)
