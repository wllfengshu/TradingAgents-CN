"""QMTUtil.get_realtime_quote 的涨跌停价回退计算。

2026-12-09 对着真实桥核实过：get_full_tick() 不返回 highLimit/lowLimit，
之前的代码永远读到 0——这里改成从 lastClose + limit_ratio(code) 自己算。

QMTUtil 是进程内单例（__new__ 按 cls._instance 复用），测试前后都要重置，
否则会和其它测试文件共享同一个真实连接状态的实例。
"""

from __future__ import annotations

import pytest

from zstock.common.utils.qmt_util import QMTUtil


@pytest.fixture
def client(monkeypatch):
    QMTUtil._instance = None
    c = QMTUtil()
    c._connected = True
    yield c
    QMTUtil._instance = None


def _fake_rpc(tick_by_qmt_code):
    def _rpc(method, params=None, timeout=8.0):
        assert method == "get_full_tick"
        return dict(tick_by_qmt_code)

    return _rpc


def test_computes_high_low_limit_from_last_close_main_board(client, monkeypatch):
    # 主板股票 601398：昨收 8.9 → 涨停 9.79，跌停 8.01（±10%，四舍五入到分）。
    monkeypatch.setattr(client, "rpc", _fake_rpc({"601398.SH": {"lastPrice": 8.81, "lastClose": 8.9}}))
    out = client.get_realtime_quote(["601398"])
    assert out["601398"]["lastPrice"] == 8.81
    assert out["601398"]["highLimit"] == 9.79
    assert out["601398"]["lowLimit"] == 8.01


def test_computes_high_low_limit_for_chinext_20pct(client, monkeypatch):
    # 创业板 300xxx：2020-08-24 后 ±20%。昨收 10.0 → 涨停 12.0，跌停 8.0。
    monkeypatch.setattr(client, "rpc", _fake_rpc({"300001.SZ": {"lastPrice": 11.0, "lastClose": 10.0}}))
    out = client.get_realtime_quote(["300001"])
    assert out["300001"]["highLimit"] == 12.0
    assert out["300001"]["lowLimit"] == 8.0


def test_missing_last_close_falls_back_to_zero_not_crash(client, monkeypatch):
    monkeypatch.setattr(client, "rpc", _fake_rpc({"601398.SH": {"lastPrice": 8.81}}))
    out = client.get_realtime_quote(["601398"])
    assert out["601398"]["highLimit"] == 0.0
    assert out["601398"]["lowLimit"] == 0.0


def test_bridge_supplied_high_low_limit_takes_priority_if_present(client, monkeypatch):
    """如果桥未来真的开始返回 highLimit/lowLimit，优先用桥给的值，不要用算的覆盖。"""
    monkeypatch.setattr(
        client,
        "rpc",
        _fake_rpc({"601398.SH": {"lastPrice": 8.81, "lastClose": 8.9, "highLimit": 9.5, "lowLimit": 8.1}}),
    )
    out = client.get_realtime_quote(["601398"])
    assert out["601398"]["highLimit"] == 9.5
    assert out["601398"]["lowLimit"] == 8.1


def test_time_field_passthrough_prefers_epoch_ms_over_timetag(client, monkeypatch):
    monkeypatch.setattr(
        client,
        "rpc",
        _fake_rpc({"601398.SH": {"lastPrice": 8.81, "time": 1796799349000, "timetag": "20261209 14:55:49"}}),
    )
    out = client.get_realtime_quote(["601398"])
    assert out["601398"]["time"] == 1796799349000


def test_etf_limits_use_three_decimal_tick(client, monkeypatch):
    """2026-12-21 补强：ETF 511090 缺涨跌停价时按 0.001 tick 估算（111.564/136.356）。"""
    monkeypatch.setattr(
        client, "rpc",
        _fake_rpc({"511090.SH": {"lastPrice": 123.0, "lastClose": 123.96}}),
    )
    out = client.get_realtime_quote(["511090"])
    assert out["511090"]["lowLimit"] == 111.564
    assert out["511090"]["highLimit"] == 136.356


def test_bad_last_close_falls_back_to_zero_limits(client, monkeypatch):
    monkeypatch.setattr(
        client, "rpc",
        _fake_rpc({"601398.SH": {"lastPrice": 8.81, "lastClose": "bad"}}),
    )
    out = client.get_realtime_quote(["601398"])
    assert out["601398"]["highLimit"] == 0.0
    assert out["601398"]["lowLimit"] == 0.0


def test_non_dict_tick_is_skipped(client, monkeypatch):
    monkeypatch.setattr(client, "rpc", _fake_rpc({"601398.SH": "not-a-dict"}))
    out = client.get_realtime_quote(["601398"])
    assert out == {}
