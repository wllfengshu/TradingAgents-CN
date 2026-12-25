"""web.backend.routers.data 剩余分支 UT：产物读取/转换与 /trigger 全 action。"""
from __future__ import annotations

import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from web.backend import job_persist
from web.backend import manual_task_runs
from web.backend.routers import data


def _pkg(name):
    return importlib.import_module(name)


def _fake_mod(monkeypatch, fullname, **attrs):
    import types
    mod = types.ModuleType(fullname)
    for k, v in attrs.items():
        setattr(mod, k, v)
    monkeypatch.setitem(sys.modules, fullname, mod)
    # `from pkg import sub` 优先取父包上的属性；如果全量测试里此前已导入过
    # 真实子模块，只替换 sys.modules 不生效，会误跑真实模块（连 Mongo/发网络请求）。
    if "." in fullname:
        parent_name, leaf = fullname.rsplit(".", 1)
        parent = sys.modules.get(parent_name)
        if parent is not None:
            monkeypatch.setattr(parent, leaf, mod, raising=False)
    return mod


def test_default_range_and_attach_log(monkeypatch, tmp_path):
    s, e = data._default_range(0)
    assert s <= e

    import zstock.common.logging_setup as ls

    calls = {"day": [], "script": [], "reset_day": [], "reset_script": []}
    monkeypatch.setattr(ls, "attach_file_log", lambda name: tmp_path / f"{name}.log")
    monkeypatch.setattr(ls, "default_log_path", lambda name, **kw: tmp_path / f"{name}.log")
    monkeypatch.setattr(ls, "set_active_log_day", lambda d: calls["day"].append(d) or "dtok")
    monkeypatch.setattr(ls, "set_active_log_script", lambda n: calls["script"].append(n) or "stok")
    monkeypatch.setattr(ls, "reset_active_log_day", lambda tok: calls["reset_day"].append(tok))
    monkeypatch.setattr(ls, "reset_active_log_script", lambda tok: calls["reset_script"].append(tok))
    monkeypatch.setattr(data.job_store, "log", lambda jid, line: None)

    job = SimpleNamespace(id="j1")

    async def _dict_dispatch(job):
        return {"ok": True}

    async def _dict_with_log(job):
        return {"log_file": "own"}

    async def _raw(job):
        return "raw"

    async def _boom(job):
        raise RuntimeError("dispatch fail")

    out = asyncio.run(data._attach_log_and_run(job, "ohlcv", _dict_dispatch))
    assert out["ok"] is True and out["log_file"].endswith("sync_ohlcv.log")
    out2 = asyncio.run(data._attach_log_and_run(job, "ohlcv", _dict_with_log))
    assert out2["log_file"] == "own"
    assert asyncio.run(data._attach_log_and_run(job, "x", _raw)) == "raw"

    # 所有手动动作都设置 active log script；普通动作不设置 day
    assert calls["script"] == ["sync_ohlcv", "sync_ohlcv", "data_x"]
    assert calls["day"] == []
    assert calls["reset_script"] == ["stok", "stok", "stok"]
    assert calls["reset_day"] == []

    # 手动任务 + trade_date：设置并恢复 day/script token
    out3 = asyncio.run(data._attach_log_and_run(job, "task_nightly", _dict_dispatch, trade_date="2026-12-18"))
    assert out3["log_file"].endswith("nightly_2000.log")
    assert calls["day"] == ["2026-12-18"]
    assert calls["script"] == ["sync_ohlcv", "sync_ohlcv", "data_x", "nightly_2000"]
    assert calls["reset_day"] == ["dtok"]
    assert calls["reset_script"] == ["stok", "stok", "stok", "stok"]

    # 异常时也恢复 token
    with pytest.raises(RuntimeError):
        asyncio.run(data._attach_log_and_run(job, "task_premarket", _boom, trade_date="2026-12-18"))
    assert calls["day"] == ["2026-12-18", "2026-12-18"]
    assert calls["script"][-1] == "premarket_0800"
    assert len(calls["reset_day"]) == 2 and len(calls["reset_script"]) == 5


def test_run_nightly_range_no_precompute(monkeypatch):
    np_mod = _pkg("zstock.data_management.script")
    parsed = {}

    def _parse_args(argv):
        args = SimpleNamespace(argv=list(argv), errors=[], start=None, sync_days=15)
        parsed["last"] = args
        return args

    codes = {}

    async def _run_nightly(args):
        day = args.argv[1]
        res = codes.get(day, 0)
        if res != 0:
            args.errors = ["step fail"] if res == 1 else []
        return res

    _fake_mod(monkeypatch, "zstock.data_management.script.nightly_pipeline",
              _parse_args=_parse_args, run_nightly=_run_nightly)

    class _Col:
        def __init__(self, days):
            self.days = days

        async def distinct(self, key, q):
            return self.days

    class _DB:
        def __init__(self, days):
            self.days = days

        def __getitem__(self, name):
            return _Col(self.days)

    # 无交易日
    with pytest.raises(RuntimeError, match="没有交易日行情"):
        asyncio.run(data.run_nightly_range_no_precompute("2026-12-01", "2026-12-05", db=_DB([])))

    logs = []
    db = _DB(["2026-12-18", "2026-12-17"])
    codes["2026-12-18"] = 0
    codes["2026-12-17"] = 1
    out = asyncio.run(data.run_nightly_range_no_precompute(
        "2026-12-17", "2026-12-18", db=db, log=logs.append))
    assert out["ok"] is False and out["trade_days"] == 2 and out["succeeded"] == 1
    assert out["failed_days"] == [{"trade_date": "2026-12-17", "errors": "step fail"}]
    assert any("夜跑完成" in x for x in logs) and any("夜跑失败" in x for x in logs)

    # 退出码非 0 且无 errors 明细
    codes["2026-12-17"] = 2
    out2 = asyncio.run(data.run_nightly_range_no_precompute("2026-12-17", "2026-12-18", db=db))
    assert out2["failed_days"][0]["errors"] == "退出码 2"

    # db=None 走 get_database
    import zstock.common.utils.db_utils as db_utils
    monkeypatch.setattr(db_utils, "get_database", lambda: _DB(["2026-12-18"]))
    codes["2026-12-18"] = 0
    out3 = asyncio.run(data.run_nightly_range_no_precompute("2026-12-18", "2026-12-18"))
    assert out3["ok"] is True


def _write_run(root, run_id, kind, rows, png=True):
    d = root / run_id
    d.mkdir(parents=True)
    if kind == "light":
        header = "trade_date,grade,trend_gap,score\n"
        csv_name = "light_detection.csv"
    else:
        header = "trade_date,volatility_regime,regime_label,risk_scale\n"
        csv_name = "volatility_detection.csv"
    (d / csv_name).write_text(header + rows, encoding="utf-8")
    if png:
        (d / ("light_detection.png" if kind == "light" else "volatility_detection.png")).write_bytes(b"png")
    return d


def test_detector_artifacts(monkeypatch, tmp_path):
    root = tmp_path / "out"
    monkeypatch.setattr(data, "_STYLE_OUT", root)
    # 目录不存在
    with pytest.raises(HTTPException) as ei:
        asyncio.run(data.latest_light_run())
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException) as ei:
        asyncio.run(data.latest_volatility_run())
    assert ei.value.status_code == 404

    root.mkdir()
    (root / "not_a_run").mkdir()
    (root / "20261220_100000").mkdir()  # 无 CSV 跳过
    assert not any(p.name == "20261220_100000" for p in root.iterdir() if p.name.endswith(".log"))
    with pytest.raises(HTTPException):
        asyncio.run(data.latest_light_run())

    _write_run(root, "20261221_100000", "light",
               "2026-12-20,green,0.1,80\n2026-12-21,red,-0.2,30\n")
    _write_run(root, "20261222_100000", "light", "2026-12-22,yellow,0,50\n", png=False)
    _write_run(root, "20261221_110000", "vol",
               "2026-12-20,high,高,0.5\n2026-12-21,normal,常态,0.8\n")
    _write_run(root, "20261222_110000", "vol", "2026-12-22,low,低,0.9\n", png=False)

    light = asyncio.run(data.latest_light_run())
    assert light["run_id"] == "20261222_100000" and light["plot_name"] is None
    assert light["total_days"] == 1 and light["latest"]["grade"] == "yellow"
    assert light["grade_counts"]["yellow"] == 1
    # 新的目录无 CSV 时跳过 → 用旧目录；同时覆盖另一份 CSV 的 png 存在
    (root / "20261222_100000" / "light_detection.csv").unlink()
    light2 = asyncio.run(data.latest_light_run())
    assert light2["run_id"] == "20261221_100000" and light2["plot_name"] == "light_detection.png"
    assert light2["grade_counts"] == {"green": 1, "yellow": 0, "red": 1}
    assert len(light2["preview"]) == 2

    vol = asyncio.run(data.latest_volatility_run())
    assert vol["run_id"] == "20261222_110000" and vol["plot_name"] is None
    (root / "20261222_110000" / "volatility_detection.csv").unlink()
    vol2 = asyncio.run(data.latest_volatility_run())
    assert vol2["run_id"] == "20261221_110000"
    assert vol2["regime_counts"] == {"low": 0, "normal": 1, "high": 1}
    assert vol2["latest"]["volatility_regime"] == "normal"

    # CSV 读取异常 → 500
    bad_dir = root / "20261223_100000"
    (bad_dir).mkdir()
    (bad_dir / "light_detection.csv").write_bytes(b"\xff\xfe\x00bad")
    # 写一个 utf-8-sig 读取必定抛错的目录名文件？直接 monkeypatch csv 打开失败更稳
    import csv as csv_mod
    orig_reader = csv_mod.DictReader

    def _boom(*a, **k):
        raise RuntimeError("csv parse fail")
    csv_mod.DictReader = _boom
    try:
        with pytest.raises(HTTPException) as ei:
            asyncio.run(data.latest_light_run())
        assert ei.value.status_code == 500
        with pytest.raises(HTTPException) as ei:
            asyncio.run(data.latest_volatility_run())
        assert ei.value.status_code == 500
    finally:
        csv_mod.DictReader = orig_reader

    # artifact 路由
    resp = asyncio.run(data.light_run_artifact("20261221_100000", "light_detection.csv"))
    assert isinstance(resp, data.FileResponse)
    resp_png = asyncio.run(data.volatility_run_artifact("20261221_110000", "volatility_detection.png"))
    assert isinstance(resp_png, data.FileResponse)
    for rid, fn, mod in [
        ("bad", "light_detection.csv", data.light_run_artifact),
        ("20261221_100000", "other.txt", data.light_run_artifact),
        ("bad", "volatility_detection.csv", data.volatility_run_artifact),
        ("20261221_110000", "other.txt", data.volatility_run_artifact),
    ]:
        with pytest.raises(HTTPException) as ei:
            asyncio.run(mod(rid, fn))
        assert ei.value.status_code == 400
    with pytest.raises(HTTPException) as ei:
        asyncio.run(data.light_run_artifact("20991231_000000", "light_detection.csv"))
    assert ei.value.status_code == 404
    with pytest.raises(HTTPException) as ei:
        asyncio.run(data.volatility_run_artifact("20991231_000000", "volatility_detection.csv"))
    assert ei.value.status_code == 404


def test_collection_stats(monkeypatch):
    class _Col:
        def __init__(self, mode):
            self.mode = mode

        async def estimated_document_count(self):
            if self.mode == "raise_est":
                raise RuntimeError("est")
            return 2

        async def count_documents(self, q):
            return 4

        async def find_one(self, *a, **k):
            if self.mode == "raise_one":
                raise RuntimeError("one")
            return {"trade_date": "2026-12-20"} if self.mode in ("ok", "raise_est") else None

    class _DB:
        def __getitem__(self, name):
            if name == data._WATCH[0]:
                return _Col("raise_est")
            if name == data._WATCH[1]:
                return _Col("raise_one")
            if name == data._WATCH[2]:
                return _Col("none")
            return _Col("ok")

    out = asyncio.run(data.collection_stats(db=_DB()))
    by = {r["collection"]: r for r in out["items"]}
    assert len(out["items"]) == len(data._WATCH)
    assert by[data._WATCH[0]]["count"] == 4 and by[data._WATCH[0]]["latest_trade_date"] == "2026-12-20"
    assert by[data._WATCH[1]]["latest_trade_date"] is None
    assert by[data._WATCH[2]]["latest_trade_date"] is None


def _setup_trigger(monkeypatch, tmp_path):
    import zstock.common.logging_setup as ls

    monkeypatch.setattr(ls, "attach_file_log", lambda name: tmp_path / f"{name}.log")
    monkeypatch.setattr(ls, "set_active_log_day", lambda d: "dtok")
    monkeypatch.setattr(ls, "set_active_log_script", lambda n: "stok")
    monkeypatch.setattr(ls, "reset_active_log_day", lambda tok: None)
    monkeypatch.setattr(ls, "reset_active_log_script", lambda tok: None)

    captured = {}

    async def fake_run(kind, factory, message="", **kw):
        job = SimpleNamespace(id="j1", status="running", params=kw.get("params") or {}, logs=[])
        captured.update(kind=kind, message=message, kw=kw, job=job)
        job.result = await factory(job)
        return job

    monkeypatch.setattr(data.job_store, "run", fake_run)
    monkeypatch.setattr(data.job_store, "log", lambda jid, line: None)
    return captured


def test_trigger_sync_simple_actions(monkeypatch, tmp_path):
    captured = _setup_trigger(monkeypatch, tmp_path)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(data.trigger_sync(data.TriggerBody(action="bogus")))
    assert ei.value.status_code == 400

    # 手动任务 action
    async def _manual(action, end):
        return {"ok": True, "action": action, "end": end}

    monkeypatch.setattr(manual_task_runs, "run_manual_task", _manual)
    out = asyncio.run(data.trigger_sync(data.TriggerBody(action="task_nightly", end="2026-12-18")))
    assert out["job_id"] == "j1" and captured["kw"]["isolated"] is True
    assert captured["kw"]["params"]["trade_date"] == "2026-12-18"
    assert captured["message"].endswith("结束日 2026-12-18")
    assert captured["kind"] == "data:task_nightly"

    # ohlcv
    data_pkg = _pkg("zstock.data_management.script")
    seen = {}

    async def _sync_main(argv):
        seen["ohlcv"] = argv

    _fake_mod(monkeypatch, "zstock.data_management.script.sync_ohlcv", main=_sync_main)
    asyncio.run(data.trigger_sync(data.TriggerBody(action="ohlcv_5m", start="2026-12-01", end="2026-12-10")))
    assert seen["ohlcv"] == ["--freq", "5m", "--start", "2026-12-01", "--end", "2026-12-10"]
    assert captured["kw"]["params"]["freq"] == "5m"
    assert captured["kw"]["params"]["start"] == "2026-12-01"

    asyncio.run(data.trigger_sync(data.TriggerBody(action="ohlcv_index", end="2026-12-10")))
    assert seen["ohlcv"][0] == "--index-only" and seen["ohlcv"][2] == "1d"

    # capital_flow
    async def _cap(start, end):
        seen["cap"] = (start, end)
        return 7

    _fake_mod(monkeypatch, "zstock.data_management.script.sync_capital_flow", sync_capital_flow_range=_cap)
    asyncio.run(data.trigger_sync(data.TriggerBody(action="capital_flow", start="2026-12-01", end="2026-12-02")))
    assert seen["cap"] == ("2026-12-01", "2026-12-02")

    # lhb
    async def _lhb(start, end):
        return {"ok": True, "range": [start, end]}

    _fake_mod(monkeypatch, "zstock.data_management.script.sync_lhb", sync_lhb_range=_lhb)
    asyncio.run(data.trigger_sync(data.TriggerBody(action="lhb", start="2026-12-01", end="2026-12-02")))
    assert captured["job"].result["range"] == ["2026-12-01", "2026-12-02"]

    # precompute
    fp_pkg = _pkg("zstock.factor_management.script")
    got = {}

    class _Svc:
        async def precompute_date_range(self, start, end, lookback_days=0):
            got["pc"] = (start, end, lookback_days)
            return {"ok": True}

    _fake_mod(monkeypatch, "zstock.factor_management.script.precompute_factors", FactorPrecomputeService=_Svc)
    asyncio.run(data.trigger_sync(data.TriggerBody(action="precompute", start="2026-12-01", end="2026-12-02", lookback=30)))
    assert got["pc"] == ("2026-12-01", "2026-12-02", 30)
    assert captured["kw"]["params"]["start"] == "2026-12-01"

    # nightly
    seen_n = {}

    async def _nightly_range(start, end, **kw):
        seen_n.update(start=start, end=end, **kw)
        return {"ok": True}

    monkeypatch.setattr(data, "run_nightly_range_no_precompute", _nightly_range)
    asyncio.run(data.trigger_sync(data.TriggerBody(action="nightly", start="2026-12-01", end="2026-12-02")))
    assert seen_n["start"] == "2026-12-01" and seen_n["end"] == "2026-12-02"
    assert callable(seen_n["log"])

    # light / volatility detectors
    async def _light(start, end, plot=False, init_db=True):
        return {"grade_counts": {"green": 2}, "total_days": 2, "run_id": "r1"}

    async def _vol(start, end, plot=False, init_db=True):
        return {"regime_counts": {"high": 1}, "total_days": 1, "run_id": "r2"}

    sm_pkg = _pkg("zstock.strategy_management.script")
    _fake_mod(monkeypatch, "zstock.strategy_management.script.run_light_detector", run_light_detection=_light)
    _fake_mod(monkeypatch, "zstock.strategy_management.script.run_volatility_detector", run_volatility_detection=_vol)
    asyncio.run(data.trigger_sync(data.TriggerBody(action="light_detector", end="2026-12-10", plot=True)))
    assert captured["kw"]["params"]["start"] == "2026-11-10"
    assert captured["kw"]["params"]["end"] == "2026-12-10"
    lr = captured["job"].result
    assert lr["log_file"].endswith("run_light_detector.log")
    asyncio.run(data.trigger_sync(data.TriggerBody(action="volatility_detector", start="2026-12-01", end="2026-12-10")))
    assert captured["job"].result["run_id"] == "r2"


def test_trigger_sync_overnight_and_factor_eval(monkeypatch, tmp_path):
    captured = _setup_trigger(monkeypatch, tmp_path)
    sm_pkg = _pkg("zstock.strategy_management.script")

    class _Parser:
        def parse_args(self, argv):
            return SimpleNamespace(argv=argv)

    ov_state = {"code": 0}

    async def _async_main(args):
        return ov_state["code"]

    _fake_mod(monkeypatch, "zstock.strategy_management.script.overnight_backtest",
              build_parser=lambda: _Parser(), async_main=_async_main)
    asyncio.run(data.trigger_sync(data.TriggerBody(
        action="overnight_backtest", end="2026-12-10", skip_precompute=True,
        skip_eval=True, skip_grid=True, plot=True, eval_year=2024,
        max_combinations=5, space="wide", period=3)))
    assert captured["kw"]["isolated"] is True
    ov_state["code"] = 2
    with pytest.raises(RuntimeError, match="overnight_backtest 失败"):
        asyncio.run(data.trigger_sync(data.TriggerBody(action="overnight_backtest", end="2026-12-10")))

    # factor_eval
    jp = job_persist
    eval_calls = []

    async def _begin(**kw):
        eval_calls.append(("begin", kw))
        return "eid1"

    async def _update(eid, **kw):
        eval_calls.append(("update", eid, kw))

    async def _save(**kw):
        eval_calls.append(("save", kw))
        return kw.get("eval_id") or "new"

    monkeypatch.setattr(jp, "begin_factor_eval", _begin)
    monkeypatch.setattr(jp, "update_factor_eval", _update)
    monkeypatch.setattr(jp, "save_factor_eval", _save)
    monkeypatch.setattr(jp, "_jsonable", lambda x: x)

    universe_pkg = _pkg("zstock.strategy_management.strategy_section")
    _fake_mod(monkeypatch, "zstock.strategy_management.strategy_section.universe",
              normalize_universe_mode=lambda mode, default="funnel": mode,
              build_universe_by_date=lambda *a, **k: asyncio.sleep(0, result={"2026-12-01": ["000001"]}))

    fp_pkg = _pkg("zstock.factor_management.script")
    rows_state = {}

    class _FE:
        def __init__(self, **kw):
            self.kw = kw
            rows_state["init"] = kw

        @staticmethod
        def year_eval_window(y, today=None):
            return (f"{y}-01-01", f"{y}-12-31")

        @staticmethod
        async def run_batch_years(years, **kw):
            out = {}
            for y in years:
                p = tmp_path / f"{y}.csv"
                if not p.exists():
                    p.write_text("field,layer,ic\nf1,sector,0.1\n", encoding="utf-8")
                out[str(y)] = str(p)
            out["missing"] = str(tmp_path / "nope.csv")
            out["empty"] = ""
            return out

        async def run(self, on_progress=None):
            await on_progress(row={"layer": "sector", "field": "f1"}, done=1, total=2, rows=[{"a": 1}])
            if rows_state.get("fail"):
                raise RuntimeError("eval boom")
            return [{"field": "f1"}]

    _fake_mod(monkeypatch, "zstock.factor_management.script.factor_evaluation", FactorEvaluation=_FE)

    class _U:
        pass

    monkeypatch.setattr(_U, "__module__", "x", raising=False)
    # 让参数对象 isinstance 校验通过：直接构造正常 TriggerBody
    out = asyncio.run(data.trigger_sync(data.TriggerBody(
        action="factor_eval", start="2026-12-01", end="2026-12-10", universe_mode="funnel")))
    assert out["job_id"] == "j1"
    kinds = [c[0] for c in eval_calls]
    assert kinds.count("begin") == 1 and kinds.count("save") == 1
    assert eval_calls[0][1]["start"] == "2026-12-01" and eval_calls[0][1]["total"] == 1
    assert captured["kw"]["params"]["universe_mode"] == "funnel"

    # error path
    rows_state["fail"] = True
    eval_calls.clear()
    with pytest.raises(RuntimeError, match="eval boom"):
        asyncio.run(data.trigger_sync(data.TriggerBody(
            action="factor_eval", start="2026-12-01", end="2026-12-10")))
    assert any(c[0] == "update" and c[2].get("status") == "error" for c in eval_calls)

    # years 批量 + layer/field 写入 params
    rows_state["fail"] = False
    eval_calls.clear()
    asyncio.run(data.trigger_sync(data.TriggerBody(
        action="factor_eval", years="2024,2025", end="2026-12-10",
        layer="sector", field="f1")))
    begins = [c for c in eval_calls if c[0] == "begin"]
    assert begins[0][1]["total"] == 2 and begins[0][1]["start"] == "2024-01-01"
    saved = [c for c in eval_calls if c[0] == "save"][0][1]
    assert len(saved["rows"]) == 2 and saved["rows"][0]["field"] == "f1"
    assert captured["kw"]["params"]["layer"] == "sector" and captured["kw"]["params"]["field"] == "f1"

    # market 层拒绝
    with pytest.raises(RuntimeError, match="market 层"):
        asyncio.run(data.trigger_sync(data.TriggerBody(
            action="factor_eval", layer="market", end="2026-12-10")))
