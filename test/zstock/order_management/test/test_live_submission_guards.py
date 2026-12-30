"""模拟信号模式拦单 + 券商真实持仓进策略。"""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from zstock.common.utils.qmt_util import QMTUtil
from zstock.order_management import broker
from zstock.order_management.broker import XtQuantExecutor
from zstock.order_management.pipeline import OrderManagementPipeline


def _qmt(tmp_path, lines):
    util = object.__new__(QMTUtil)
    util.install_path = str(tmp_path)
    if lines is not None:
        log = tmp_path / "userdata" / "log"
        log.mkdir(parents=True)
        name = f"XtClient_Formula_{datetime.now():%Y%m%d}.log"
        (log / name).write_text("\n".join(lines), encoding="utf-8")
    return util


@pytest.mark.parametrize(
    "lines, expected",
    [
        (None, None),
        (["other"], None),
        (["changeTradeType requestID:桥接.py_1, bTrade:false"], False),
        (["changeTradeType requestID:, bTrade:false"], False),
        (
            [
                "changeTradeType requestID:桥接.py_1, bTrade:false",
                "changeTradeType requestID:桥接.py_1, bTrade:true",
                "changeTradeType requestID:别的策略.py_2, bTrade:false",
            ],
            True,
        ),
    ],
)
def test_live_mode_reads_last_switch_of_the_bridge(tmp_path, lines, expected):
    assert _qmt(tmp_path, lines).live_mode() is expected


def test_simulation_mode_blocks_without_claiming(monkeypatch):
    async def _claim(*args, **kwargs):
        raise AssertionError("模拟模式下不该抢占订单")

    monkeypatch.setattr(broker.order_store, "claim_order", _claim)
    ex = XtQuantExecutor(SimpleNamespace(live_mode=lambda: False))
    assert asyncio.run(ex.submit_order(SimpleNamespace(order_id="x"))) is None

    pipe = OrderManagementPipeline(xtquant_executor=ex, suppress_failure_alerts=True)
    out = asyncio.run(
        pipe.execute_full_pipeline(pd.DataFrame([{"code": "511260", "weight": 1.0}]))
    )
    assert out["status"] == "failed" and "模拟信号" in out["error"]


def _executor(positions, cash, total):
    ex = XtQuantExecutor(SimpleNamespace())
    ex.get_positions = lambda: positions
    ex.get_account_info = lambda: {"cash": cash, "total_value": total}
    return ex


def test_account_snapshot():
    pos = [{"code": "511090", "volume": 100, "current_price": 125.0}]
    snap = _executor(pos, 37500.0, 50000.0).account_snapshot()
    assert snap["holdings"] == [{"code": "511090", "volume": 100, "weight": 0.25}]
    assert _executor([], 50000.0, 50000.0).account_snapshot()["holdings"] == []
    assert _executor([], 100.0, 50000.0).account_snapshot() is None
    assert _executor(None, 100.0, 50000.0).account_snapshot() is None
    assert _executor([{**pos[0], "current_price": 0}], 0, 50000.0).account_snapshot() is None
