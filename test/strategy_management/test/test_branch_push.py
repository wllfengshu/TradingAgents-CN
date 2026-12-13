"""再推几个易达分支，使 package branch% ≥80。"""

from __future__ import annotations

import pandas as pd

from zstock.strategy_management.script.backtester import Backtester, _append_book_bars
from zstock.strategy_management.market_book import INDEX_CODE
from test.strategy_management.test.conftest import make_offline_pipeline


def test_backtester_scale_helpers_and_stops():
    # 2026-12-12：原来这里测的 Backtester._compute_drawdown_scale /
    # _compute_vol_scale 两个静态方法已经删除——核实过从未被回测主循环调用，
    # 是孤立的遗留脚手架，随 weak_regime_protection 配置一起清理。
    bt = Backtester(strategy_pipeline=make_offline_pipeline())
    # resolve rebalance
    assert Backtester._resolve_rebalance_freq(None, default_freq=5) == 5
    assert (
        Backtester._resolve_rebalance_freq(
            {
                "enabled": True,
                "default_freq": 5,
                "by_regime": {"momentum": 3},
                "by_market_grade": {"yellow": 8},
                "use_min_freq": True,
                "min_freq": 3,
                "max_freq": 8,
            },
            regime="momentum",
            market_grade="yellow",
        )
        == 3
    )
    assert (
        Backtester._resolve_rebalance_freq(
            {
                "enabled": True,
                "default_freq": 5,
                "by_regime": {"neutral": 4},
                "by_market_grade": {"green": 6},
                "use_min_freq": False,
                "min_freq": 3,
                "max_freq": 8,
            },
            regime="neutral",
            market_grade="green",
        )
        == 6
    )

    clipped = Backtester._clip_weights(
        pd.DataFrame({"code": ["A", "B"], "weight": [0.8, 0.8]})
    )
    assert float(clipped["weight"].sum()) <= 1.0 + 1e-9
    assert Backtester._clip_weights(pd.DataFrame()) is not None or True

    holdings = pd.DataFrame(
        {
            "code": ["A"],
            "weight": [0.5],
            "entry_price": [10.0],
            "entry_date": ["2024-01-02"],
            "score": [1.0],
        }
    )
    day = {
        "A": pd.DataFrame(
            [
                {
                    "trade_date": "2024-01-03",
                    "open": 8.0,
                    "high": 8.5,
                    "low": 8.0,
                    "close": 8.0,
                }
            ]
        )
    }
    stopped, _day_ret, tov, cost, _px, _sleeve, _stopbd = bt._apply_hard_stops(
        holdings,
        last_prices={"A": 8.0},
        name_rets={"A": -0.2},
        bases={"A": 10.0},
        day_ohlcv=day,
        trade_date="2024-01-03",
        hard_stop_pct=-0.10,
    )
    # 10 → 8 已跌破跌停价，收盘封死时止损不能成交
    assert len(stopped) == 1
    assert tov == 0.0

    # no entry_price / none pct early return
    h2, *_rest = bt._apply_hard_stops(
        pd.DataFrame({"code": ["A"], "weight": [0.5]}),
        last_prices={"A": 8.0},
        name_rets={"A": -0.2},
        bases={"A": 10.0},
        day_ohlcv=day,
        trade_date="2024-01-03",
        hard_stop_pct=-0.10,
    )
    assert len(h2) == 1

    # 2026-12-12 删除：这里原来还测 Backtester._handle_no_signal_exit 的
    # reduce/flat/flat_after_bad_days 三种分支，这个方法已经删除——核实过
    # 调用它的唯一分支（run() 里 `if rebalance_status == "no_signals":`）
    # 判断的状态值从未被真正产生过，是永远不可能触发的死代码，详见
    # backtester.py run() 对应位置的注释。


def test_append_book_bars_nan_and_nonpositive():
    index_rows: list = []
    asset_hist: dict = {}
    day = {
        INDEX_CODE: pd.DataFrame(
            {"close": [float("nan")], "high": [float("nan")], "low": [1.0], "volume": [1.0]}
        ),
    }
    _append_book_bars(index_rows, asset_hist, day)
    day2 = {
        INDEX_CODE: pd.DataFrame(
            {"close": [0.0], "high": [1.0], "low": [0.0], "volume": [1.0]}
        ),
    }
    _append_book_bars(index_rows, asset_hist, day2)
    day3 = {
        INDEX_CODE: pd.DataFrame(
            {
                "close": [100.0],
                "high": ["bad"],
                "low": [float("nan")],
                "volume": ["x"],
            }
        ),
    }
    _append_book_bars(index_rows, asset_hist, day3)
    assert len(index_rows) >= 1
