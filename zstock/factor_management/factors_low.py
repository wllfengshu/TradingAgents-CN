"""
低波防御层因子模块（layer=low）

职责：从单一标的（国债/政金债/黄金/银行）的收盘序列算出低波机动仓（黄金）
趋势/价格确认这个原始值。本模块不查库、不做选哪个标的/配多少权重的决策——那些是
strategy_management.strategy_low 消费这个原始值之后才做的事。

黄金机动仓（2026-12-18，方案 A）：
  - 大方向：短均线 > 长均线（金叉之后、死叉之前），见 dual_ma_trend。
  - 出场：均线仍多头时，收盘连续 N 日（默认 2）跌破短均线 → 视为不达标。
  - 进场：死叉后需重新金叉；金叉内若曾因价格出场，需收盘连续 N 日站上短均线
    才重新达标。单日刺破短均线不 flip（N≥2 时）。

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


def _consecutive_close_vs_ma(
    series: Sequence[float],
    i: int,
    window: int,
    *,
    below: bool,
) -> int:
    """截至 i（含）连续多少日收盘在短均线下方（below=True）或站上/持平（below=False）。"""
    n = 0
    for j in range(i, -1, -1):
        ma = _sma(series, j, window)
        if ma is None:
            break
        c = float(series[j])
        if below:
            if c < ma:
                n += 1
            else:
                break
        else:
            if c >= ma:
                n += 1
            else:
                break
    return n


class LowFactors:
    """低波防御层因子：双均线趋势 + 黄金机动仓价格确认。"""

    @staticmethod
    @factor(
        FactorSpec(
            field="low_dual_ma_trend",
            name_en="low_dual_ma_trend",
            name_cn="双均线金叉死叉状态",
            definition="短均线 > 长均线（金叉之后、死叉之前）",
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
        """短均线是否站在长均线上方——经典金叉/死叉双均线状态。

        窗口配置不合法（短窗口 <=0，或长窗口 <= 短窗口）或历史不够时返回
        None（由调用方决定如何对待，通常当作不达标）。
        """
        if short_window <= 0 or trend_window <= short_window:
            return None
        if i < 0 or i >= len(series):
            return None
        ma_short = _sma(series, i, short_window)
        ma_trend = _sma(series, i, trend_window)
        if ma_short is None or ma_trend is None:
            return None
        return float(ma_short) > float(ma_trend)

    @staticmethod
    @factor(
        FactorSpec(
            field="low_gold_sleeve_ok",
            name_en="low_gold_sleeve_ok",
            name_cn="低波黄金机动仓达标",
            definition="金叉状态 + 连续N日收盘站上短均线持仓，连续N日跌破短均线出场",
            inputs=(
                "series",
                "i",
                "short_window",
                "trend_window",
                "price_confirm_days",
            ),
            outputs=("bool",),
            layer="low",
            default_polarity="positive",
            catalog=False,
        )
    )
    def gold_sleeve_ok(
        series: Sequence[float],
        i: int,
        short_window: int,
        trend_window: int,
        price_confirm_days: int = 2,
    ) -> Optional[bool]:
        """低波 30% 机动档是否配置黄金：双均线多头 + 不对称价格确认（方案 A）。

        price_confirm_days <= 0 时退化为仅 dual_ma_trend（便于对照/关停价格层）。
        """
        if short_window <= 0 or trend_window <= short_window:
            return None
        if i < 0 or i >= len(series):
            return None
        try:
            confirm = int(price_confirm_days)
        except (TypeError, ValueError):
            confirm = 2
        dm_i = LowFactors.dual_ma_trend(series, i, short_window, trend_window)
        if dm_i is None:
            return None
        if confirm <= 0:
            return bool(dm_i)
        if not dm_i:
            return False

        in_sleeve = False
        j0 = max(trend_window - 1, short_window - 1)
        for j in range(j0, i + 1):
            dm = LowFactors.dual_ma_trend(series, j, short_window, trend_window)
            if dm is None:
                continue
            if not dm:
                in_sleeve = False
                continue
            n_below = _consecutive_close_vs_ma(
                series, j, short_window, below=True
            )
            n_above = _consecutive_close_vs_ma(
                series, j, short_window, below=False
            )
            if in_sleeve:
                if n_below >= confirm:
                    in_sleeve = False
            elif n_above >= confirm:
                in_sleeve = True
        return in_sleeve
