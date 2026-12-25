"""
行业 ETF 轮动因子模块（layer=etf）

职责：从 ETF 自身的收盘序列算出动量、相对强度、波动、均线位置这几个原始值。
本模块不查库、不做排名/缓冲/加权等选择决策——那些是 strategy_management.strategy_etf
消费这些原始值之后才做的事。

和 market_book.py 里同名的 trailing_ret/annual_vol 故意不复用：factor_management
不依赖 strategy_management（避免反向依赖），这里是各自独立的最小实现。
"""

from __future__ import annotations

import math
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


class EtfFactors:
    """ETF 轮动层因子：动量、相对强度、年化波动、均线位置。"""

    @staticmethod
    @factor(
        FactorSpec(
            field="etf_mom",
            name_en="etf_mom",
            name_cn="ETF动量",
            definition="收盘 / N日前收盘 − 1",
            inputs=("series", "i", "window"),
            outputs=("float",),
            layer="etf",
            default_polarity="positive",
            catalog=False,
        )
    )
    def etf_mom(series: Sequence[float], i: int, window: int) -> Optional[float]:
        """N 日收益率。窗口不够或端点非正时返回 None。"""
        if i < window or i >= len(series):
            return None
        base = float(series[i - window])
        last = float(series[i])
        if base <= 0 or last <= 0:
            return None
        return last / base - 1.0

    @staticmethod
    @factor(
        FactorSpec(
            field="etf_rel_strength",
            name_en="etf_rel_strength",
            name_cn="ETF相对指数强度",
            definition="ETF同窗口N日收益 − 指数同窗口N日收益",
            inputs=("etf_series", "index_series", "etf_i", "index_i", "window"),
            outputs=("float",),
            layer="etf",
            default_polarity="positive",
            catalog=False,
        )
    )
    def etf_rel_strength(
        etf_series: Sequence[float],
        index_series: Sequence[float],
        etf_i: int,
        index_i: int,
        window: int,
    ) -> Optional[float]:
        """ETF 动量减指数动量。任一端算不出就返回 None（不能悄悄当作达标）。"""
        etf_ret = EtfFactors.etf_mom(etf_series, etf_i, window)
        index_ret = EtfFactors.etf_mom(index_series, index_i, window)
        if etf_ret is None or index_ret is None:
            return None
        return etf_ret - index_ret

    @staticmethod
    @factor(
        FactorSpec(
            field="etf_vol",
            name_en="etf_vol",
            name_cn="ETF年化波动",
            definition="近N日日收益样本标准差 × √252",
            inputs=("series", "i", "window"),
            outputs=("float",),
            layer="etf",
            default_polarity="negative",
            catalog=False,
        )
    )
    def etf_vol(series: Sequence[float], i: int, window: int) -> Optional[float]:
        """近 window 日收益的年化波动。历史不够或全程无波动时返回 None。"""
        prices = _trailing_prices(series, i, window + 1)
        if prices is None:
            return None
        rets = [prices[k] / prices[k - 1] - 1.0 for k in range(1, len(prices))]
        n = len(rets)
        if n < 2:
            return None
        mean = sum(rets) / float(n)
        var = sum((r - mean) ** 2 for r in rets) / (n - 1)
        return math.sqrt(var) * math.sqrt(252.0)

    @staticmethod
    @factor(
        FactorSpec(
            field="etf_above_ma",
            name_en="etf_above_ma",
            name_cn="ETF是否站上均线",
            definition="收盘 ≥ N日均线",
            inputs=("series", "i", "ma_window"),
            outputs=("bool",),
            layer="etf",
            default_polarity="positive",
            catalog=False,
        )
    )
    def etf_above_ma(series: Sequence[float], i: int, ma_window: int) -> Optional[bool]:
        """收盘是否不低于 ma_window 日均线（含相等）。历史不够时返回 None（由调用方决定如何对待）。"""
        prices = _trailing_prices(series, i, ma_window)
        if prices is None:
            return None
        ma = sum(prices) / float(len(prices))
        px = float(series[i])
        return px >= ma

    @staticmethod
    @factor(
        FactorSpec(
            field="etf_mom_vol_adj",
            name_en="etf_mom_vol_adj",
            name_cn="ETF风险调整动量",
            definition="etf_mom / etf_vol（类似滚动 Sharpe，抑制高波动堆出来的虚高动量）",
            inputs=("series", "i", "mom_window", "vol_window"),
            outputs=("float",),
            layer="etf",
            default_polarity="positive",
            catalog=False,
        )
    )
    def etf_mom_vol_adj(
        series: Sequence[float], i: int, mom_window: int, vol_window: int
    ) -> Optional[float]:
        """风险调整动量。2026-12-12 样本外 IC 检验（见
        zstock/factor_management/script/research_etf_rotation_ic.py）：单独看
        这个因子在 2023/2024/2026 三年比纯动量 etf_mom 的 IC 更不负，不是
        凡事都更好，是"同样会跌但跌得更少"。"""
        mom = EtfFactors.etf_mom(series, i, mom_window)
        vol = EtfFactors.etf_vol(series, i, vol_window)
        if mom is None or vol is None or vol <= 1e-6:
            return None
        return mom / vol

    @staticmethod
    @factor(
        FactorSpec(
            field="etf_trend_consistency",
            name_en="etf_trend_consistency",
            name_cn="ETF趋势稳定度",
            definition="窗口内上涨天数占比，过滤靠少数几天跳空堆出来的动量",
            inputs=("series", "i", "window"),
            outputs=("float",),
            layer="etf",
            default_polarity="positive",
            catalog=False,
        )
    )
    def etf_trend_consistency(series: Sequence[float], i: int, window: int) -> Optional[float]:
        prices = _trailing_prices(series, i, window + 1)
        if prices is None:
            return None
        ups = sum(1 for k in range(1, len(prices)) if prices[k] > prices[k - 1])
        return ups / float(window)

    @staticmethod
    @factor(
        FactorSpec(
            field="etf_mom_skip",
            name_en="etf_mom_skip",
            name_cn="ETF跳过期动量",
            definition="close[i-skip] / close[i-skip-formation] - 1（经典 Jegadeesh-"
            "Titman 跳过期动量，跳过最近 skip 天规避短期反转污染）",
            inputs=("series", "i", "formation", "skip"),
            outputs=("float",),
            layer="etf",
            default_polarity="positive",
            catalog=False,
        )
    )
    def etf_mom_skip(
        series: Sequence[float], i: int, formation: int, skip: int
    ) -> Optional[float]:
        """跳过期动量。2026-12-12 样本外 IC 检验：formation=60/skip=5 和
        formation=120/skip=10 两组参数在 2023/2024/2026 三年的 IC 都**比纯
        动量 etf_mom 更负**（2024 年甚至恶化到 -0.18），是负面结果，
        不建议作为排序分使用——注册成因子只是为了让它在因子目录/测评体系里
        留痕，不代表推荐采用。"""
        if i - skip - formation < 0 or i - skip < 0 or i >= len(series):
            return None
        base = series[i - skip - formation]
        last = series[i - skip]
        if base is None or last is None or base <= 0 or last <= 0:
            return None
        return last / base - 1.0

    @staticmethod
    @factor(
        FactorSpec(
            field="etf_mom_skip1w",
            name_en="etf_mom_skip1w",
            name_cn="ETF跳周动量",
            definition="close[i-5] / close[i-5-window] − 1（N 日动量整体前移 5 个交易日，"
            "跳过最近一周，规避短期反转污染）",
            inputs=("series", "i", "window"),
            outputs=("float",),
            layer="etf",
            default_polarity="positive",
            catalog=False,
        )
    )
    def etf_mom_skip1w(
        series: Sequence[float], i: int, window: int, skip: int = 5
    ) -> Optional[float]:
        """跳过最近 skip 个交易日的 N 日动量（默认 skip=5，即跳过最近一周）。

        2026-12-24：2024 ETF 腿根因诊断显示，2024 新入选标的入场前 20 日涨幅
        均值 +9.27%（2025 +5.42%、2026 +6.10%）、入场后 1/3/5/10 日全负；把
        20 日动量拆成「前段 t-20→t-5」与「最近 5 日 t-5→t」后，最近 5 日与未来
        收益的符号三年翻转（不能作连续因子），前段系数三年为正。本因子是经典
        skip-week momentum 的日频版：保留完整 N 日窗口，只整体前移 skip 天，
        把最近一周排除在排序分之外（默认 t-25→t-5）。

        与 etf_mom_skip（formation=60/120 的长周期跳过版）同族但窗口不同，专门
        给行业 ETF 20 日轮动排序使用；只改变排序分，不改变 gate。

        2026-12-24 回测结论（2024-01-02~2026-12-22，720 交易日，_run_one 临时
        实验 v1_mom_skip）：年化 20.27%/最大回撤 -14.37%，对照基线 20.71%/
        -14.49%；分年 2024 +2.20%（ETF 腿 -5.73%）、2025 +26.50%、2026
        +31.06%，三年全面略差于基线（+2.44%/-5.51%、+26.67%、+31.94%）。
        排序分不采用，配置已回滚 momentum；因子定义保留仅作留痕（与 etf_mom_skip
        同例），不代表推荐使用。
        """
        if window <= 0 or skip < 0 or i < 0 or i >= len(series):
            return None
        j = i - skip
        base_i = j - window
        if base_i < 0:
            return None
        base = series[base_i]
        last = series[j]
        if base is None or last is None or base <= 0 or last <= 0:
            return None
        return float(last) / float(base) - 1.0
