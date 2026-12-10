"""
低波防御层因子模块（layer=low）

职责：从单一标的（国债/政金债/黄金/银行）的收盘序列算出双均线趋势确认这个
原始值。本模块不查库、不做选哪个标的/配多少权重的决策——那些是
strategy_management.strategy_low 消费这个原始值之后才做的事。

和 market_book.py 里的 _gold_sleeve_ok 故意不复用：factor_management 不依赖
strategy_management（避免反向依赖），这里是独立的最小实现。
"""

from __future__ import annotations

from typing import List, Optional, Sequence

from zstock.common.entity.factor_spec import FactorSpec, factor


def _trailing_prices(series: Sequence[float], i: int, length: int) -> Optional[List[float]]:
    """取截至 i（含）的最近 length 根收盘，缺历史或含非正值则返回 None。"""
    if i - length + 1 < 0 or i >= len(series):
        return None
    chunk = list(series[i - length + 1 : i + 1])
    if any(v is None or v <= 0 for v in chunk):
        return None
    return [float(v) for v in chunk]


def _sma(series: Sequence[float], i: int, window: int) -> Optional[float]:
    prices = _trailing_prices(series, i, window)
    if prices is None:
        return None
    return sum(prices) / float(len(prices))


class LowFactors:
    """低波防御层因子：双均线趋势确认。"""

    @staticmethod
    @factor(
        FactorSpec(
            field="low_dual_ma_trend",
            name_en="low_dual_ma_trend",
            name_cn="双均线趋势确认",
            definition="收盘 > 短均线，且短均线 > 长均线",
            inputs=("series", "i", "short_window", "trend_window"),
            outputs=("bool",),
            layer="low",
            default_polarity="positive",
            catalog=False,
        )
    )
    def dual_ma_trend(
        series: Sequence[float],
        i: int,
        short_window: int,
        trend_window: int,
    ) -> Optional[bool]:
        """收盘站上短均线，且短均线站上长均线。

        窗口配置不合法（短窗口 <=0，或长窗口 <= 短窗口）或历史不够时返回
        None（由调用方决定如何对待，通常当作不达标）。
        """
        if short_window <= 0 or trend_window <= short_window:
            return None
        if i < 0 or i >= len(series):
            return None
        px = series[i]
        ma_short = _sma(series, i, short_window)
        ma_trend = _sma(series, i, trend_window)
        if px is None or ma_short is None or ma_trend is None:
            return None
        return float(px) > float(ma_short) and float(ma_short) > float(ma_trend)
