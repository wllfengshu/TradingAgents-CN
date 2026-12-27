"""web.backend.signal_service UT（假 pipeline/DB/akshare，无网络）。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from web.backend import signal_service as ss
from web.backend.signal_service import StrategySignalService


class _Book:
    def __init__(self):
        self.calls = []

    def restore(self, snap):
        self.calls.append(("restore", snap))

    def prepare_for_date(self, day):
        self.calls.append(("prepare", day))

    def snapshot(self):
        return {"snap": 1}


class _Pipe:
    def __init__(self, signals=None, compute_errors=None, summary=None):
        self.book = _Book()
        self.signals = signals if signals is not None else pd.DataFrame()
        self.compute_errors = list(compute_errors or [])
        self.summary = summary or {}
        self.calls = []

    async def compute_signals(self, trade_date=None, prefer_precomputed=True):
        self.calls.append(("compute", trade_date, prefer_precomputed))
        if self.compute_errors:
            err = self.compute_errors.pop(0)
            if err:
                raise err
        return self.signals

    async def execute_full_pipeline(self, **kw):
        self.calls.append(("exec", kw))
        return self.summary

    async def score_signals(self, td):
        self.calls.append(("score", td))
        return self.signals


def _svc(pipe=None, params=None):
    s = StrategySignalService()
    s._pipeline = pipe or _Pipe()
    s._params_cache = params if params is not None else {
        "strategy_name": "s", "version": "v", "description": "d",
        "scoring_method": "m", "backtest": {}, "adaptive_rebalance": {},
    }
    return s


def test_instance_properties_and_books(monkeypatch):
    StrategySignalService._instance = None
    a = StrategySignalService.instance()
    b = StrategySignalService.instance()
    assert a is b
    StrategySignalService._instance = None

    created = []

    class _Fake:
        def __init__(self):
            created.append(1)
            self.book = _Book()

    monkeypatch.setattr(ss, "StrategyPipeline", _Fake)
    s = StrategySignalService()
    p = s.strategy_pipeline
    assert isinstance(p, _Fake) and s.signal_pipeline is p
    assert s.strategy_pipeline is p

    s._restore_book_for_date("2026-01-05")
    assert p.book.calls == [("prepare", "2026-01-05")]
    s._book_snapshot = {"x": 1}
    s._restore_book_for_date("2026-01-06")
    assert p.book.calls[-2:] == [("restore", {"x": 1}), ("prepare", "2026-01-06")]
    s._save_book_snapshot()
    assert s._book_snapshot == {"snap": 1}


def test_params_config_meta(monkeypatch):
    s = _svc()
    calls = {"load": 0}
    monkeypatch.setattr(ss, "load_strategy_params", lambda: calls.__setitem__("load", calls["load"] + 1) or {"version": "v2"})
    assert s.load_strategy_params()["version"] == "v"
    assert calls["load"] == 0  # 缓存命中
    s._params_cache = None
    assert s.load_strategy_params()["version"] == "v2" and calls["load"] == 1
    assert s.load_strategy_params()["version"] == "v2" and calls["load"] == 1

    monkeypatch.setattr(ss, "build_runtime_config", lambda p: {"wrapped": p})
    assert s._load_runtime_config({"a": 1}) == {"wrapped": {"a": 1}}
    assert s._load_runtime_config() == {"wrapped": {"version": "v2"}}

    meta = s.get_strategy_meta()
    assert meta["version"] == "v2" and meta["backtest"] == {}
    empty = _svc(params={}).get_strategy_meta()
    assert empty["strategy_name"] == "" and empty["backtest"] == {}


def test_load_execution_context(monkeypatch):
    s = _svc(params={"backtest": {"initial_capital": 2e7}})
    book = SimpleNamespace(index_bars=[1], index_closes=[2], asset_closes={"a": [3]})

    async def _load_book(day):
        return book

    monkeypatch.setattr(ss, "load_book_market_inputs", _load_book)
    monkeypatch.setattr(ss, "positions_to_weights_frame", lambda pos, cap: pd.DataFrame([{"code": "600000", "weight": 0.1}]))

    # use_qmt=False
    ctx = asyncio.run(s._load_execution_context("2026-01-05", use_qmt=False))
    assert ctx["total_capital"] == 2e7 and ctx["current_positions"] is None
    assert ctx["index_bars"] == [1] and ctx["index_closes"] == [2] and ctx["asset_closes"] == {"a": [3]}

    # QMT 成功
    import sys
    import types

    class _Client:
        def get_account_info(self):
            return SimpleNamespace(total_value=500000.0)

        def get_positions(self):
            return [{"code": "600000"}]

    factory = SimpleNamespace(create=lambda: _Client())
    fake_mod = types.ModuleType("zstock.order_management.broker")
    fake_mod.QMTClientFactory = factory
    monkeypatch.setitem(sys.modules, "zstock.order_management.broker", fake_mod)
    ctx2 = asyncio.run(s._load_execution_context("2026-01-05", use_qmt=True))
    assert ctx2["total_capital"] == 500000.0 and ctx2["current_positions"] is not None

    # QMT total_value 为 0 → 保留默认资金
    class _ClientZero(_Client):
        def get_account_info(self):
            return SimpleNamespace(total_value=0)

    fake_mod.QMTClientFactory = SimpleNamespace(create=lambda: _ClientZero())
    ctx3 = asyncio.run(s._load_execution_context("2026-01-05", use_qmt=True))
    assert ctx3["total_capital"] == 2e7

    # 异常：strict=False 退化；strict=True 抛错
    def _boom():
        raise RuntimeError("qmt down")

    fake_mod.QMTClientFactory = SimpleNamespace(create=_boom)
    ctx4 = asyncio.run(s._load_execution_context("2026-01-05", use_qmt=True, strict=False))
    assert ctx4["total_capital"] == 2e7 and ctx4["current_positions"] is None
    with pytest.raises(RuntimeError, match="无法获取 QMT 持仓/资金"):
        asyncio.run(s._load_execution_context("2026-01-05", use_qmt=True, strict=True))


def test_extract_meta_and_frames_helpers():
    df = pd.DataFrame([
        {"code": "600000", "signal_type": "buy", "rank": np.int64(1),
         "final_score": np.float64(0.5), "market_grade": "green", "position_scale": 0.8},
        {"code": "000001", "signal_type": "hold", "rank": 2, "final_score": float("nan")},
    ])
    df.attrs = {"top_k": 5}
    meta = StrategySignalService._extract_signal_meta(df, "2026-01-05", "precomputed")
    assert meta["top_k"] == 5 and meta["buy_count"] == 1 and meta["position_scale"] == 0.8
    assert meta["universe_count"] == 2 and meta["trade_date"] == "2026-01-05"

    # position_scale 列非法 → 用 attrs 默认
    df_bad = pd.DataFrame([{"code": "x", "position_scale": "bad"}])
    df_bad.attrs = {"position_scale": 0.5}
    meta2 = StrategySignalService._extract_signal_meta(df_bad, "d", "s")
    assert meta2["position_scale"] == 0.5 and meta2["top_k"] == 1
    meta3 = StrategySignalService._extract_signal_meta(pd.DataFrame(), "d", "s")
    assert meta3["position_scale"] == 1.0 and meta3["buy_count"] == 0

    assert StrategySignalService._filter_buy(None).empty
    assert StrategySignalService._filter_buy(pd.DataFrame()).empty
    assert len(StrategySignalService._filter_buy(df)) == 1
    no_buy = pd.DataFrame([{"code": "x", "signal_type": "hold"}])
    # P2-12：有 signal_type 列就严格按 buy 过滤，零 buy 返回空表（不回落全量）
    assert StrategySignalService._filter_buy(no_buy).empty
    assert StrategySignalService._extract_signal_meta(no_buy, "d", "s")["buy_count"] == 0
    no_col = pd.DataFrame([{"code": "x"}])
    assert len(StrategySignalService._filter_buy(no_col)) == 1

    assert StrategySignalService._dataframe_to_records(None) == []
    assert StrategySignalService._dataframe_to_records(pd.DataFrame()) == []
    recs = StrategySignalService._dataframe_to_records(df)
    assert recs[0]["code"] == "600000" and recs[0]["rank"] == 1 and recs[0]["final_score"] == 0.5
    assert recs[1]["final_score"] is None

    assert StrategySignalService._holdings_to_records(None) == []
    assert StrategySignalService._holdings_to_records(pd.DataFrame()) == []
    hdf = pd.DataFrame([{"code": "600000", "weight": np.float64(0.5)}, {"code": "000001", "weight": float("nan")}])
    h = StrategySignalService._holdings_to_records(hdf)
    assert h[0]["weight"] == 0.5 and h[1]["weight"] is None


def test_get_daily_signals(monkeypatch):
    signals = pd.DataFrame([
        {"code": "600000", "signal_type": "buy", "final_score": 0.5},
        {"code": "000001", "signal_type": "hold", "final_score": 0.1},
    ])
    summary = {
        "status": "success", "book_state": "attack", "book_regime": "r",
        "book_detail": {}, "market_grade": "green", "effective_top_k": 1,
        "reduce_only": False, "position_scale": 0.9, "volatility_regime": "normal",
        "attack_idle": False, "book_rebalance_skipped": False, "statistics": {},
        "results": {"final_holdings": pd.DataFrame([{"code": "600000", "weight": 0.5}])},
    }
    pipe = _Pipe(signals=signals, summary=summary)
    s = _svc(pipe)
    out = asyncio.run(s.get_daily_signals("2026-01-05"))
    assert out["meta"]["source"] == "precomputed" and len(out["buy_signals"]) == 1
    assert "watch_signals" not in out and "targets" not in out

    # include_watch（有/无 signal_type 列）
    out_w = asyncio.run(s.get_daily_signals("2026-01-05", include_watch=True))
    assert len(out_w["watch_signals"]) == 1
    pipe.signals = pd.DataFrame([{"code": "600000", "final_score": 0.5}])
    out_w2 = asyncio.run(s.get_daily_signals("2026-01-05", include_watch=True))
    assert len(out_w2["watch_signals"]) == 1

    # ValueError 且 prefer_precomputed=True → 回退 live
    pipe2 = _Pipe(signals=signals, compute_errors=[ValueError("precomputed missing"), None])
    s2 = _svc(pipe2)
    out2 = asyncio.run(s2.get_daily_signals("2026-01-05"))
    assert out2["meta"]["source"] == "live"
    assert [c[2] for c in pipe2.calls if c[0] == "compute"] == [True, False]

    # prefer_precomputed=False 时不吞错
    pipe3 = _Pipe(compute_errors=[ValueError("live fail")])
    with pytest.raises(ValueError, match="live fail"):
        asyncio.run(_svc(pipe3).get_daily_signals("2026-01-05", prefer_precomputed=False))

    # include_targets
    monkeypatch.setattr(s, "_load_runtime_config", lambda override=None: {"cfg": 1})

    async def _exec_ctx(day, **kw):
        return {"current_positions": "pos", "total_capital": 123.0,
                "index_bars": [1], "index_closes": [2], "asset_closes": {"a": [3]}}

    monkeypatch.setattr(s, "_load_execution_context", _exec_ctx)
    # signals 要带 buy 列以通过 pipeline_summary
    pipe.signals = signals
    out3 = asyncio.run(s.get_daily_signals("2026-01-05", include_targets=True, use_qmt=False,
                                           require_qmt_context=True))
    assert out3["pipeline_summary"]["status"] == "success"
    assert out3["targets"] == [{"code": "600000", "weight": 0.5}]
    assert out3["meta"]["source"] == "precomputed"


def test_market_day_and_shadow_targets(monkeypatch):
    from test.store_fakes import FakeMarketStore

    market = FakeMarketStore()
    market.ohlcv.append({"code": "399300", "period": "D", "trade_date": "2026-12-20", "close": 3990.0})
    market.install(monkeypatch)
    s = _svc()
    assert asyncio.run(s._latest_market_day()) == "2026-12-20"

    from zstock.data_management.stores import market_store

    async def _empty(_period="D", before=None):
        return ""

    monkeypatch.setattr(market_store, "latest_trade_date", _empty)
    assert asyncio.run(s._latest_market_day()) == ""

    from web.backend.job_scripts import _base

    snapshot = {
        "signal_trade_date": "2026-12-19", "trade_date": "2026-12-20",
        "market_grade": "green", "book_state": "attack", "volatility_regime": "normal",
        "holdings": [{"code": "600000", "weight": "0.5"}, {"code": "", "weight": 0.1}, {"code": "000001"}],
    }
    monkeypatch.setattr(_base, "load_shadow_for_calendar_day",
                        lambda day, require_non_empty_holdings=True: (snapshot, ""))

    async def _latest():
        return "2026-12-19"

    monkeypatch.setattr(s, "_latest_market_day", _latest)
    frame, payload = asyncio.run(s._targets_from_shadow_snapshot("2026-12-20"))
    assert list(frame["code"]) == ["600000", "000001"]
    assert payload["meta"]["source"] == "shadow" and payload["meta"]["signal_trade_date"] == "2026-12-19"
    assert payload["shadow_snapshot"] is snapshot and payload["targets"][0]["weight"] == 0.5

    # 错误分支
    monkeypatch.setattr(_base, "load_shadow_for_calendar_day",
                        lambda day, require_non_empty_holdings=True: (snapshot, "快照缺失"))
    with pytest.raises(ValueError, match="拒绝真实下单"):
        asyncio.run(s._targets_from_shadow_snapshot("2026-12-20"))

    # signal 日落后于行情日
    monkeypatch.setattr(_base, "load_shadow_for_calendar_day",
                        lambda day, require_non_empty_holdings=True: (snapshot, ""))
    async def _latest_later():
        return "2026-12-21"
    monkeypatch.setattr(s, "_latest_market_day", _latest_later)
    with pytest.raises(ValueError, match="落后于全市场最新行情日"):
        asyncio.run(s._targets_from_shadow_snapshot("2026-12-20"))


def test_execute_orders(monkeypatch, tmp_path):
    from web.backend.job_scripts import _base
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "attach_file_log", lambda name: tmp_path / f"{name}.log")
    s = _svc()

    async def _targets(day):
        return pd.DataFrame([{"code": "600000", "weight": 0.5}]), {"meta": {"source": "shadow"}}

    monkeypatch.setattr(s, "_targets_from_shadow_snapshot", _targets)
    exec_calls = []

    class _Pipe:
        async def execute_full_pipeline(self, **kw):
            exec_calls.append(kw)
            return {"status": "ok"}

    monkeypatch.setattr(_base, "pipeline_for_shadow_live_submit", lambda: _Pipe())
    out = asyncio.run(s.execute_orders("2026-12-20"))
    assert out["execution"] == {"status": "ok"} and out["signals"]["meta"]["source"] == "shadow"
    assert out["log_file"].endswith("order_execute.log")
    assert exec_calls[0]["strategy"] == _base.SHADOW_LIVE_SUBMIT_STRATEGY

    # 失败时记录并重抛
    async def _fail(day):
        raise ValueError("bad shadow")

    monkeypatch.setattr(s, "_targets_from_shadow_snapshot", _fail)
    with pytest.raises(ValueError, match="bad shadow"):
        asyncio.run(s.execute_orders("2026-12-20"))


def test_validate_consistency(monkeypatch):
    bt = pd.DataFrame([
        {"code": "600000", "signal_type": "buy", "rank": 1, "final_score": 0.5},
    ])
    bt.attrs = {"market_grade": "green", "top_k": 1, "position_scale": 1.0}
    api = bt.copy()
    api.attrs = dict(bt.attrs)
    hold = pd.DataFrame([{"code": "600000", "weight": 0.5}])
    summary = {"status": "success", "book_state": "attack", "market_grade": "green",
               "effective_top_k": 1, "reduce_only": False, "position_scale": 1.0,
               "results": {"final_holdings": hold}}
    pipe = _Pipe(signals=bt, summary=summary)
    s = _svc(pipe)
    monkeypatch.setattr(s, "_load_runtime_config", lambda override=None: {"cfg": 1})

    async def _ctx(day, **kw):
        return {"index_bars": [1], "index_closes": [2], "asset_closes": {"a": [3]}}

    monkeypatch.setattr(s, "_load_execution_context", _ctx)
    # 让 score_signals / compute_signals 返回 api 版本一致
    out = asyncio.run(s.validate_consistency("2026-01-05", include_pipeline=False))
    assert out["consistent"] is True and out["checks"]["signals_backtest_vs_api"]["passed"] is True
    assert "pipeline_precomputed_vs_generator" not in out["checks"]
    assert out["strategy_version"] == "v"

    out2 = asyncio.run(s.validate_consistency("2026-01-05", include_pipeline=True))
    assert out2["checks"]["pipeline_precomputed_vs_generator"]["passed"] is True

    # 制造差异：score_signals 返回不同 score，execute 第二次返回不同 summary
    bt2 = pd.DataFrame([
        {"code": "600000", "signal_type": "buy", "rank": 1, "final_score": 0.9},
    ])
    bt2.attrs = {"market_grade": "red", "top_k": 2, "position_scale": 0.5}
    pipe.signals = bt2

    async def _score_orig(td):
        return bt

    pipe.score_signals = _score_orig
    calls = {"n": 0}

    async def _exec(**kw):
        calls["n"] += 1
        if calls["n"] == 2:
            return {**summary, "status": "error", "position_scale": "bad",
                    "results": {"final_holdings": pd.DataFrame([{"code": "000001", "weight": 0.9}])}}
        return summary

    pipe.execute_full_pipeline = _exec
    out3 = asyncio.run(s.validate_consistency("2026-01-05", include_pipeline=True))
    assert out3["consistent"] is False
    fields = {d["field"] for d in out3["diffs"]}
    assert "attrs.market_grade" in fields and "pipeline.status" in fields
    assert "pipeline.final_holdings.codes" in fields


def test_compare_signal_frames():
    bt = pd.DataFrame([
        {"code": "600000", "signal_type": "buy", "rank": 1, "final_score": 0.5,
         "dragon_score": 1.0, "force_composite_score": "a"},
        {"code": "000001", "signal_type": "hold", "rank": 2, "final_score": 0.2,
         "dragon_score": None, "force_composite_score": "b"},
        {"code": "000003", "signal_type": "buy", "rank": 3, "final_score": 0.1,
         "dragon_score": 2.0, "force_composite_score": "c"},
    ])
    bt.attrs = {"market_grade": "green", "top_k": 2, "position_scale": 1.0}
    api = pd.DataFrame([
        {"code": "600000", "signal_type": "buy", "rank": 2, "final_score": 0.6,
         "dragon_score": 1.0, "force_composite_score": "x"},
        {"code": "000002", "signal_type": "hold", "rank": 2, "final_score": 0.2,
         "dragon_score": None, "force_composite_score": "b"},
    ])
    api.attrs = {"market_grade": "red", "top_k": 3, "position_scale": 0.5}
    diffs = StrategySignalService._compare_signal_frames(bt, api, score_tolerance=1e-6)
    fields = {d["field"] for d in diffs}
    assert "attrs.market_grade" in fields and "attrs.top_k" in fields
    assert "attrs.position_scale" in fields and "buy_codes" in fields
    assert "600000.rank" in fields and "600000.final_score" in fields
    # 非数值比较
    assert "600000.force_composite_score" in fields
    # 无 code 列提前返回
    diffs2 = StrategySignalService._compare_signal_frames(
        bt.drop(columns=["code"]), api.drop(columns=["code"]), score_tolerance=1e-6)
    assert all(d["field"].startswith("attrs.") or d["field"] == "buy_codes" for d in diffs2)

    # attrs 缺失时用列回退；position_scale 非数值走 except
    df1 = pd.DataFrame([{"code": "600000", "market_grade": "green", "top_k": 1, "position_scale": "x"}])
    df2 = pd.DataFrame([{"code": "600000", "market_grade": "green", "top_k": 1, "position_scale": "y"}])
    df1.attrs = {"position_scale": "x"}
    df2.attrs = {"position_scale": "y"}
    df1.attrs = {"position_scale": "x"}
    df2.attrs = {"position_scale": "y"}
    diffs3 = StrategySignalService._compare_signal_frames(df1, df2, score_tolerance=1e-6)
    assert [d["field"] for d in diffs3] == ["attrs.position_scale"]

    # 相同 → 无差异
    same = pd.DataFrame([{"code": "600000", "signal_type": "buy", "rank": 1, "final_score": 0.5}])
    same.attrs = {"market_grade": "green", "top_k": 1, "position_scale": 1.0}
    assert StrategySignalService._compare_signal_frames(same, same.copy(), score_tolerance=1e-6) == []


def test_compare_pipeline_summaries():
    hold = pd.DataFrame([{"code": "600000", "weight": 0.5}])
    base = {"status": "ok", "book_state": "attack", "market_grade": "green",
            "effective_top_k": 1, "reduce_only": False, "position_scale": 1.0,
            "results": {"final_holdings": hold}}
    assert StrategySignalService._compare_pipeline_summaries(base, dict(base), weight_tolerance=1e-6) == []

    api = {**base, "status": "error", "book_state": "defense", "market_grade": "red",
           "effective_top_k": 2, "reduce_only": True, "position_scale": 0.5,
           "results": {"final_holdings": pd.DataFrame([{"code": "600000", "weight": 0.9}])}}
    diffs = StrategySignalService._compare_pipeline_summaries(base, api, weight_tolerance=1e-6)
    fields = {d["field"] for d in diffs}
    assert "pipeline.status" in fields and "pipeline.book_state" in fields
    assert "pipeline.market_grade" in fields and "pipeline.effective_top_k" in fields
    assert "pipeline.reduce_only" in fields and "pipeline.position_scale" in fields
    assert "pipeline.weight.600000" in fields

    # 持仓代码不同 → 直接返回
    api2 = {**base, "results": {"final_holdings": pd.DataFrame([{"code": "000001", "weight": 0.5}])}}
    d2 = StrategySignalService._compare_pipeline_summaries(base, api2, weight_tolerance=1e-6)
    assert d2[0]["field"] == "pipeline.final_holdings.codes"

    # 空持仓
    empty = {**base, "results": {"final_holdings": pd.DataFrame()}}
    assert StrategySignalService._compare_pipeline_summaries(empty, empty, weight_tolerance=1e-6) == []

    # position_scale 非数值
    s1 = {**base, "position_scale": "x"}
    s2 = {**base, "position_scale": "y"}
    d3 = StrategySignalService._compare_pipeline_summaries(s1, s2, weight_tolerance=1e-6)
    assert [d["field"] for d in d3] == ["pipeline.position_scale"]
