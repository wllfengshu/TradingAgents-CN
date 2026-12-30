"""stockdb_utils：时间戳规范化、int 键别名、本地资金流。"""

from __future__ import annotations

import os

import pytest

from zstock.common.utils.stockdb_utils import (
    StockDbClient,
    StockDbError,
    _group_bars,
    _local_flow_row,
    _normalize_bar_timestamp,
    update_data,
)

def test_normalize_bar_timestamp_shapes():
    assert _normalize_bar_timestamp("20240102") == "2024-01-02"
    assert _normalize_bar_timestamp(20260916093500) == "2026-09-16 09:35:00"
    assert _normalize_bar_timestamp("202609160935") == "2026-09-16 09:35:00"
    assert _normalize_bar_timestamp(None) == ""


def test_group_bars_int_key_alias_and_error():
    grouped = _group_bars({"1": [{"date": "20240102", "close": 1.0}]}, ["000001"])
    assert grouped["000001"]
    with pytest.raises(StockDbError):
        _group_bars({"error": "down"}, ["600000"])
    with pytest.raises(StockDbError):
        _group_bars([{"close": 1}], ["600000", "000001"])


def test_local_flow_row_yuan_to_wan():
    row = _local_flow_row(
        "000001",
        {
            "date": 20240102,
            "main_net": 50000.0,
            "jumbo_net": 20000.0,
            "big_net": 10000.0,
            "mid_net": 5000.0,
            "small_net": 1000.0,
        },
    )
    assert row["trade_date"] == "2024-01-02"
    assert row["main_net"] == pytest.approx(5.0)
    assert row["xl_net"] == pytest.approx(2.0)
    assert row["l_net"] == pytest.approx(1.0)
    assert row["m_net"] == pytest.approx(0.5)
    assert row["s_net"] == pytest.approx(0.1)


def test_stockdb_require_and_flow_error():
    client = StockDbClient(sdk=object())
    client._ready = False
    with pytest.raises(StockDbError, match="未连接"):
        client.get_bars(["600000"], "2024-01-01", "2024-01-02")

    class BoomQuery:
        def do(self):
            return {"error": "flow down"}

    class BoomRd:
        def get(self, *args, **kwargs):
            return BoomQuery()

    class BoomSdk:
        rd = BoomRd()

        def get_trade_days(self, start_date=None, end_date=None):
            return ["2024-01-02"]

    client = StockDbClient(sdk=BoomSdk())
    client.connect()
    with pytest.raises(StockDbError, match="flow down"):
        client.get_money_flow(["600000"], "2024-01-01", "2024-01-02")


def test_get_billboard_list_passes_through_list_of_dicts():
    class Sdk:
        def get_billboard_list(self, stock_list=None, start_date=None, end_date=None, count=None):
            assert stock_list is None
            assert start_date == "2026-12-01"
            assert end_date == "2026-12-09"
            return [
                {"code": "000062", "day": "2026-12-07", "buy_value": 1.0},
                "not-a-dict-should-be-dropped",
            ]

    client = StockDbClient(sdk=Sdk())
    client.connect()
    rows = client.get_billboard_list("2026-12-01", "2026-12-09")
    assert rows == [{"code": "000062", "day": "2026-12-07", "buy_value": 1.0}]


def test_get_billboard_list_converts_dataframe_return():
    import pandas as pd

    class Sdk:
        def get_billboard_list(self, stock_list=None, start_date=None, end_date=None, count=None):
            return pd.DataFrame([{"code": "000062", "day": "2026-12-07", "buy_value": 1.0}])

    client = StockDbClient(sdk=Sdk())
    client.connect()
    rows = client.get_billboard_list("2026-12-01", "2026-12-09")
    assert rows == [{"code": "000062", "day": "2026-12-07", "buy_value": 1.0}]


def test_get_billboard_list_missing_api_falls_back_to_akshare(monkeypatch):
    # 2026-12-16 新版 stock_sdk 移除 get_billboard_list：不再抛错，改走
    # akshare 降级。这里打桩降级函数，验证它被调且返回值原样透传。
    from zstock.common.utils import stockdb_utils as su

    seen = {}

    def fake_akshare(start, end):
        seen["range"] = (start, end)
        return [{"code": "000062", "day": "2026-12-07", "buy_value": 1.0}]

    monkeypatch.setattr(su, "_billboard_list_akshare", fake_akshare)
    client = StockDbClient(sdk=object())  # 新版 SDK：无 get_billboard_list
    client.connect()
    rows = client.get_billboard_list("2026-12-01", "2026-12-09")
    assert seen["range"] == ("2026-12-01", "2026-12-09")
    assert rows == [{"code": "000062", "day": "2026-12-07", "buy_value": 1.0}]


def test_get_billboard_list_unexpected_type_raises():
    class Sdk:
        def get_billboard_list(self, **kwargs):
            return "not a list or dataframe"

    client = StockDbClient(sdk=Sdk())
    client.connect()
    with pytest.raises(StockDbError, match="未预期的类型"):
        client.get_billboard_list("2026-12-01", "2026-12-09")


def test_index_bars_retries_then_returns_rows(monkeypatch):
    from zstock.common.utils import stockdb_utils as su

    monkeypatch.setattr(su.time, "sleep", lambda *_a, **_k: None)
    calls = {"n": 0}

    class Sdk:
        def normalize_code(self, code):
            return f"{code}.XSHE"

        def get_price(self, full_code, **kwargs):
            calls["n"] += 1
            if calls["n"] < 2:
                raise RuntimeError("connection reset")
            return [
                {
                    "index": "2026-12-08",
                    "open": 1,
                    "high": 2,
                    "low": 0.5,
                    "close": 1.5,
                    "volume": 10,
                    "money": 20,
                }
            ]

    frame = su._index_bars_frame(Sdk(), "399300", "2026-12-08", "2026-12-09", "1d")
    assert calls["n"] == 2
    assert len(frame) == 1
    assert frame["trade_date"].iloc[0] == "2026-12-08"
    assert frame["close"].iloc[0] == 1.5
    assert frame["amount"].iloc[0] == 20


def test_index_bars_missing_sdk_api_returns_empty(monkeypatch):
    # 新版 stock_sdk 无 normalize_code / get_price：不重试、不打 ERROR，
    # 直接返回空表，交给上层 sync_ohlcv 的 akshare 降级。
    from zstock.common.utils import stockdb_utils as su

    calls = {"n": 0}
    monkeypatch.setattr(
        su, "_as_records", lambda _raw: (_ for _ in ()).throw(
            AssertionError("不应进入 get_price 解析")
        )
    )

    class NewSdk:  # 无 normalize_code / get_price
        pass

    frame = su._index_bars_frame(NewSdk(), "399300", "2026-12-08", "2026-12-09", "1d")
    assert frame.empty
    assert calls["n"] == 0


def test_billboard_akshare_maps_fields(monkeypatch):
    import types
    from zstock.common.utils import stockdb_utils as su

    class FakeAk:
        def __init__(self):
            self.calls = []

        def stock_lhb_detail_em(self, **kwargs):
            self.calls.append(kwargs)
            return types.SimpleNamespace(
                empty=False,
                to_dict=lambda orient=None: [
                    {
                        "代码": "000026",
                        "上榜日": "2026-12-02",
                        "上榜原因": "日振幅值达到15%",
                        "龙虎榜买入额": 342689063.64,
                        "龙虎榜卖出额": 299151115.86,
                        "龙虎榜净买额": 43537947.78,
                        "解读": "忽略这个字段",
                    }
                ],
            )

    fake = FakeAk()
    monkeypatch.setattr(su, "_get_ak_for_test", lambda: fake, raising=False)
    monkeypatch.setattr(
        "zstock.common.utils.akshare_utils._get_ak", lambda: fake
    )
    rows = su._billboard_list_akshare("2026-12-01", "2026-12-09")
    assert len(rows) == 1
    assert rows[0] == {
        "code": "000026",
        "day": "2026-12-02",
        "reason": "日振幅值达到15%",
        "buy_value": 342689063.64,
        "sell_value": 299151115.86,
        "net_value": 43537947.78,
    }
    assert fake.calls == [{"start_date": "20261201", "end_date": "20261209"}]


def test_group_bars_single_symbol_list_and_minute_frame():
    from zstock.common.utils.stockdb_utils import _bars_frame

    grouped = _group_bars(
        [{"date": 20240102093500, "open": 1, "high": 2, "low": 0.5, "close": 1.5, "vol": 10}],
        ["603201"],
    )
    assert grouped["603201"]
    frame = _bars_frame("603201", grouped["603201"])
    assert "2024-01-02 09:35:00" in str(frame["trade_date"].iloc[0])
    assert frame["volume"].iloc[0] == 10
    empty = _bars_frame("603201", [])
    assert list(empty.columns)
    assert _group_bars({}, ["603201"])["603201"] == []


def test_money_flow_empty_chunk():
    class EmptyQuery:
        def do(self):
            return None

    class Rd:
        def get(self, *args, **kwargs):
            return EmptyQuery()

    class Sdk:
        rd = Rd()

        def get_trade_days(self, start_date=None, end_date=None):
            return ["2024-01-02"]

    client = StockDbClient(sdk=Sdk())
    client.connect()
    flow = client.get_money_flow(["603201"], "2024-01-01", "2024-01-02")
    assert "603201" in flow
    assert flow["603201"].empty or list(flow["603201"].columns)


class _FakeUpdater:
    def __init__(self, args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.pid = 4321
        self.returncode = 0

    def communicate(self, timeout=None):
        return b"v0.3.5\n", b""


def test_update_data_builds_official_command(tmp_path, monkeypatch):
    exe = tmp_path / "数据更新.exe"
    exe.write_bytes(b"")
    captured = {}

    def _popen(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _FakeUpdater(args, **kwargs)

    monkeypatch.setattr("zstock.common.utils.stockdb_utils.subprocess.Popen", _popen)
    monkeypatch.setattr(
        "zstock.common.utils.stockdb_utils._wait_updater_process",
        lambda proc, **kw: {"running": False, "returncode": 0, "closed_after_idle": False},
    )
    monkeypatch.setattr(
        "zstock.common.utils.stockdb_utils.terminate_stockdb_updater_orphans",
        lambda *_a, **_k: 0,
    )
    result = update_data(
        str(tmp_path),
        run_at="15:50:00",
        source_url="http://ah.123128.xyz",
        threads=4,
        retries=2,
        secret="hidden",
        verbose_ip=True,
        no_keep_old=True,
    )
    assert result["returncode"] == 0
    assert result["running"] is False
    assert result["pid"] == 4321
    if os.name != "nt":
        assert result["stdout"].startswith("v0.3.5")
    assert captured["args"][0].endswith("数据更新.exe")
    assert captured["args"][1:] == [
        "-run", "15:50:00",
        "--url", "http://ah.123128.xyz",
        "--threads", "4",
        "--retries", "2",
        "--secret", "hidden",
        "--verbose-ip",
        "--no-keep-old",
    ]
    assert captured["kwargs"]["cwd"] == str(tmp_path)

    client = StockDbClient(pybao_dir=str(tmp_path / "pybao"), sdk=object())
    again = client.update_data(wait=False)
    assert again["running"] is True
    assert again["cwd"] == str(tmp_path)


def test_wait_updater_idle_close_after_manifest_stable(tmp_path, monkeypatch):
    from zstock.common.utils import stockdb_utils as su

    manifest = tmp_path / ".sync_manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    old_mtime = manifest.stat().st_mtime
    manifest.touch()
    time_fn = {"t": old_mtime + 5.0}

    def fake_time():
        return time_fn["t"]

    class HungProc:
        pid = 999
        returncode = 1

        def poll(self):
            return None

    proc = HungProc()
    sleeps = {"n": 0}

    def fake_sleep(seconds):
        sleeps["n"] += 1
        if sleeps["n"] >= 2:
            time_fn["t"] += 25.0

    monkeypatch.setattr(su.time, "time", fake_time)
    monkeypatch.setattr(su.time, "sleep", fake_sleep)
    monkeypatch.setattr(su, "_kill_process_tree", lambda _p: None)

    out = su._wait_updater_process(
        proc,
        stockdb_dir=str(tmp_path),
        timeout=600.0,
        kill_on_timeout=False,
        idle_close_seconds=20.0,
    )
    assert out.get("closed_after_idle") is True


def test_wait_updater_active_download_not_killed_by_no_change_rule(tmp_path, monkeypatch):
    """manifest 未更新但 data1 持续有文件写入时，不能按 90s no-change 规则误杀。

    2026-12-29 18:00 事故：数据更新.exe 同步 >90s，manifest 最后才写，
    旧逻辑 90s 就把客户端强杀，留下 .part 文件且本地库无当日日线。
    """
    from zstock.common.utils import stockdb_utils as su

    manifest = tmp_path / ".sync_manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    os.utime(str(manifest), (900, 900))
    data1 = tmp_path / "data1"
    data1.mkdir()
    part = data1 / "011974.ldb.range-1-2.part"
    part.write_bytes(b"x")
    os.utime(str(part), (900, 900))

    state = {"t": 1000.0, "killed": 0, "manifest_written": False}

    class HungProc:
        pid = 321
        returncode = 1

        def poll(self):
            return None

    def fake_time():
        return state["t"]

    def fake_sleep(_s):
        state["t"] += 30.0
        if state["t"] < 1300.0:
            # 仍在分块下载：data1 里文件 mtime 持续推进，manifest 尚未写
            os.utime(str(part), (state["t"], state["t"]))
        elif not state["manifest_written"]:
            # 下载完成：manifest 落盘（仅一次）
            state["manifest_written"] = True
            os.utime(str(manifest), (state["t"], state["t"]))

    monkeypatch.setattr(su.time, "time", fake_time)
    monkeypatch.setattr(su.time, "sleep", fake_sleep)
    monkeypatch.setattr(su, "_process_has_active_conn", lambda _pid: False)
    monkeypatch.setattr(
        su, "_kill_process_tree", lambda _p: state.__setitem__("killed", state["killed"] + 1)
    )

    out = su._wait_updater_process(
        HungProc(),
        stockdb_dir=str(tmp_path),
        timeout=600.0,
        kill_on_timeout=False,
        idle_close_seconds=20.0,
    )
    assert out.get("closed_after_idle") is True
    assert state["t"] >= 1300.0  # 超过 90s 仍没被误杀
    assert state["killed"] == 1


def test_wait_updater_no_change_kills_when_data_dir_idle(tmp_path, monkeypatch):
    """data1 有文件但没有任何写入活动时，仍按 90s no-change 规则结束空转的 GUI。"""
    from zstock.common.utils import stockdb_utils as su

    manifest = tmp_path / ".sync_manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    os.utime(str(manifest), (900, 900))
    data1 = tmp_path / "data1"
    data1.mkdir()
    stale = data1 / "old.ldb"
    stale.write_bytes(b"x")
    os.utime(str(stale), (500, 500))

    state = {"t": 1000.0, "killed": 0}

    class HungProc:
        pid = 322
        returncode = 1

        def poll(self):
            return None

    def fake_sleep(_s):
        state["t"] += 30.0

    monkeypatch.setattr(su.time, "time", lambda: state["t"])
    monkeypatch.setattr(su.time, "sleep", fake_sleep)
    monkeypatch.setattr(su, "_process_has_active_conn", lambda _pid: False)
    monkeypatch.setattr(
        su, "_kill_process_tree", lambda _p: state.__setitem__("killed", state["killed"] + 1)
    )

    out = su._wait_updater_process(
        HungProc(),
        stockdb_dir=str(tmp_path),
        timeout=600.0,
        kill_on_timeout=False,
        idle_close_seconds=20.0,
    )
    assert out.get("closed_after_idle") is True
    assert state["killed"] == 1
    # 阈值从 90s 提到 480s（正常同步会长时间无文件写入），但要远小于 timeout
    assert state["t"] >= 1000.0 + 480.0
    assert state["t"] < 1600.0


def test_wait_updater_keeps_waiting_while_remote_conn_active(tmp_path, monkeypatch):
    """同步等待上游响应期间（data1 无写入）只要还有远端连接就不能当空转杀掉。"""
    from zstock.common.utils import stockdb_utils as su

    manifest = tmp_path / ".sync_manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    os.utime(str(manifest), (900, 900))

    state = {"t": 1000.0, "killed": 0, "wrote": False}

    class HungProc:
        pid = 323
        returncode = 1

        def poll(self):
            return None

    def fake_sleep(_s):
        state["t"] += 30.0
        if state["t"] >= 1300.0 and not state["wrote"]:
            state["wrote"] = True
            os.utime(str(manifest), (state["t"], state["t"]))

    monkeypatch.setattr(su.time, "time", lambda: state["t"])
    monkeypatch.setattr(su.time, "sleep", fake_sleep)
    monkeypatch.setattr(su, "_process_has_active_conn", lambda _pid: state["t"] < 1300.0)
    monkeypatch.setattr(
        su, "_kill_process_tree", lambda _p: state.__setitem__("killed", state["killed"] + 1)
    )

    out = su._wait_updater_process(
        HungProc(),
        stockdb_dir=str(tmp_path),
        timeout=900.0,
        kill_on_timeout=False,
        idle_close_seconds=20.0,
    )
    assert out.get("closed_after_idle") is True
    assert state["t"] >= 1300.0
    assert state["killed"] == 1


def test_update_data_rejects_bad_clock_and_missing_exe(tmp_path):
    with pytest.raises(StockDbError, match="找不到数据更新程序"):
        update_data(str(tmp_path))
    exe = tmp_path / "数据更新.exe"
    exe.write_bytes(b"")
    with pytest.raises(StockDbError, match="-run"):
        update_data(str(tmp_path), run_at="下午三点")


def test_manifest_path_prefers_newest_existing_candidate(tmp_path):
    """manifest 可能落在 data1/ 子目录（本机布局），目录探测要能找到并取最新。

    旧代码只查根目录，本机 manifest 实际在 data1/.sync_manifest.json，
    导致变化检测失效、夜跑误判数据更新失败。
    """
    from zstock.common.utils import stockdb_utils as su

    root_m = tmp_path / ".sync_manifest.json"
    data1 = tmp_path / "data1"
    data1.mkdir()
    data1_m = data1 / ".sync_manifest.json"

    # 根目录没有、只有 data1 有 -> 必须找到 data1 的
    data1_m.write_text("{}", encoding="utf-8")
    assert su._manifest_path(str(tmp_path)) == str(data1_m)

    # 根目录也有、但 data1 更新 -> 取 mtime 最新的
    root_m.write_text("{}", encoding="utf-8")
    os.utime(str(root_m), (1000, 1000))
    os.utime(str(data1_m), (2000, 2000))
    assert su._manifest_path(str(tmp_path)) == str(data1_m)

    # 根目录更新 -> 取根目录的
    os.utime(str(root_m), (3000, 3000))
    assert su._manifest_path(str(tmp_path)) == str(root_m)

    # 全都没有 -> 回退根目录路径（兼容旧测试/旧布局）
    root_m.unlink()
    data1_m.unlink()
    assert su._manifest_path(str(tmp_path)) == str(root_m)


def test_wait_updater_self_exit_reports_manifest_updated(tmp_path, monkeypatch):
    """进程自行退出时，若 manifest 在本次运行被更新，要上报 manifest_updated=True。"""
    from zstock.common.utils import stockdb_utils as su

    manifest = tmp_path / ".sync_manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    start_mtime = manifest.stat().st_mtime

    class SelfExitProc:
        pid = 777
        returncode = 1

        def __init__(self):
            self._polled = False

        def poll(self):
            if not self._polled:
                self._polled = True
                return None
            # 第二轮前先把 manifest 更新（模拟数据更新.exe 同步完写了库）
            os.utime(str(manifest), (start_mtime + 100, start_mtime + 100))
            return 1

    monkeypatch.setattr(su.time, "sleep", lambda _s: None)

    out = su._wait_updater_process(
        SelfExitProc(),
        stockdb_dir=str(tmp_path),
        timeout=600.0,
        kill_on_timeout=False,
        idle_close_seconds=20.0,
    )
    assert out["running"] is False
    assert out["returncode"] == 1
    assert out["closed_after_idle"] is False
    assert out["manifest_updated"] is True


def test_ensure_stockdb_service_idempotent_when_alive(monkeypatch, tmp_path):
    """7899 已在监听时直接返回 started=False，不重复启动实例。"""
    from zstock.common.utils import stockdb_utils as su

    calls = []
    monkeypatch.setattr(su, "stockdb_service_alive", lambda *a, **kw: True)
    monkeypatch.setattr(su.subprocess, "Popen", lambda *a, **kw: calls.append((a, kw)))
    out = su.ensure_stockdb_service(exe_path=str(tmp_path / "stockdb.exe"))
    assert out["ok"] is True and out["started"] is False and out["alive"] is True
    assert calls == []


def test_ensure_stockdb_service_starts_with_cwd_and_waits_ready(monkeypatch, tmp_path):
    """服务未跑时以 D://stockdb 为工作目录后台启动，并等端口就绪。"""
    from zstock.common.utils import stockdb_utils as su

    exe = tmp_path / "stockdb.exe"
    exe.write_bytes(b"fake")
    state = {"alive": False, "calls": []}

    class FakePopen:
        pid = 4321

        def __init__(self, args, **kw):
            state["calls"].append((args, kw))

    def _alive(*a, **kw):
        return state["alive"]

    def _sleep(_s):
        state["alive"] = True

    monkeypatch.setattr(su, "stockdb_service_alive", _alive)
    monkeypatch.setattr(su, "_stockdb_service_process_running", lambda: False)
    monkeypatch.setattr(su.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(su.time, "sleep", _sleep)

    out = su.ensure_stockdb_service(exe_path=str(exe), wait_seconds=5, poll_seconds=0.01)
    assert out["ok"] is True and out["started"] is True
    assert state["calls"][0][0] == [str(exe)]
    assert state["calls"][0][1]["cwd"] == str(tmp_path)
    assert state["calls"][0][1]["close_fds"] is True


def test_ensure_stockdb_service_existing_process_waits_without_spawn(monkeypatch, tmp_path):
    """已有 stockdb.exe 进程但端口尚未就绪：只等待，不重复拉起。"""
    from zstock.common.utils import stockdb_utils as su

    exe = tmp_path / "stockdb.exe"
    exe.write_bytes(b"fake")
    state = {"polls": 0, "calls": []}

    def _alive(*a, **kw):
        state["polls"] += 1
        return state["polls"] >= 2

    monkeypatch.setattr(su, "stockdb_service_alive", _alive)
    monkeypatch.setattr(su, "_stockdb_service_process_running", lambda: True)
    monkeypatch.setattr(su.subprocess, "Popen", lambda *a, **kw: state["calls"].append((a, kw)))
    monkeypatch.setattr(su.time, "sleep", lambda _s: None)

    out = su.ensure_stockdb_service(exe_path=str(exe), wait_seconds=5, poll_seconds=0.01)
    assert out["ok"] is True and out["started"] is False and state["calls"] == []


def test_ensure_stockdb_service_missing_exe_timeout_and_spawn_error(monkeypatch, tmp_path):
    """exe 缺失、启动失败、端口超时都要抛 StockDbError，由调用方记入 failed_steps。"""
    from zstock.common.utils import stockdb_utils as su

    # 本机 7899 可能已有真实 stockdb.exe 在跑，先隔离端口探测再测缺失 exe 分支。
    monkeypatch.setattr(su, "stockdb_service_alive", lambda *a, **kw: False)
    with pytest.raises(su.StockDbError, match="不存在"):
        su.ensure_stockdb_service(exe_path=str(tmp_path / "missing.exe"))

    exe = tmp_path / "stockdb.exe"
    exe.write_bytes(b"fake")
    monkeypatch.setattr(su, "_stockdb_service_process_running", lambda: False)

    def _boom(*a, **kw):
        raise OSError("拒绝访问")

    monkeypatch.setattr(su.subprocess, "Popen", _boom)
    with pytest.raises(su.StockDbError, match="启动 stockdb 服务失败"):
        su.ensure_stockdb_service(exe_path=str(exe))

    monkeypatch.setattr(su.subprocess, "Popen", lambda *a, **kw: type("P", (), {"pid": 4321})())
    monkeypatch.setattr(su.time, "sleep", lambda _s: None)
    with pytest.raises(su.StockDbError, match="未监听"):
        su.ensure_stockdb_service(exe_path=str(exe), wait_seconds=0, poll_seconds=0.01)
