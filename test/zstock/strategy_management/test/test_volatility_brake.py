"""2026-12-10：波动率刹车——灯色只看趋势，没有波动率输入，价格还在均线上方
（绿灯满仓预算）时无法对异常放大的波动率提前降仓，只能等回撤刹车这个滞后
信号。新增独立的波动率刹车（沪深300近N日年化波动相对自己历史的分位），和
回撤刹车共用同一套 risk_scale_for_drawdown 插值，取 min 不叠乘。默认关闭。
"""

from __future__ import annotations

import random

import pytest

from zstock.strategy_management.market_book import vol_percentile
from zstock.strategy_management.sleeve_combine import risk_scale_for_drawdown
from test.zstock.strategy_management.test.conftest import make_offline_pipeline


def _quiet_then_volatile_series(n_quiet: int = 270, n_volatile: int = 30) -> list[float]:
    random.seed(42)
    closes = [100.0]
    for i in range(n_quiet + n_volatile):
        shock = random.gauss(0, 0.005) if i < n_quiet else random.gauss(0, 0.05)
        closes.append(closes[-1] * (1 + shock))
    return closes


def test_vol_percentile_ranks_recent_spike_near_top():
    closes = _quiet_then_volatile_series()
    p = vol_percentile(closes, vol_window=20, lookback=252)
    assert p is not None
    assert p > 0.85  # 刚经历高波动期，分位应该接近顶部


def test_vol_percentile_ranks_quiet_period_low():
    closes = _quiet_then_volatile_series(n_quiet=300, n_volatile=0)
    p = vol_percentile(closes, vol_window=20, lookback=252)
    assert p is not None
    assert p < 0.6  # 一直很安静，分位不该靠近顶部


def test_vol_percentile_returns_none_when_history_insufficient():
    assert vol_percentile([100.0] * 15, vol_window=20, lookback=252) is None
    assert vol_percentile([], vol_window=20, lookback=252) is None


def test_risk_scale_sign_convention_matches_drawdown_usage():
    """vol_percentile 是正数（0~1），喂给 risk_scale_for_drawdown 前必须取负号
    （该函数内部按回撤语义对入参取反）——这里直接验证这组符号约定算出的结果。"""
    limit, start = 0.90, 0.70
    assert risk_scale_for_drawdown(-0.50, limit, start) == pytest.approx(1.0)
    assert risk_scale_for_drawdown(-0.70, limit, start) == pytest.approx(1.0)
    assert risk_scale_for_drawdown(-0.80, limit, start) == pytest.approx(0.5)
    assert risk_scale_for_drawdown(-0.90, limit, start) == pytest.approx(0.0)
    assert risk_scale_for_drawdown(-0.99, limit, start) == pytest.approx(0.0)


def test_note_volatility_scale_enabled_by_default_in_production_config():
    """2026-12-12：用户要求打开，生产默认配置现在是 volatility_brake.enabled=true
    （原来默认关闭，这次改动是已知的、未经额外回测验证就直接启用，见
    strategy_params.json 里 volatility_brake 的注释）。安静市场下即便启用，
    分位没到 start_percentile 也不会缩仓。"""
    pipe = make_offline_pipeline()
    quiet_closes = _quiet_then_volatile_series(n_quiet=300, n_volatile=0)
    brake = (pipe.config.get("book_regime") or {}).get("volatility_brake") or {}
    assert brake.get("enabled") is True
    scale = pipe._note_volatility_scale(quiet_closes, brake)
    assert scale == pytest.approx(1.0)


def test_note_volatility_scale_triggers_when_enabled_and_spiking():
    pipe = make_offline_pipeline()
    closes = _quiet_then_volatile_series()
    brake = {
        "enabled": True,
        "vol_window": 20,
        "lookback_days": 252,
        "start_percentile": 0.70,
        "max_percentile": 0.90,
    }
    scale = pipe._note_volatility_scale(closes, brake)
    assert scale < 1.0  # 刚经历波动飙升，应该已经触发缩仓


def test_note_volatility_scale_quiet_market_stays_full_even_when_enabled():
    pipe = make_offline_pipeline()
    closes = _quiet_then_volatile_series(n_quiet=300, n_volatile=0)
    brake = {
        "enabled": True,
        "vol_window": 20,
        "lookback_days": 252,
        "start_percentile": 0.70,
        "max_percentile": 0.90,
    }
    scale = pipe._note_volatility_scale(closes, brake)
    assert scale == pytest.approx(1.0)


def test_note_volatility_scale_missing_data_does_not_crash():
    pipe = make_offline_pipeline()
    brake = {"enabled": True}
    assert pipe._note_volatility_scale(None, brake) == pytest.approx(1.0)
    assert pipe._note_volatility_scale([], brake) == pytest.approx(1.0)
    assert pipe._note_volatility_scale([100.0] * 5, brake) == pytest.approx(1.0)
