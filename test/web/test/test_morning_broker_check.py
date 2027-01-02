"""09:30 首拍「9:25 委托进柜台」核对：判据、重试、异常收敛。"""

from __future__ import annotations

from datetime import datetime

import pytest

from web.backend.job_scripts import morning_broker_check as mbc

DAY = "2026-12-17"


class FakeQMT:
    """按调用轮次返回券商委托列表，用于验证重试。"""

    def __init__(self, *rounds):
        self.rounds = list(rounds) or [[]]
        self.calls = 0

    def query_orders(self):
        i = min(self.calls, len(self.rounds) - 1)
        self.calls += 1
        return self.rounds[i]


class FakeExecutor:
    def __init__(self, docs, qmt=None):
        self._docs = docs
        self._qmt_util = qmt if qmt is not None else FakeQMT([])

    async def query_all_orders(self):
        return self._docs


def _doc(oid):
    return {"order_id": oid, "status": "pending",
            "claimed_at": "2026-12-17T09:15:01+08:00", "xt_order_id": -1}


def _broker_row(oid, **extra):
    return {"order_id": 1001, "order_remark": f"Order:{oid}", **extra}


@pytest.mark.asyncio
async def test_all_morning_orders_landed():
    docs = [_doc("20261217-601939-S"), _doc("20261217-511090-B_B0"),
            _doc("INTRADAY-2026-12-17-0001-600000")]
    qmt = FakeQMT([_broker_row("20261217-601939-S"),
                   _broker_row("20261217-511090-B_B0")])
    out = await mbc.check_morning_orders_reached_broker(
        FakeExecutor(docs, qmt), DAY, interval_seconds=0
    )
    assert out["status"] == "ok"
    assert out["morning_orders"] == 2  # INTRADAY 前缀不算早盘单
    assert out["landed"] == ["20261217-601939-S", "20261217-511090-B_B0"]
    assert out["missing"] == []
    assert out["broker_orders"] == 2
    assert out["attempts"] == 1
    assert qmt.calls == 1


@pytest.mark.asyncio
async def test_missing_orders_reported_after_retries():
    docs = [_doc("20261217-601939-S"), _doc("20261217-512800-S")]
    qmt = FakeQMT([_broker_row("20261217-601939-S")])
    out = await mbc.check_morning_orders_reached_broker(
        FakeExecutor(docs, qmt), DAY, retries=3, interval_seconds=0
    )
    assert out["status"] == "error"
    assert out["missing"] == ["20261217-512800-S"]
    assert out["attempts"] == 3
    assert qmt.calls == 3


@pytest.mark.asyncio
async def test_retry_recovers_when_counter_synced_late():
    """柜台 9:30 之后才把暂存委托报进列表，第二轮应判定全部进柜台。"""
    docs = [_doc("20261217-601939-S")]
    qmt = FakeQMT([], [_broker_row("20261217-601939-S")])
    out = await mbc.check_morning_orders_reached_broker(
        FakeExecutor(docs, qmt), DAY, retries=3, interval_seconds=0
    )
    assert out["missing"] == []
    assert out["attempts"] == 2
    assert qmt.calls == 2


@pytest.mark.asyncio
async def test_no_morning_orders_is_skipped():
    qmt = FakeQMT([])
    out = await mbc.check_morning_orders_reached_broker(
        FakeExecutor([_doc("NOON-2026-12-17-0001-600000")], qmt),
        DAY, interval_seconds=0,
    )
    assert out["status"] == "skipped"
    assert out["morning_orders"] == 0
    assert qmt.calls == 0


@pytest.mark.asyncio
async def test_only_today_prefix_counts():
    docs = [_doc("20261216-601939-S"), _doc("20261217-601939-S")]
    out = await mbc.check_morning_orders_reached_broker(
        FakeExecutor(docs, FakeQMT([])), DAY, retries=1, interval_seconds=0
    )
    assert out["morning_orders"] == 1
    assert out["missing"] == ["20261217-601939-S"]


@pytest.mark.asyncio
async def test_broker_query_error_is_contained():
    """核对失败不能抛异常拖垮盘中风控，收敛成 status=error。"""
    ex = FakeExecutor([_doc("20261217-601939-S")], qmt=object())
    out = await mbc.check_morning_orders_reached_broker(ex, DAY, interval_seconds=0)
    assert out["status"] == "error"
    assert "query_orders" in out["error"]


@pytest.mark.asyncio
async def test_external_broker_orders_are_ignored():
    """券商侧手工单没有 Order: 标记，不应被算作早盘委托进柜台。"""
    docs = [_doc("20261217-601939-S")]
    qmt = FakeQMT([{"order_id": 999, "order_remark": "手工单"}])
    out = await mbc.check_morning_orders_reached_broker(
        FakeExecutor(docs, qmt), DAY, retries=1, interval_seconds=0
    )
    assert out["broker_orders"] == 1
    assert out["missing"] == ["20261217-601939-S"]


@pytest.mark.parametrize("hh,mm,expected", [
    (9, 29, False), (9, 30, True), (9, 35, True),
    (9, 36, False), (10, 30, False), (14, 0, False),
])
def test_in_check_window(hh, mm, expected):
    now = datetime(2026, 12, 17, hh, mm, 5)
    assert mbc.in_check_window(now) is expected


# ---------- 2026-12-21 补强：补跑语义与新过滤分支 ----------
@pytest.mark.parametrize("when,done,expected", [
    (datetime(2026, 12, 17, 9, 29, 59), "", False),
    (datetime(2026, 12, 17, 9, 30, 0), "", True),
    (datetime(2026, 12, 17, 10, 3, 0), "", True),
    (datetime(2026, 12, 17, 10, 3, 0), "2026-12-17", False),
    (datetime(2026, 12, 18, 10, 3, 0), "2026-12-17", True),
])
def test_should_check_morning_orders_catchup(when, done, expected):
    """9:30 后当天首次未核对就补做；已核对过当天不再重复。"""
    assert mbc.should_check_morning_orders(when, done_day=done) is expected


def test_morning_order_ids_skips_non_dict_and_deferred_buy():
    docs = [
        None, "bad", _doc("20261217-601939-S"),
        # 9:15 现金不够推迟、从未提交过桥的买单（created / 9:25 后被标 failed）都不算
        {"order_id": "20261217-511260-B", "status": "created",
         "claimed_at": None, "xt_order_id": None},
        {"order_id": "20261217-511090-B", "status": "failed",
         "claimed_at": None, "xt_order_id": None},
    ]
    assert mbc._morning_order_ids(docs, DAY) == ["20261217-601939-S"]
    assert mbc._morning_order_ids(None, DAY) == []


def test_broker_order_refs_skips_non_dict():
    rows = [None, "bad", {"order_remark": "手工单"}, _broker_row("20261217-601939-S")]
    assert mbc._broker_order_refs(rows) == {"20261217-601939-S"}
    assert mbc._broker_order_refs(None) == set()


@pytest.mark.asyncio
async def test_query_all_orders_error_returns_error_status():
    class BrokenExecutor(FakeExecutor):
        async def query_all_orders(self):
            raise RuntimeError("mongo down")

    out = await mbc.check_morning_orders_reached_broker(
        BrokenExecutor([]), DAY, interval_seconds=0
    )
    assert out["status"] == "error"
    assert "读取本地订单失败" in out["error"]
    assert out["attempts"] == 0
