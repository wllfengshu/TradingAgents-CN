"""stockdb_utils 分支补测：纯函数边界、StockDbClient 支路、进程清理与超时收口。"""

from __future__ import annotations

import subprocess
import types
from datetime import date, datetime

import pandas as pd
import pytest

from zstock.common.utils import stockdb_utils as su


def test_normalize_bar_timestamp_datetime_strftime_and_fallback():
    assert su._normalize_bar_timestamp(date(2024, 1, 2)) == "2024-01-02"
    assert su._normalize_bar_timestamp(datetime(2024, 1, 2, 9, 35, 0)) == "2024-01-02 09:35:00"

    class BadStrftime:
        def strftime(self, fmt):
            raise ValueError("bad strftime")

        def __str__(self):
            return "2024-01-02"

    # strftime 异常时回退到 normalize_date 字符串解析
    assert su._normalize_bar_timestamp(BadStrftime()) == "2024-01-02"
    assert su._normalize_bar_timestamp("2024/01/02") == "2024-01-02"


def test_client_connect_loads_sdk_and_init():
    seen = {}

    class FakeSdk:
        def init(self, host, port):
            seen["init"] = (host, port)

    monkeypatch = pytest.MonkeyPatch()
    try:
        def fake_load(path):
            seen["path"] = path
            return FakeSdk()

        monkeypatch.setattr(su, "_load_sdk", fake_load)
        client = su.StockDbClient(pybao_dir="D:/fake/pybao", host="127.0.0.1", port=7899)
        assert client.connect() is True
        assert seen == {"path": "D:/fake/pybao", "init": ("127.0.0.1", 7899)}
    finally:
        monkeypatch.undo()


def test_get_bars_empty_symbols_and_index_branch(monkeypatch):
    client = su.StockDbClient(sdk=object())
    assert client.get_bars([], "2024-01-01", "2024-01-02") == {}
    monkeypatch.setattr(su, "_index_bars_frame", lambda sdk, code, start, end, freq: pd.DataFrame({"code": [code]}))
    out = client.get_bars(["399300"], "2024-01-01", "2024-01-02")
    assert out["399300"]["code"].iloc[0] == "399300"


def test_get_sector_rows_branches():
    class NoRd:
        pass

    with pytest.raises(su.StockDbError, match="无 rd"):
        su.StockDbClient(sdk=NoRd()).get_sector_rows()

    class EmptyRd:
        class Query:
            def do(self):
                return []

        def get(self, *a, **kw):
            return self.Query()

    class EmptySdk:
        rd = EmptyRd()

    assert su.StockDbClient(sdk=EmptySdk()).get_sector_rows() == []

    class MixedRd:
        class Query:
            def do(self):
                return [("板块:电力:801740.SL", {"name": "电力"}), {"code": "801741", "name": "煤炭"}, "ignore"]

        def get(self, *a, **kw):
            return self.Query()

    class MixedSdk:
        rd = MixedRd()

    rows = su.StockDbClient(sdk=MixedSdk()).get_sector_rows()
    assert rows == [
        {"key": "板块:电力:801740.SL", "name": "电力"},
        {"code": "801741", "name": "煤炭"},
    ]


def test_get_money_flow_branches():
    class NoRd:
        pass

    with pytest.raises(su.StockDbError, match="无 rd"):
        su.StockDbClient(sdk=NoRd()).get_money_flow(["600000"], "2024-01-01", "2024-01-02")

    class EmptyRd:
        def get(self, *a, **kw):
            return types.SimpleNamespace(do=lambda: None)

    class EmptySdk:
        rd = EmptyRd()

    client = su.StockDbClient(sdk=EmptySdk())
    assert client.get_money_flow([], "2024-01-01", "2024-01-02") == {}
    out = client.get_money_flow(["600000"], "2024-01-01", "2024-01-02")
    assert list(out["600000"].columns)

    class ListRd:
        def get(self, *a, **kw):
            return types.SimpleNamespace(
                do=lambda: [{"date": 20240102, "main_net": 10000.0}, "ignore"]
            )

    class ListSdk:
        rd = ListRd()

        def get_trade_days(self, start_date=None, end_date=None):
            return ["20240102"]

    out = su.StockDbClient(sdk=ListSdk()).get_money_flow(["600000"], "2024-01-01", "2024-01-02")
    assert out["600000"]["main_net"].iloc[0] == pytest.approx(1.0)

    class StrRd:
        def get(self, *a, **kw):
            return types.SimpleNamespace(do=lambda: "unexpected")

    class StrSdk:
        rd = StrRd()

        def get_trade_days(self, start_date=None, end_date=None):
            return ["20240102"]

    out = su.StockDbClient(sdk=StrSdk()).get_money_flow(["600000"], "2024-01-01", "2024-01-02")
    assert list(out["600000"].columns)


def test_redact_decode_and_compact_date():
    assert su._redact_argv(["--url", "http://x", "--secret", "top", "-run", "15:50"]) == [
        "--url", "http://x", "--secret", "***", "-run", "15:50",
    ]
    assert su._decode_output(None) == ""
    assert su._decode_output("文本") == "文本"
    assert su._decode_output("中文".encode("gbk")) == "中文"
    assert su._decode_output(b"\xff\xfe") == "\ufffd\ufffd"
    assert su._compact_date("2024-01-02") == "20240102"


def test_group_bars_and_as_records_edges():
    assert su._as_records(None) == []
    assert su._as_records([{"close": 1}, "bad"]) == [{"close": 1}]
    assert su._as_records(types.SimpleNamespace(to_dict=lambda orient=None: [{"a": 1}, 2])) == [{"a": 1}]
    assert su._as_records(object()) == []

    grouped = su._group_bars({"1": "not-a-list"}, ["000001"])
    assert grouped["000001"] == []
    grouped = su._group_bars({"bad-key": [{"close": 1}]}, ["000001"])
    assert grouped["000001"] == []
    assert su._group_bars([{"close": 1}], ["600000"]) == {"600000": [{"close": 1}]}

    frame = su._bars_frame("600000", ["ignore", {"close": 1.5, "trade_date": "bad"}])
    assert frame["code"].iloc[0] == "600000"


def test_billboard_akshare_missing_fn_and_empty(monkeypatch):
    monkeypatch.setattr("zstock.common.utils.akshare_utils._get_ak", lambda: object())
    with pytest.raises(su.StockDbError, match="无 stock_lhb_detail_em"):
        su._billboard_list_akshare("2026-12-01", "2026-12-09")

    monkeypatch.setattr(
        "zstock.common.utils.akshare_utils._get_ak",
        lambda: types.SimpleNamespace(stock_lhb_detail_em=lambda **kw: types.SimpleNamespace(empty=True)),
    )
    assert su._billboard_list_akshare("2026-12-01", "2026-12-09") == []


def test_index_bars_retry_exhausted(monkeypatch):
    monkeypatch.setattr(su.time, "sleep", lambda *_a, **_k: None)

    class Sdk:
        def normalize_code(self, code):
            return f"{code}.XSHE"

        def get_price(self, full_code, **kwargs):
            raise RuntimeError("still down")

    frame = su._index_bars_frame(Sdk(), "399300", "2026-12-08", "2026-12-09", "1d")
    assert frame.empty


def test_trade_days_local_extraction_and_fallback():
    class BadRd:
        def get_data(self, *a, **kw):
            raise RuntimeError("rd down")

    class BadSdk:
        rd = BadRd()

    # 本地抽取失败时改读 trade_calendar，不再按工作日凑日期
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        "zstock.data_management.stores.calendar_store.days_between",
        lambda start, end: ["2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"],
    )
    try:
        days = su._trade_days(BadSdk(), "2024-01-01", "2024-01-05")
    finally:
        monkeypatch.undo()
    assert days == ["20240102", "20240103", "20240104", "20240105"]

    class IntKeyRd:
        def get_data(self, *a, **kw):
            return {"1": [{"date": 20240102}, "ignore"], "bad": None}

    class IntKeySdk:
        rd = IntKeyRd()

    assert su._trade_days(IntKeySdk(), "2024-01-01", "2024-01-05") == ["20240102"]

    class ListRd:
        def get_data(self, *a, **kw):
            return [{"trade_date": "20240103"}, "ignore"]

    class ListSdk:
        rd = ListRd()

    assert su._trade_days(ListSdk(), "2024-01-01", "2024-01-05") == ["20240103"]


def test_num_field_and_empty_flow():
    assert su._num_field({"a": None, "b": "", "c": "bad", "d": "3.5"}, "a", "b", "c", "d") == 3.5
    assert su._num_field({}, "missing") == 0.0
    assert list(su._empty_flow().columns)


def test_stockdb_service_alive_and_process_running(monkeypatch):
    assert su.stockdb_service_alive("127.0.0.1", 1, timeout=0.01) is False

    import socket

    class FakeSock:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: FakeSock())
    assert su.stockdb_service_alive("127.0.0.1", 7899) is True

    class FakeOs:
        name = "posix"

    monkeypatch.setattr(su, "os", FakeOs())
    assert su._stockdb_service_process_running() is False

    class WinOs:
        name = "nt"

    monkeypatch.setattr(su, "os", WinOs())
    monkeypatch.setattr(
        su.subprocess, "run",
        lambda *a, **kw: types.SimpleNamespace(stdout=b"stockdb.exe   4321", stderr=b""),
    )
    assert su._stockdb_service_process_running() is True
    monkeypatch.setattr(su.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(OSError("no tasklist")))
    assert su._stockdb_service_process_running() is False


class _OsProxy:
    """只改写 os.name 的代理，便于覆盖 POSIX/Windows 分支而不破坏 os.path 等。"""

    def __init__(self, name):
        import os

        self._os = os
        self.name = name

    def __getattr__(self, key):
        return getattr(self._os, key)


def test_kill_process_tree_branches(monkeypatch):
    calls = []

    class AlreadyDone:
        pid = 1
        returncode = 0

        def poll(self):
            return 0

    su._kill_process_tree(AlreadyDone())  # 已退出直接返回

    class StillRunning:
        pid = 1234
        returncode = None

        def poll(self):
            return None

        def kill(self):
            calls.append("kill")

        def wait(self, timeout=None):
            calls.append(("wait", timeout))

    monkeypatch.setattr(su, "os", _OsProxy("nt"))
    monkeypatch.setattr(
        su.subprocess, "run",
        lambda *a, **kw: calls.append(("run", a[0])) or types.SimpleNamespace(returncode=0),
    )
    su._kill_process_tree(StillRunning())
    assert ("run", ["taskkill", "/F", "/T", "/PID", "1234"]) in calls
    assert ("wait", 30) in calls

    calls.clear()
    monkeypatch.setattr(su.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(OSError("taskkill missing")))
    su._kill_process_tree(StillRunning())
    assert "kill" in calls

    calls.clear()
    monkeypatch.setattr(su, "os", _OsProxy("posix"))
    su._kill_process_tree(StillRunning())
    assert calls == ["kill", ("wait", 30)]


def test_wait_updater_timeout_branches(tmp_path, monkeypatch):
    class HungProc:
        pid = 999
        returncode = None

        def poll(self):
            return None

    monkeypatch.setattr(su.time, "time", lambda: 1000.0)
    monkeypatch.setattr(su, "_kill_process_tree", lambda _p: None)
    out = su._wait_updater_process(
        HungProc(), stockdb_dir=str(tmp_path), timeout=0, kill_on_timeout=False, idle_close_seconds=20
    )
    assert out == {"running": True, "returncode": None, "closed_after_idle": False}

    out = su._wait_updater_process(
        HungProc(), stockdb_dir=str(tmp_path), timeout=0, kill_on_timeout=True, idle_close_seconds=20
    )
    assert out == {"running": False, "returncode": None, "killed": True, "closed_after_idle": False}

    # manifest 变化后进入 idle 稳定窗口
    manifest = tmp_path / ".sync_manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    t = {"now": 1000.0, "mtime": 1000.0}

    def fake_sleep(_s):
        t["now"] += 30.0
        if t["mtime"] == 1000.0:
            t["mtime"] = 1010.0

    monkeypatch.setattr(su.time, "time", lambda: t["now"])
    monkeypatch.setattr(su.time, "sleep", fake_sleep)
    monkeypatch.setattr(su, "_manifest_mtime", lambda _p: t["mtime"])
    out = su._wait_updater_process(
        HungProc(), stockdb_dir=str(tmp_path), timeout=None, kill_on_timeout=False, idle_close_seconds=20
    )
    assert out["closed_after_idle"] is True


def test_update_data_posix_wait_success_and_timeout(tmp_path, monkeypatch):
    exe = tmp_path / "数据更新.exe"
    exe.write_bytes(b"")
    captured = {}

    class FakeProc:
        pid = 4321
        returncode = 0

        def __init__(self, timeout_hit=False):
            self.timeout_hit = timeout_hit

        def communicate(self, timeout=None):
            captured["timeout"] = timeout
            if self.timeout_hit:
                raise subprocess.TimeoutExpired(cmd="数据更新.exe", timeout=timeout, output=b"ok", stderr=b"err")
            return b"ok", b""

        def kill(self):
            captured["killed"] = True

        def wait(self, timeout=None):
            captured["killed_wait"] = timeout

    monkeypatch.setattr(su, "os", _OsProxy("posix"))
    monkeypatch.setattr(su, "terminate_stockdb_updater_orphans", lambda *_a, **_k: 0)
    monkeypatch.setattr(su.subprocess, "Popen", lambda **kw: (captured.update(kw), FakeProc())[1])
    res = su.update_data(str(tmp_path), timeout=30)
    assert res["stdout"] == "ok" and res["stderr"] == "" and res["running"] is False
    assert captured["stdout"] == subprocess.PIPE and captured["stderr"] == subprocess.PIPE

    monkeypatch.setattr(su.subprocess, "Popen", lambda **kw: FakeProc(timeout_hit=True))
    res = su.update_data(str(tmp_path), timeout=1, kill_on_timeout=False)
    assert res["running"] is True and "killed" not in captured

    res = su.update_data(str(tmp_path), timeout=1, kill_on_timeout=True)
    assert res["running"] is False and res["killed"] is True and captured["killed"] is True


def test_terminate_updater_orphans_branches(tmp_path, monkeypatch):
    monkeypatch.setattr(su, "os", _OsProxy("posix"))
    assert su.terminate_stockdb_updater_orphans(str(tmp_path)) == 0

    (tmp_path / "数据更新.exe").write_bytes(b"")
    monkeypatch.setattr(su, "os", _OsProxy("nt"))
    monkeypatch.setattr(su, "_EXTRA_ORPHAN_IMAGE", "", raising=False)
    results = iter([
        types.SimpleNamespace(returncode=0, stdout="", stderr=""),
        types.SimpleNamespace(returncode=128, stdout="找不到进程", stderr=""),
        types.SimpleNamespace(returncode=128, stdout="not found", stderr=""),
        types.SimpleNamespace(returncode=5, stdout="", stderr="access denied"),
    ])
    monkeypatch.setattr(su.subprocess, "run", lambda *a, **kw: next(results))
    assert su.terminate_stockdb_updater_orphans(str(tmp_path)) == 1

    monkeypatch.setattr(su.subprocess, "run", lambda *a, **kw: (_ for _ in ()).throw(OSError("boom")))
    assert su.terminate_stockdb_updater_orphans(str(tmp_path)) == 0
