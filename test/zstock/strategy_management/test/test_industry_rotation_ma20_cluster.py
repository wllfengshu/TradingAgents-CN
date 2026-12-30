"""行业 ETF：退出确认宽限。"""

from __future__ import annotations

from zstock.strategy_management.market_book import end_i
from zstock.strategy_management.strategy_etf.rotation import (
    _mom_fail_streak,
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
    held[-1] = 99.0  # 最后一天大跌，20 日动量刚转负
    closes = _build_closes({"512480": strong, "512880": held}, index=idx)
    i = end_i(closes, "512880")
    rel_gate = 0.0
    streak = _mom_fail_streak(held, i, mom_window, 2)
    assert 0 < streak < 2
    params = {
        "book_regime": {
            "industry_etfs": ["512480", "512880"],
            "industry_exit_confirm_days": 2,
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
        closes, held=["512880"], params=params, exclude=set()
    )
    assert "512880" in weights


def test_held_etf_stays_while_its_own_momentum_is_positive():
    """买入严、卖出松：跑输指数的 ETF 不能新买，但已经持有就留着；动量转负才卖。"""
    index = _mom_ok_series(step=0.01)
    slow = [p * (1.001 if k % 2 else 0.999) for k, p in enumerate(_mom_ok_series(step=0.004))]
    params = {
        "book_regime": {"industry_exit_confirm_days": 1, "industry_rel_index_gate": 0.01}
    }
    closes = _build_closes({"512880": slow}, index=index)
    assert industry_targets(closes, held=[], params=params) == {}
    assert "512880" in industry_targets(closes, held=["512880"], params=params)
    falling = slow[:-1] + [slow[-21] * 0.99]
    closes = _build_closes({"512880": falling}, index=index)
    assert industry_targets(closes, held=["512880"], params=params) == {}
