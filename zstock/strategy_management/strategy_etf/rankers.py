"""行业 ETF 轮动的排序分算法。

`IndustryEtfStrategy.select` 只负责"门槛 → 排序 → 选谁"的主流程，排序分
具体怎么算放在这里，不同口径各自独立、互不影响：

- 默认口径用纯动量值（`EtfFactors.etf_mom`），由调用方直接取，不经过本模块。
- `combo_rank_scores` 是 2026-12-12 做样本外 IC 验证时引入的"等权排名组合分"
  （纯动量 / 风险调整动量 / 趋势稳定度三项横截面百分位取均值），只有
  `industry_rank_score="combo"` 时才启用，不改变 gate 本身。
"""

from __future__ import annotations

from typing import Dict, Mapping, Sequence

from zstock.factor_management.factors_etf import EtfFactors


def combo_rank_scores(
    closes: Mapping[str, Sequence[float]],
    codes: Sequence[str],
    *,
    mom_window: int,
    vol_window: int,
    params=None,
) -> Dict[str, float]:
    """等权排名组合分：三项因子各自横截面百分位，再取均值。

    历史不够或三项都没算出来的代码不会出现在结果里；调用方按
    `.get(code, 0.0)` 取，缺省视为 0 分（和纯动量口径下"没有动量值"一致）。
    """
    # market_book 是上层聚合模块，这里延迟导入避免 strategy_etf 包与它成环。
    from zstock.strategy_management.market_book import end_i, is_ready

    raw_vals: Dict[str, Dict[str, float]] = {}
    for code in codes:
        series = closes.get(code) or []
        i = end_i(closes, code)
        if i < 0 or not is_ready(closes, code, i, params=params):
            continue
        vals: Dict[str, float] = {}
        mom_v = EtfFactors.etf_mom(series, i, mom_window)
        if mom_v is not None:
            vals["mom"] = mom_v
        vol_adj_v = EtfFactors.etf_mom_vol_adj(series, i, mom_window, vol_window)
        if vol_adj_v is not None:
            vals["vol_adj"] = vol_adj_v
        trend_v = EtfFactors.etf_trend_consistency(series, i, mom_window)
        if trend_v is not None:
            vals["trend"] = trend_v
        if vals:
            raw_vals[code] = vals

    def _pct_rank(key: str) -> Dict[str, float]:
        items = sorted(
            ((c, v[key]) for c, v in raw_vals.items() if key in v),
            key=lambda x: x[1],
        )
        n = len(items)
        return {c: (idx + 1) / n for idx, (c, _) in enumerate(items)} if n else {}

    rank_tables = [_pct_rank("mom"), _pct_rank("vol_adj"), _pct_rank("trend")]
    out: Dict[str, float] = {}
    for code in raw_vals:
        parts = [tbl[code] for tbl in rank_tables if code in tbl]
        out[code] = sum(parts) / len(parts) if parts else 0.0
    return out
