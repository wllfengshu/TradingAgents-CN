"""行业 ETF 与股票共用 macro_risk_cap（灯闸门 × equity_scale.cap），不再跟风格叠乘。

验证：黄灯下股票把风险预算用满时，ETF 仍可按同一 cap 独立分到仓位。
"""

from __future__ import annotations

import pandas as pd
import pytest

from zstock.strategy_management.market_book import BookDecision
from test.zstock.strategy_management.test.conftest import make_offline_pipeline

EQUITY_SCALE = {"cap": 0.4}


def _four_stock_signals() -> pd.DataFrame:
    rows = [
        {
            "code": f"60000{i}",
            "signal_type": "buy",
            "final_score": 100.0 - i,
            "rank": i + 1,
            "sector_code": f"SEC{i}",
            "market_grade": "green",
        }
        for i in range(4)
    ]
    df = pd.DataFrame(rows)
    df.attrs["market_grade"] = "green"
    df.attrs["regime"] = "reversal"
    return df


@pytest.mark.asyncio
async def test_industry_room_independent_of_stock_budget_usage():
    pipe = make_offline_pipeline()

    def _step(**kwargs):
        return BookDecision(state="attack", weights=None, grade="green", detail={})

    pipe.book.step = _step  # type: ignore[method-assign]
    pipe.book.prepare_for_date = lambda td: None  # type: ignore[method-assign]

    signals = _four_stock_signals()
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

    # 绿灯：macro_risk_cap 满额；股票腿受单只 0.1 × 4 上限合计 0.4
    assert stock_weight == pytest.approx(0.4, abs=1e-6)
    # ETF 独立 industry_room 同为满额，经单只上限/同行业屏蔽后分得 0.6，
    # 与股票是否用满无关；equity_scale.cap 已于 2026-12-15 失效不再封顶
    assert etf_weight == pytest.approx(0.6, abs=1e-6)


@pytest.mark.asyncio
async def test_industry_room_no_longer_widens_when_stock_sleeve_is_empty():
    """股票当天无候选时，ETF 预算不因空仓而另开放大旁路，仍走统一公式；多余仓位给低波。"""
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
    # 无空仓放大旁路：ETF 按统一公式分得 0.8；1.38.5 起黄灯存量 ETF 再乘
    # yellow_etf_scale=0.5 → 0.4，释放的 0.4 给低波（补满 0.2 后由低波拿满 0.6）
    assert etf_weight == pytest.approx(0.4, abs=1e-6)
    assert low_vol_weight == pytest.approx(0.6, abs=1e-6)
