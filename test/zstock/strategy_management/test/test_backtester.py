"""回测器：交易日/止损/无信号退出用正式 exit_rules；OHLCV 与截面来自 Mongo 导出。"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from zstock.strategy_management.script.backtester import (
    BacktestResult,
    Backtester,
    make_ohlcv_provider_from_dict,
)
from test.zstock.strategy_management.test.conftest import (
    ReplaySignalPipeline,
    make_offline_pipeline,
)


def test_default_rebalance_freq_matches_ssot(strategy_params):
    assert Backtester._default_rebalance_freq() == int(strategy_params["backtest"]["rebalance_freq"])


def test_gen_trade_dates_weekdays_only(monkeypatch):
    monkeypatch.setattr(
        "zstock.data_management.stores.calendar_store.days_between",
        lambda start, end: ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"]
        if str(start)[:10] == "2024-01-01"
        else [],
    )
    dates = Backtester._gen_trade_dates("2024-01-01", "2024-01-07")
    # 2024-01-01 元旦休市，01-06/07 周末
    assert dates[0] == "2024-01-02"
    assert "2024-01-01" not in dates
    assert "2024-01-06" not in dates
    assert "2024-01-07" not in dates
    assert Backtester._gen_trade_dates("2024-01-06", "2024-01-07") == []


def test_row_for_date(ohlcv_by_code):
    code, df = next(iter(ohlcv_by_code.items()))
    td = str(df["trade_date"].iloc[0])
    row = Backtester._row_for_date(df, td)
    assert row is not None
    assert float(row["close"]) > 0
    assert Backtester._row_for_date(df, "1999-01-01") is None
    assert Backtester._row_for_date(pd.DataFrame({"close": [1.0]}), td) is None







# 2026-12-12 删除：test_handle_no_signal_hold_is_production 测的是
# Backtester._handle_no_signal_exit，这个方法连同它唯一的调用分支
# （run() 里 `if rebalance_status == "no_signals":`）已经一起删除——
# 核实过"no_signals"这个状态值在整个代码库里从未被真正产生过
# （book_result() 无条件返回 status="success"），是永远不可能触发的
# 死代码；且就算触发，清空的是股票+ETF+低波合在一起的完整账本，会把
# 不该动的防御仓位也清掉，是真实设计缺陷。两个问题加在一起，整套机制
# 被删除，不是降低优先级。


def test_commit_holdings_omits_new_buys_from_last_prices(real_signals):
    bt = Backtester(strategy_pipeline=make_offline_pipeline())
    new = pd.DataFrame({"code": [str(real_signals.iloc[0]["code"])], "weight": [0.2], "score": [1.0]})
    old_prices = {"999999": 10.0, str(real_signals.iloc[0]["code"]): 8.0}
    holdings, prices = bt._commit_holdings(new, old_prices, {}, "2024-01-02")
    assert str(real_signals.iloc[0]["code"]) in prices
    assert "999999" not in prices
    empty, prices2 = bt._commit_holdings(pd.DataFrame(), old_prices, {}, "2024-01-02")
    assert empty.empty
    assert prices2 == {}



def test_attach_entry_meta_inherits(real_signals, ohlcv_by_code, real_trade_date):
    code = str(real_signals.iloc[0]["code"])
    new = pd.DataFrame([{"code": code, "weight": 0.2, "score": 1.0}])
    old = pd.DataFrame([{"code": code, "weight": 0.2, "entry_date": "2024-01-02", "entry_price": 10.0}])
    out = Backtester._attach_entry_meta(new, old, {}, {}, real_trade_date)
    assert out.iloc[0]["entry_date"] == "2024-01-02"
    assert float(out.iloc[0]["entry_price"]) == 10.0


def test_compute_metrics_on_real_ohlcv(ohlcv_by_code):
    code, df = next((c, d) for c, d in ohlcv_by_code.items() if d is not None and len(d) >= 5)
    work = df.sort_values("trade_date").copy()
    equity = work["close"].astype(float) / float(work["close"].iloc[0])
    equity.index = work["trade_date"].astype(str)
    daily = equity.pct_change().fillna(0.0)
    dd = equity / equity.cummax() - 1.0
    m = Backtester._compute_metrics(equity, daily, daily, [0.0] * len(daily), [0.0] * len(daily), 0, dd)
    assert m["total_return"] == pytest.approx(float(equity.iloc[-1] - 1.0))
    assert m["max_drawdown"] <= 0.0


def test_make_providers(ohlcv_by_code, real_trade_date):
    provider = make_ohlcv_provider_from_dict(ohlcv_by_code)
    day = provider(real_trade_date)
    expected = {
        code: df[df["trade_date"].astype(str) == real_trade_date]
        for code, df in ohlcv_by_code.items()
        if df is not None and (df["trade_date"].astype(str) == real_trade_date).any()
    }
    assert set(day) == set(expected)
    assert len(day) == len(expected)
    for code, df in expected.items():
        bar = day.get(code)
        assert len(bar) == 1
        assert bar.iloc[0]["trade_date"] == real_trade_date
        assert float(bar.iloc[0]["close"]) == float(df.iloc[-1]["close"])
    assert day.get("000000") is None
    assert not provider("1990-01-01")


def test_result_summary_matches_overnight_2024(overnight_results, tmp_path):
    row = overnight_results["current_2024"]
    eq = pd.Series([1.0, float(row["final_equity"])], index=["2024-01-02", "2024-12-31"], name="equity")
    daily = pd.Series([0.0, float(row["total_return"])], index=eq.index)
    result = BacktestResult(
        equity_curve=eq,
        daily_returns=daily,
        drawdown_curve=eq / eq.cummax() - 1.0,
        turnover_series=pd.Series([0.0, 0.0], index=eq.index),
        cost_series=pd.Series([0.0, 0.0], index=eq.index),
        holdings_log=[{"trade_date": "2024-01-02", "holdings": [{"code": "603201", "weight": 0.2}]}],
        trades=[{"trade_date": "2024-01-02", "code": "603201"}],
        metrics={
            "total_return": row["total_return"],
            "annualized_return": row["annualized_return"],
            "sharpe": row["sharpe"],
            "max_drawdown": row["max_drawdown"],
            "calmar": row["calmar"],
            "total_cost": row["total_cost"],
            "rebalance_count": row["rebalance_count"],
            "avg_turnover": row["avg_turnover"],
            "win_rate": 0.0,
            "sortino": 0.0,
            "annualized_vol": 0.0,
            "downside_vol": 0.0,
            "profit_loss_ratio": 0.0,
            "best_day": 0.0,
            "worst_day": 0.0,
            "max_turnover": 0.0,
            "total_return_gross": row["total_return_gross"],
            "max_drawdown_duration": 0,
        },
        config_snapshot={"initial_capital": 1_000_000, "rebalance_freq": 5, "fee_rate": 0.0015},
    )
    text = result.summary()
    assert "37.5342%" in text or f"{row['total_return']:.4%}" in text
    assert f"{row['sharpe']:.4f}" in text
    paths = result.export_csv(str(tmp_path))
    assert Path(paths["curve"]).is_file()
    png = result.plot(output_path=str(tmp_path / "bt.png"), title="overnight 2024")
    assert png and Path(png).is_file()


class _ReplayFactors(ReplaySignalPipeline):
    pass


@pytest.mark.asyncio
async def test_run_jan_window_with_exported_signals(
    signals_bundle, ohlcv_by_code, strategy_params
):
    bt = Backtester(
        strategy_pipeline=make_offline_pipeline(),
        fee_rate=0.0015,
        initial_capital=float(strategy_params["backtest"]["initial_capital"]),
        signal_pipeline=_ReplayFactors(signals_bundle),  # type: ignore[arg-type]
    )
    result = await bt.run(
        start_date="2024-01-02",
        end_date="2024-01-10",
        ohlcv_provider=make_ohlcv_provider_from_dict(ohlcv_by_code),
        rebalance_freq=int(strategy_params["backtest"]["rebalance_freq"]),
        verbose=True,
        use_precomputed_factors=True,
    )
    assert len(result.equity_curve) >= 5
    assert result.equity_curve.iloc[0] > 0
    assert "total_return" in result.metrics
    # 2026-12-11 修复：这里本来就是用 strategy_params["backtest"]["rebalance_freq"]
    # 喂给 bt.run() 的（上面那行），但这条断言却硬编码了旧值 5——真实配置
    # 早就改成了 10（这次会话一直在验证的换手/再平衡调参），喂进去的值和
    # 断言的值不一致导致测试失败。改成和上面同一个来源，配置以后再变也不会
    # 需要跟着改这条断言。
    assert result.config_snapshot["rebalance_freq"] == int(
        strategy_params["backtest"]["rebalance_freq"]
    )


@pytest.mark.asyncio
async def test_arg_parser_and_cli_db_failure(monkeypatch):
    parser = Backtester.build_arg_parser()
    args = parser.parse_args(["--start", "2024-01-02", "--end", "2024-01-10", "--precomputed"])
    assert args.precomputed is True

    async def _boom():
        raise RuntimeError("mongo down")

    monkeypatch.setattr(
        "zstock.common.utils.db_utils.init_zstock_database",
        _boom,
    )
    rc = await Backtester.run_cli(["--start", "2024-01-02", "--end", "2024-01-10"])
    assert rc == 1


@pytest.mark.asyncio
async def test_empty_trade_dates_raises():
    bt = Backtester(strategy_pipeline=make_offline_pipeline())
    with pytest.raises(ValueError, match="无可用交易日"):
        await bt.run(
            start_date="2024-01-06",
            end_date="2024-01-07",
            ohlcv_provider=lambda td: {},
            verbose=False,
        )


@pytest.mark.asyncio
async def test_run_checks_abort_between_trading_days(monkeypatch, ohlcv_by_code, strategy_params):
    """2026-12-11 新增：Backtester.run() 的逐日循环之前完全不检查
    任务上下文的终止标记——单次策略回测、以及
    overnight_backtest.py 里每一年/半年/季度的全量回测都走这个循环，跑一整
    年要穿过两三百个交易日，之前点"终止"只能等它自己跑完才会停。这里用
    一个假的 check_job_aborted，在第 2 次被调用时抛出，验证循环确实在
    第 2 个交易日就停了，不会把 2024-01-02~2024-01-05 这几天全跑完。"""
    import types

    calls = {"n": 0}

    def _fake_check_job_aborted():
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("已手动终止")

    fake_module = types.ModuleType("zstock.common.job_context")
    fake_module.check_job_aborted = _fake_check_job_aborted
    monkeypatch.setitem(__import__("sys").modules, "zstock.common.job_context", fake_module)

    bt = Backtester(strategy_pipeline=make_offline_pipeline())
    with pytest.raises(RuntimeError, match="已手动终止"):
        await bt.run(
            start_date="2024-01-02",
            end_date="2024-01-05",
            ohlcv_provider=make_ohlcv_provider_from_dict(ohlcv_by_code),
            rebalance_freq=1,
            verbose=False,
            use_precomputed_factors=False,
        )
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_run_live_path_no_signals_holds(ohlcv_by_code, strategy_params):
    """use_precomputed_factors=False 走 generate_signals；Dummy 回空截面。

    2026-12-12：之前这里断言 risk_status 可能是
    flat_no_position/hold_no_signals/flat_after_bad_days（这套 no_signal_*
    机制已删除，见 backtester.py run() 的说明），但那条断言本身一直是
    `(...) or True` 的恒真式，对测试结果没有任何实际约束，删掉不影响
    测试意图——这里只保留真正在验证的部分：空截面下回测仍能正常完成
    至少一次再平衡（book_result() 会正常组出 ETF+低波仓位，不会因为
    股票候选为空就整体失败）。
    """
    pipe = make_offline_pipeline()
    bt = Backtester(
        strategy_pipeline=pipe,
        fee_rate=0.0015,
        initial_capital=float(strategy_params["backtest"]["initial_capital"]),
    )
    result = await bt.run(
        start_date="2024-01-02",
        end_date="2024-01-05",
        ohlcv_provider=make_ohlcv_provider_from_dict(ohlcv_by_code),
        rebalance_freq=1,
        verbose=False,
        use_precomputed_factors=False,
    )
    assert result.metrics["rebalance_count"] >= 1


@pytest.mark.asyncio
async def test_run_flat_action_on_empty_signals(ohlcv_by_code, strategy_params):
    """2026-12-12：no_signal_action 已删除，这条测试原本在验证"设成 flat
    时空信号会清仓"，但 exit_rules.no_signal_action 从未真正被 run() 读取过
    （见上面 test_run_live_path_no_signals_holds 的说明）——这里只保留
    "空信号不会让回测整体崩掉"这个真实有意义的断言，不再假装验证一个
    已经删除的配置项。"""
    bt = Backtester(
        strategy_pipeline=make_offline_pipeline(),
        fee_rate=0.0015,
        initial_capital=1_000_000,
    )
    result = await bt.run(
        start_date="2024-01-02",
        end_date="2024-01-04",
        ohlcv_provider=make_ohlcv_provider_from_dict(ohlcv_by_code),
        rebalance_freq=1,
        verbose=False,
        use_precomputed_factors=False,
    )
    assert len(result.equity_curve) >= 1


# 2026-12-12 删除：test_handle_no_signal_empty_and_flat 测的是
# Backtester._handle_no_signal_exit，这个方法已经删除（见上面
# test_commit_holdings_omits_new_buys_from_last_prices 之前的说明）。



def test_configure_cli_logging():
    Backtester._configure_cli_logging()


@pytest.mark.asyncio
async def test_run_raises_when_pipeline_errors(ohlcv_by_code, strategy_params):
    class _BoomFP:
        async def compute_signals(self, **kwargs):
            raise RuntimeError("signal boom")

    from zstock.strategy_management.pipeline import StrategyPipeline

    pipe = StrategyPipeline(signals=_BoomFP())  # type: ignore[arg-type]
    bt = Backtester(strategy_pipeline=pipe, fee_rate=0.0015, initial_capital=1_000_000)
    result = await bt.run(
        start_date="2024-01-02",
        end_date="2024-01-03",
        ohlcv_provider=make_ohlcv_provider_from_dict(ohlcv_by_code),
        rebalance_freq=1,
        verbose=True,
        use_precomputed_factors=False,
    )
    assert len(result.equity_curve) >= 1


@pytest.mark.asyncio
async def test_run_real_data_uses_exported_codes(monkeypatch, ohlcv_by_code, signals_bundle):
    """用导出的 9 只真实票替代全市场主板列表，走 run_real_data 装载循环。"""
    from test.zstock.strategy_management.test.conftest import ReplaySignalPipeline

    class _QS:
        async def get_all_stocks(self, as_of=None):
            docs = [{"code": c, "is_mainboard": True, "is_st": False} for c in ohlcv_by_code]
            return docs, None

        async def get_traded_codes_between(self, start_date, end_date, period="daily"):
            return list(ohlcv_by_code.keys())

        async def get_ohlcv_batch(self, chunk, start_date, end_date, **kwargs):
            return {c: ohlcv_by_code[c] for c in chunk if c in ohlcv_by_code}

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )
    bt = Backtester(
        fee_rate=0.0015,
        initial_capital=1_000_000,
        signal_pipeline=ReplaySignalPipeline(signals_bundle),  # type: ignore[arg-type]
    )
    result = await bt.run_real_data(
        start_date="2024-01-02",
        end_date="2024-01-10",
        use_precomputed_factors=True,
        rebalance_freq=5,
        output_dir=None,
        verbose=True,
        save_outputs=False,
    )
    assert "total_return" in result.metrics


@pytest.mark.asyncio
async def test_run_cli_success_prints_recorded_summary(monkeypatch, overnight_results, tmp_path):
    row = overnight_results["current_2024"]
    eq = pd.Series([1.0, float(row["final_equity"])], index=["2024-01-02", "2024-12-31"])
    canned = BacktestResult(
        equity_curve=eq,
        daily_returns=pd.Series([0.0, float(row["total_return"])], index=eq.index),
        metrics={"total_return": row["total_return"], "sharpe": row["sharpe"], "max_drawdown": row["max_drawdown"]},
        config_snapshot={"initial_capital": 1_000_000, "rebalance_freq": 5, "fee_rate": 0.0015},
    )

    async def _ok():
        return None

    async def _canned(self, **kwargs):
        print(canned.summary())
        return canned

    from test.zstock.strategy_management.test.conftest import DummySignalPipeline

    monkeypatch.setattr("zstock.common.utils.db_utils.init_zstock_database", _ok)
    monkeypatch.setattr("zstock.common.utils.db_utils.close_zstock_database", _ok)
    monkeypatch.setattr(
        "zstock.strategy_management.pipeline.StrategyPipeline",
        lambda *a, **k: DummySignalPipeline(),
    )
    monkeypatch.setattr(Backtester, "run_real_data", _canned)
    rc = await Backtester.run_cli(
        ["--start", "2024-01-01", "--end", "2024-12-31", "--output", str(tmp_path)]
    )
    assert rc == 0
