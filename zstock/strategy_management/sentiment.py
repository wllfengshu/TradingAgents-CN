"""市场情绪：红 / 黄 / 绿。

灯只看沪深300收盘相对 120 日均线的距离（trend_gap）：
生产规则为 "three_color" 三色空间分区（2026-12-25 起）：gap > 0 绿、gap <= -3% 红、
-3% < gap <= 0 黄；无确认天数、无路径记忆，黄灯只作股票腿缓冲（股票禁新开、已持有可维护）。
旧的 "ma_gap" 规则：绿灯跌破均线回黄灯、连续 5 天确认才换；"rail_hold" 为上下轨双线保持。
detect_style 用成交额相对 120 日水平、再加近 20 日涨跌判断顺势或抛售。离开当前风格同样连续 5 天才换。没有成交额时用成交量。

灯×风格风险预算在 style_switching 且 book_regime.equity_scale 配置 light/style 时生效；波动率三档在合成后另算。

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
    get_neutral_style,
    get_style_detector_config,
)

logger = logging.getLogger(__name__)


def _band(params: Optional[Dict[str, Any]]) -> tuple[float, float, float]:
    """返回 (绿灯进入线, 红灯进入线, 灭灯线)。绿灯进入线可以比红灯更靠近均线。"""
    mc = get_market_factors_config(params)
    red = float(mc["trend_band"])
    if red <= 0:
        red = 0.03
    green = mc.get("trend_band_green")
    green = red if green is None else float(green)
    if green < 0:
        green = 0.0
    return green, red, float(mc["trend_release"])


def _instant_grade(gap: float, green_band: float, red_band: float) -> str:
    if gap > green_band:
        return "green"
    if gap <= -red_band:
        return "red"
    return "yellow"


def apply_confirm_days(state: str, desired: str, count: int, confirm: int) -> tuple[str, int]:
    """离开当前状态连续 confirm 天才换。目标中途换成另一种，天数继续累加，第 confirm 天落到当天目标。"""
    if desired == state or confirm <= 1:
        return desired, 0
    count += 1
    if count >= confirm:
        return desired, 0
    return state, count


def _apply_confirm(state: str, desired: str, count: int, confirm: int) -> tuple[str, int]:
    return apply_confirm_days(state, desired, count, confirm)


def _hold_light(
    previous: str, gap: float, green_band: float, red_band: float, release: float
) -> str:
    """绿灯保持到跌回灭灯线。红灯保持到涨过绿灯进入线。黄灯按当天距离判定。"""
    if previous == "green":
        if gap <= -red_band:
            return "red"
        if gap > release:
            return "green"
        return "yellow"
    if previous == "red":
        if gap > green_band:
            return "green"
        if gap < -release:
            return "red"
        return "yellow"
    return _instant_grade(gap, green_band, red_band)


def _next_light(
    previous: str,
    gap: float,
    green_band: float,
    red_band: float,
    release: float,
    mode: str = "ma_gap",
) -> str:
    """当日目标灯色。

    - ma_gap（默认）：原单线规则，_hold_light，绿灯跌破 0 线回黄灯。
    - rail_hold：带上下轨的双线确认。gap > 上轨（green_band）→ 绿；
      gap <= -下轨（red_band）→ 红；轨内保持 previous。上/下轨之外才换灯，
      不再在 0 线附近反复绿黄切换，换灯由"跨过另一条轨"确认而不是靠时间确认。
    - three_color：三色空间分区，无确认天数、无路径记忆。
      gap > green_band → 绿；gap <= -red_band → 红；其余 → 黄。
      黄灯作为股票腿缓冲（股票禁新开、已持有可维护，ETF 与低波照常）。
    """
    mode_key = str(mode or "ma_gap").lower()
    if mode_key == "rail_hold":
        if gap > green_band:
            return "green"
        if gap <= -red_band:
            return "red"
        return previous
    if mode_key == "three_color":
        return _instant_grade(gap, green_band, red_band)
    return _hold_light(previous, gap, green_band, red_band, release)


def _light_result(
    gap: float,
    grade: str,
    detail: Dict[str, Any],
    *,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    green_band, red_band, _release = _band(params)
    score = float(np.clip(50.0 + 50.0 * (gap / red_band if red_band else 0.0), 0.0, 100.0))
    return {
        "market_composite_score": score,
        "market_risk_level": grade,
        # 2026-12-12 删除：market_factors.scale_green/yellow/red 三个数——
        # sleeve_combine.py/pipeline.py 合成目标仓位从不读这个字段，仓位完全
        # 由 sleeve_combine 闸门与 book_regime.volatility_brake 决定。
        # 固定返回 1.0，和 _output_position_scale 的处理方式一致，避免有人
        # 误以为这是另一层在真正生效的仓位缩放。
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
        # 2026-12-12 删除 scale_yellow：见 _light_result 同一条注释，这个字段
        # 不参与仓位合成，固定 1.0。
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
    green_band, red_band, _release = _band(params)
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
    green_band, red_band, release = _band(params)
    mode = str(mc.get("light_mode") or "ma_gap").lower()
    # three_color 是纯空间分区：当日 gap 落在哪个区间就是哪个灯色，
    # 不设确认期（无时间记忆），因此强制 confirm=1，不受 confirm_days 影响。
    confirm = 1 if mode == "three_color" else max(1, int(mc.get("confirm_days", 5)))
    grade = "yellow"
    count = 0
    gap = float("nan")
    for end in range(window, len(series) + 1):
        ma = sum(series[end - window : end]) / window
        if ma <= 0:
            continue
        gap = series[end - 1] / ma - 1.0
        desired = _next_light(grade, gap, green_band, red_band, release, mode)
        grade, count = _apply_confirm(grade, desired, count, confirm)
    if gap != gap:
        return _neutral_market_result("沪深300", reason="trend_gap_nan", params=params)
    mc = get_market_factors_config(params)
    return _light_result(
        gap,
        grade,
        {
            "trend_gap": gap,
            "ma_window": int(mc["ma_window"]),
            "trend_band": red_band,
            "trend_band_green": green_band,
            "trend_release": release,
            "light_mode": mode,
        },
        params=params,
    )


def score_market_from_doc(
    doc: Dict[str, Any],
    *,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """单份预计算 M1 文档 → 情绪结果。

    只按当天 trend_gap 现算瞬时颜色，不做连续 N 天确认（没有历史可回放）。
    实盘/预计算路径要和回测的 score_market_from_closes 用同一套确认规则，
    应该用 score_market_from_doc_series 传入最近若干天的文档序列，而不是
    只调这个函数。保留这个函数供单文档场景（如灯色监控面板现算展示值）用。
    """
    try:
        gap = float(doc.get("trend_gap"))
    except (TypeError, ValueError):
        gap = float("nan")
    if gap != gap:
        return _neutral_market_result(
            "沪深300",
            reason="no_trend_gap",
            params=params,
            data_missing=True,
        )
    return score_market_from_gap(gap, params=params)


def score_market_from_doc_series(
    docs: Sequence[Dict[str, Any]],
    *,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """预计算 M1 文档序列（按 trade_date 升序，最后一份是判定日）→ 情绪结果。

    docs 只需要已经落库的 trend_gap 字段，不要求重新算均线：每天的 trend_gap
    本身就是当天「收盘/MA-1」的现成结果。这里只重放 score_market_from_closes
    同一套 _hold_light + _apply_confirm 状态机，确保实盘/预计算路径和回测
    路径（现场算 MA 的 score_market_from_closes）对连续 N 天确认的处理完全
    一致——之前 score_market_from_doc 只看判定日单日 trend_gap 现算瞬时颜色，
    相当于 confirm=1，和回测路径的 confirm_days=5（默认）不是一套规则，
    同一天可能因为走哪条路径算出不同的灯色。
    不改变 M1 文档本身的落库格式，只是把查询回来的历史序列在内存里重放。
    """
    gaps: list[tuple[str, float]] = []
    for doc in docs or []:
        try:
            gap = float(doc.get("trend_gap"))
        except (TypeError, ValueError):
            continue
        if gap == gap:  # 过滤 NaN
            gaps.append((str(doc.get("trade_date") or ""), gap))
    if not gaps:
        return _neutral_market_result(
            "沪深300",
            reason="no_trend_gap",
            params=params,
            data_missing=True,
        )
    green_band, red_band, release = _band(params)
    mc = get_market_factors_config(params)
    mode = str(mc.get("light_mode") or "ma_gap").lower()
    # three_color 无确认期（见 score_market_from_closes 同口径说明）。
    confirm = 1 if mode == "three_color" else max(1, int(mc.get("confirm_days", 5)))
    grade = "yellow"
    count = 0
    for _trade_date, gap in gaps:
        desired = _next_light(grade, gap, green_band, red_band, release, mode)
        grade, count = _apply_confirm(grade, desired, count, confirm)
    final_gap = gaps[-1][1]
    return _light_result(
        final_gap,
        grade,
        {
            "trend_gap": final_gap,
            "ma_window": int(mc["ma_window"]),
            "trend_band": red_band,
            "trend_band_green": green_band,
            "trend_release": release,
            "confirm_days": confirm,
            "confirm_window_days": len(gaps),
            "light_mode": mode,
        },
        params=params,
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


def _amount_series(frame: pd.DataFrame) -> pd.Series:
    """成交额序列（优先 ``amount``，缺列退回 ``volume``）；非正数视为缺失。

    2026-12-27 修复：这个函数此前丢了函数头（函数体被误并进
    ``score_market_sentiment`` 的 return 之后成了死代码），导致
    ``_style_gap`` → ``detect_style`` 一调用就 NameError。
    """
    column = "amount" if "amount" in frame.columns else ("volume" if "volume" in frame.columns else "")
    if not column:
        return pd.Series(dtype=float)
    series = pd.to_numeric(frame[column], errors="coerce")
    return series.where(series > 0)


def _style_gap(frame: pd.DataFrame, short_window: int, base_window: int) -> float:
    """近端成交额平均 / 长期成交额平均 − 1。长期平均含近端，走得慢。"""
    series = _amount_series(frame).dropna()
    if len(series) < max(int(base_window), 2):
        return float("nan")
    tail = series.iloc[-int(base_window) :]
    base = float(tail.mean())
    short_n = max(1, min(int(short_window), len(tail)))
    short = float(tail.iloc[-short_n:].mean())
    if not np.isfinite(base) or base <= 0 or not np.isfinite(short):
        return float("nan")
    return short / base - 1.0


def _price_return(frame: pd.DataFrame, price_window: int) -> float:
    """收盘相对 price_window 天前收盘的涨跌。"""
    if frame is None or "close" not in frame.columns:
        return float("nan")
    close = pd.to_numeric(frame["close"], errors="coerce").dropna()
    close = close[close > 0]
    step = max(1, int(price_window))
    if len(close) <= step:
        return float("nan")
    prev = float(close.iloc[-1 - step])
    last = float(close.iloc[-1])
    if prev <= 0:
        return float("nan")
    return last / prev - 1.0


def _hold_style(
    previous: str,
    gap: float,
    price_ret: float,
    hi: float,
    lo: float,
    release: float,
    price_band: float,
) -> str:
    """缩量上涨是中性。只有价格往下，才是要吐回去。这里只算当天该是哪种，连续天数在外面数。"""
    if not np.isfinite(gap):
        return previous or "neutral"
    up = np.isfinite(price_ret) and price_ret > price_band
    down = np.isfinite(price_ret) and price_ret < -price_band
    above = np.isfinite(price_ret) and price_ret > release
    if previous == "momentum":
        if down or (gap > hi and not above):
            return "reversal"
        if gap > release and above:
            return "momentum"
        return "neutral"
    if previous == "reversal":
        if gap > hi and up:
            return "momentum"
        if above:
            return "neutral"
        return "reversal"
    if gap > hi and up:
        return "momentum"
    if down:
        return "reversal"
    return "neutral"


def _style_on_frame(frame: pd.DataFrame, params: Optional[Dict[str, Any]]) -> Dict[str, object]:
    cfg = get_style_detector_config(params)
    hi = float(cfg["momentum_threshold"])
    lo = float(cfg["reversal_threshold"])
    release = float(cfg["release"])
    price_band = float(cfg["price_band"])
    confirm = max(1, int(cfg["confirm_days"]))
    short_n = int(cfg["short_window"])
    base_n = int(cfg["base_window"])
    price_n = int(cfg["price_window"])
    if frame is None or len(frame) == 0:
        return get_neutral_style()
    # 2026-12-27：原先每根 K 线都对 frame.iloc[:i+1] 调一次 _style_gap/_price_return
    # 重算整段（O(n²)）。这里改为一次性在「有效成交额 / 有效收盘」序列上做
    # trailing rolling，再按每个前缀累计到的有效样本数取值——与原逐前缀算法
    # 完全同口径（NaN 先剔除再取尾窗），只是把重复计算摊平成 O(n)。
    amt = _amount_series(frame).reset_index(drop=True)
    amt_valid = amt.dropna().to_numpy(dtype=float)
    amt_cnt = amt.notna().cumsum().to_numpy()
    gap_by_count = np.full(len(amt_valid), np.nan)
    if base_n > 0 and len(amt_valid) >= base_n:
        amt_s = pd.Series(amt_valid)
        base_mean = amt_s.rolling(base_n, min_periods=base_n).mean().to_numpy()
        short_mean = amt_s.rolling(max(1, short_n), min_periods=1).mean().to_numpy()
        ok = np.isfinite(base_mean) & (base_mean > 0) & np.isfinite(short_mean)
        gap_by_count[ok] = short_mean[ok] / base_mean[ok] - 1.0
    if "close" in frame.columns:
        close_raw = pd.to_numeric(frame["close"], errors="coerce")
    else:
        close_raw = pd.Series(dtype=float)
    close_ok = close_raw.where(close_raw > 0)
    close_valid = close_ok.dropna().to_numpy(dtype=float)
    close_cnt = close_ok.notna().cumsum().to_numpy()
    price_step = max(1, int(price_n))
    state = "neutral"
    count = 0
    last_gap = float("nan")
    last_price = float("nan")
    strength = 0.0
    for i in range(len(frame)):
        k = int(amt_cnt[i]) if i < len(amt_cnt) else 0
        gap = float(gap_by_count[k - 1]) if 0 < k <= len(gap_by_count) else float("nan")
        m = int(close_cnt[i]) if i < len(close_cnt) else 0
        if m > price_step:
            prev_px = float(close_valid[m - 1 - price_step])
            price_ret = (
                float(close_valid[m - 1]) / prev_px - 1.0
                if prev_px > 0
                else float("nan")
            )
        else:
            price_ret = float("nan")
        if np.isfinite(price_ret):
            last_price = price_ret
        desired = _hold_style(state, gap, price_ret, hi, lo, release, price_band)
        state, count = _apply_confirm(state, desired, count, confirm)
        if np.isfinite(gap):
            last_gap = gap
            strength = min(abs(gap) / max(abs(hi), 0.01), 1.0)
    if state == "momentum":
        momentum_weight = min(0.5 + strength * 0.5, 1.0)
        reversal_weight = 1.0 - momentum_weight
    elif state == "reversal":
        reversal_weight = min(0.5 + strength * 0.5, 1.0)
        momentum_weight = 1.0 - reversal_weight
    else:
        return get_neutral_style(
            volume_gap=last_gap,
            strength=float(strength),
            price_return=float(last_price),
        )
    return {
        "regime": state,
        "volume_gap": float(last_gap),
        "strength": float(strength),
        "price_return": float(last_price),
        "momentum_weight": float(momentum_weight),
        "reversal_weight": float(reversal_weight),
    }


def detect_style(
    index_ohlcv: Optional[pd.DataFrame] = None,
    trade_date: Optional[str] = None,
    *,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, object]:
    """成交额相对长期水平，进出用两条线。放量且价格上涨才追。没有成交额时用成交量。"""
    if index_ohlcv is None or getattr(index_ohlcv, "empty", True):
        logger.error("detect_style: 无指数数据")
        return get_neutral_style()

    df = index_ohlcv.copy()
    if trade_date and "trade_date" in df.columns:
        df["trade_date"] = df["trade_date"].astype(str)
        df = df.loc[df["trade_date"] <= trade_date]
        if "trade_date" in df.columns:
            df = df.sort_values("trade_date")
    return _style_on_frame(df, params)
