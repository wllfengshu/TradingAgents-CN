"""QMT 桥客户端与 stockdb 工具的离线测试。不连接真桥、不连接 stockdb。"""

import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pandas as pd
import pytest

from zstock.common.utils.stockdb_utils import StockDbClient
from zstock.common.utils.qmt_util import QMTUtil, to_qmt_code


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n).decode("utf-8"))
        method = body.get("method")
        if self.headers.get("X-Token") != "test-token":
            payload = {"id": body.get("id"), "ok": False, "error": "unauthorized"}
            code = 401
        elif method == "ping":
            payload = {"id": body.get("id"), "ok": True, "result": {"pong": True}}
            code = 200
        elif method == "query_stock_asset":
            payload = {"id": body.get("id"), "ok": True, "result": {
                "cash": 1000.0, "total_asset": 5000.0, "frozen_cash": 10.0,
            }}
            code = 200
        elif method == "get_full_tick":
            payload = {"id": body.get("id"), "ok": True, "result": {
                "600000.SH": {"lastPrice": 10.5},
            }}
            code = 200
        elif method == "order_stock":
            payload = {"id": body.get("id"), "ok": True, "result": {
                "queued": True, "order_id": -7,
            }}
            code = 200
        elif method == "query_stock_positions":
            payload = {
                "id": body.get("id"),
                "ok": True,
                "result": [{
                    "stock_code": "600000.SH",
                    "volume": 1000,
                    "open_price": 10.0,
                    "market_value": 10500.0,
                }],
            }
            code = 200
        elif method == "cancel_order_stock":
            payload = {"id": body.get("id"), "ok": True, "result": {"ok": True}}
            code = 200
        elif method == "query_stock_orders":
            payload = {"id": body.get("id"), "ok": True, "result": [{"order_id": 1}]}
            code = 200
        else:
            payload = {"id": body.get("id"), "ok": False, "error": "unexpected " + str(method)}
            code = 400
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def test_to_qmt_code_suffix():
    assert to_qmt_code("600000") == "600000.SH"
    assert to_qmt_code("159915") == "159915.SZ"
    assert to_qmt_code("511260") == "511260.SH"
    assert to_qmt_code("512480.SH") == "512480.SH"
    assert to_qmt_code("399300") == "399300.SZ"
    assert to_qmt_code("830001") == "830001.BJ"
    assert to_qmt_code("920808") == "920808.BJ"


def test_qmt_util_talks_to_bridge(monkeypatch, caplog):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    QMTUtil._instance = None
    try:
        monkeypatch.setenv("QMT_BRIDGE_TOKEN", "test-token")
        monkeypatch.setenv("QMT_BRIDGE_HOST", "127.0.0.1")
        monkeypatch.setenv("QMT_BRIDGE_PORT", str(port))
        monkeypatch.setenv("QMT_BRIDGE_ACCOUNT_ID", "1")
        client = QMTUtil()
        client.host = "127.0.0.1"
        client.port = port
        client.token = "test-token"
        client.account_id = "1"
        assert client.connect() is True
        info = client.get_account_info()
        assert info.cash == 1000.0
        assert info.total_value == 5000.0
        quote = client.get_realtime_quote(["600000"])
        assert quote["600000"]["lastPrice"] == 10.5
        order_id = client.buy("600000", amount=0, price=10.5, volume=100)
        assert order_id == -7
        import logging

        with caplog.at_level(logging.INFO, logger="zstock.common.utils.qmt_util"):
            positions = client.get_positions()
        assert positions and positions[0].code == "600000.SH"
        assert positions[0].current_price == 10.5
        # 持仓明细必须逐只落日志，不能只打"查询持仓: N 只"
        assert "查询持仓" in caplog.text
        assert "  持仓 600000.SH" in caplog.text
        assert "可用=" in caplog.text and "成本=" in caplog.text
        assert client.query_orders()
        sell_id = client.sell("600000", volume=100, price=10.5)
        assert sell_id == -7
        assert client.cancel_order(-7) is True or client.cancel_order(-7) is not None
    finally:
        server.shutdown()
        QMTUtil._instance = None


class _RdCall:
    """``rd.get(资源, code, day)`` 返回这个，``.do()`` 才真正取数——照抄
    真实 stockdb SDK 的调用方式（见 stockdb_utils.py::get_money_flow）。"""

    def __init__(self, result):
        self._result = result

    def do(self):
        return self._result


class _Sdk:
    def __init__(self):
        self.rd = self
        self.calls = []

    def init(self, host, port):
        self.calls.append(("init", host, port))

    def get_data(self, code, start, end, frequency, fq, as_df):
        assert frequency == "1d"
        assert fq == "none"  # 复权在本地按除权日折算
        assert as_df is False
        return {
            "600000": [{"date": "20260105", "open": 10, "high": 11, "low": 9, "close": 10.5, "volume": 100}],
            "000001": [{"trade_date": "2026-01-05", "close": 12}],
        }

    def get(self, resource, code, day=None):
        if resource == "复权":
            return _RdCall([])
        # 2026-12-11 修复：之前这个 fixture 只有 get_money_flow(...) 这个
        # 整段区间批量接口，和生产实际调用的 rd.get("资金流", code, day)
        # （单日单代码）完全不是同一个方法，这条测试从没真正跑过生产路径
        # ——client.get_money_flow() 内部调 rd.get(...) 时 _Sdk 压根没有
        # get 方法，AttributeError，是这次会话一直追踪的 15 个历史遗留
        # 失败之一。这里按真实 stockdb 返回的原始字段名改（实测过一次真
        # 实返回：main_net/jumbo_net/big_net/mid_net/small_net/main_in/
        # main_out/retail_in/retail_out，没有任何百分比/占比字段）。
        assert resource == "资金流"
        assert code == "600000"
        assert day == "20260105"
        return _RdCall({
            "code": code,
            "date": int(day),
            "main_net": 1235000.0,
            "jumbo_net": 800000.0,
            "big_net": -300000.0,
            "mid_net": -400000.0,
            "small_net": -100000.0,
        })


def test_stockdb_bars_and_money_flow_units():
    sdk = _Sdk()
    client = StockDbClient(sdk=sdk)
    assert client.connect() is True
    bars = client.get_bars(["600000", "000001"], "2026-01-01", "2026-01-05")
    assert list(bars["600000"]["close"]) == [10.5]
    assert bars["600000"]["trade_date"].iloc[0] == "2026-01-05"
    flow = client.get_money_flow(["600000"], "2026-01-05", "2026-01-05")
    row = flow["600000"].iloc[0]
    # main_net 落库单位万元：1,235,000 元 → 123.5 万元。
    assert row["main_net"] == pytest.approx(123.5)
    assert row["xl_net"] == pytest.approx(80.0)
    # 2026-12-11 修复：main_net_pct/main_net_ratio/xl_net_pct/xl_net_ratio
    # 这四个字段需要 turnover（当日 OHLCV 成交额）才能算占比，但 turnover
    # 在这一层（单日单代码的 rd.get 调用）根本拿不到——sync_capital_flow.py
    # ::_frames_to_df 才会把同日 OHLCV.amount 并进来再真正算。这里只能是
    # NaN 占位，不能是 0.0（0.0 看起来像"真的没有资金流入"）。之前这里查
    # 一个不存在的 stockdb key（main_net_pct/net_pct_main），_num_field
    # 永远落到默认值 0.0，这正是用户在 Mongo 里看到的假数据的根源。
    assert math.isnan(row["main_net_pct"])
    assert math.isnan(row["main_net_ratio"])
    assert math.isnan(row["xl_net_pct"])
    assert math.isnan(row["xl_net_ratio"])
