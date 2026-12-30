"""市场情绪：红 / 黄 / 绿。

灯只看沪深300收盘相对 120 日均线的距离（trend_gap）：
gap > 0 绿、gap <= -3% 红、其余黄。只看当日距离，没有确认天数，也不记忆前一日灯色。

旧灯曾用五个因子加权，不再参与打灯：20 日均线斜率 30%、布林位置 25%、
量能 20%、5 日动量 15%、波动 10%，70 分以上绿、40 分以上黄、否则红。
它跟的是已经走完的大约 20 日，红灯常常亮在跌完之后。
2025–2026 旧灯与现在这盏灯的对照图：
zstock/strategy_management/script/output/hs300_lights_compare.png
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Sequence

import numpy as np
import pandas as pd

from zstock.common.config.strategy_config import (
    get_market_factors_config,
)

logger = logging.getLogger(__name__)


def _band(params: Optional[Dict[str, Any]]) -> tuple[float, float]:
    """返回 (绿灯进入线, 红灯进入线)。绿灯进入线可以比红灯更靠近均线。"""
    mc = get_market_factors_config(params)
    red = float(mc["trend_band"])
    if red <= 0:
        red = 0.03
    green = mc.get("trend_band_green")
    green = red if green is None else float(green)
    if green < 0:
        green = 0.0
    return green, red


def _instant_grade(gap: float, green_band: float, red_band: float) -> str:
    if gap > green_band:
        return "green"
    if gap <= -red_band:
        return "red"
    return "yellow"



def _light_result(
    gap: float,
    grade: str,
    detail: Dict[str, Any],
    *,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    green_band, red_band = _band(params)
    score = float(np.clip(50.0 + 50.0 * (gap / red_band if red_band else 0.0), 0.0, 100.0))
    return {
        "market_composite_score": score,
        "market_risk_level": grade,
        "position_scale_factor": 1.0,
        "allow_new_open": grade != "red",
        "trend_gap": float(gap),
        "detail": detail,
    }


def _neutral_market_result(
    index_name: str,
    reason: str = "",
    *,
    params: Optional[Dict[str, Any]] = None,
    data_missing: bool = False,
) -> Dict[str, Any]:
    logger.error("[%s] 市场数据缺失 reason=%s，返回中性(yellow)", index_name, reason)
    return {
        "market_composite_score": 50.0,
        "market_risk_level": "yellow",
        "position_scale_factor": 1.0,
        "allow_new_open": True,
        "data_missing": data_missing,
        "trend_gap": 0.0,
        "detail": {"reason": reason},
    }


def score_market_from_gap(
    trend_gap: float,
    *,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """trend_gap = 收盘 / MA − 1 → 灯色。"""
    gap = float(trend_gap)
    if gap != gap:
        return _neutral_market_result("沪深300", reason="trend_gap_nan", params=params)
    green_band, red_band = _band(params)
    mc = get_market_factors_config(params)
    return _light_result(
        gap,
        _instant_grade(gap, green_band, red_band),
        {
            "trend_gap": gap,
            "ma_window": int(mc["ma_window"]),
            "trend_band": red_band,
            "trend_band_green": green_band,
        },
        params=params,
    )


def score_market_from_closes(
    closes: Sequence[float],
    *,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """收盘序列（最后一根是判定日）→ 灯色。"""
    mc = get_market_factors_config(params)
    window = int(mc["ma_window"])
    series = []
    for value in closes or []:
        try:
            px = float(value)
        except (TypeError, ValueError):
            continue
        if px > 0 and px == px:
            series.append(px)
    if len(series) < window:
        return _neutral_market_result(
            "沪深300", reason="data_insufficient", params=params
        )
    ma = sum(series[-window:]) / window
    return score_market_from_gap(series[-1] / ma - 1.0, params=params)


def score_market_from_doc_series(
    docs: Sequence[Dict[str, Any]],
    *,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """预计算 M1 文档（按 trade_date 升序）→ 最后一份有效 trend_gap 的灯色。"""
    for doc in reversed(list(docs or [])):
        try:
            gap = float(doc.get("trend_gap"))
        except (TypeError, ValueError):
            continue
        if gap == gap:
            return score_market_from_gap(gap, params=params)
    return _neutral_market_result(
        "沪深300", reason="no_trend_gap", params=params, data_missing=True
    )


def score_market_sentiment(
    index_ohlcv: pd.DataFrame,
    index_name: str = "沪深300",
    trade_date: str = None,
    *,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """现场：指数 OHLCV → raw → 情绪打分。"""
    from zstock.factor_management.factors_market import MarketFactors

    raw = MarketFactors.compute_market_raw(
        index_ohlcv, index_name=index_name, trade_date=trade_date
    )
    if "trend_gap" not in raw:
        return _neutral_market_result(
            index_name, reason=str(raw.get("reason") or "empty"), params=params
        )
    frame = index_ohlcv
    closes = []
    if frame is not None and "close" in getattr(frame, "columns", []):
        frame = frame.copy()
        if "trade_date" in frame.columns:
            if trade_date:
                frame = frame.loc[frame["trade_date"].astype(str) <= str(trade_date)]
            frame = frame.sort_values("trade_date")
        parsed = pd.to_numeric(frame["close"], errors="coerce").dropna()
        closes = [float(value) for value in parsed.tolist() if value > 0]
    out = score_market_from_closes(closes, params=params)
    out["detail"] = raw
    return out







