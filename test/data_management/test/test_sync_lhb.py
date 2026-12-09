"""龙虎榜同步（stockdb get_billboard_list）：按(代码,日期)合并多条上榜原因、
净买额占比计算、拉取失败传播。"""

from __future__ import annotations

import pytest

from zstock.common.utils import db_utils as db_module
from zstock.data_management.script import sync_lhb


async def _noop(*_a, **_k):
    return None


def test_aggregate_merges_multiple_reasons_same_day():
    """同一股票同一天命中多条"上榜原因"，买入/卖出/净额要累加，不是只留一条。"""
    rows = [
        {"code": "000062", "day": "2026-12-07", "reason": "日涨幅偏离值达7%的证券",
         "buy_value": 521368842.61, "sell_value": 414836868.7, "net_value": 106531973.91},
        {"code": "000062", "day": "2026-12-07", "reason": "连续三个交易日内,涨幅偏离值累计达20%的证券",
         "buy_value": 1143646853.07, "sell_value": 1202459350.46, "net_value": -58812497.39},
        {"code": "600000", "day": "2026-12-07", "reason": "日涨幅偏离值达7%的证券",
         "buy_value": 100.0, "sell_value": 50.0, "net_value": 50.0},
    ]
    docs = sync_lhb._aggregate_by_code_day(rows)
    by_key = {(d["code"], d["trade_date"]): d for d in docs}

    merged = by_key[("000062", "2026-12-07")]
    assert merged["buy_value"] == pytest.approx(521368842.61 + 1143646853.07)
    assert merged["sell_value"] == pytest.approx(414836868.7 + 1202459350.46)
    assert merged["net_value"] == pytest.approx(106531973.91 - 58812497.39)
    assert len(merged["reasons"]) == 2

    other = by_key[("600000", "2026-12-07")]
    assert other["buy_value"] == pytest.approx(100.0)
    assert other["net_buy_ratio"] == pytest.approx(50.0 / 150.0)


def test_aggregate_handles_empty_and_missing_fields():
    assert sync_lhb._aggregate_by_code_day([]) == []
    # 缺 code/day 的记录直接跳过，不产出一条 (None, None) 的脏文档
    assert sync_lhb._aggregate_by_code_day([{"reason": "x"}]) == []


def test_aggregate_zero_total_value_gives_zero_ratio_not_division_error():
    rows = [{"code": "600000", "day": "2026-12-07", "buy_value": 0.0, "sell_value": 0.0, "net_value": 0.0}]
    docs = sync_lhb._aggregate_by_code_day(rows)
    assert docs[0]["net_buy_ratio"] == 0.0


@pytest.mark.asyncio
async def test_sync_lhb_range_raises_when_fetch_fails(monkeypatch):
    def _boom(start, end):
        raise RuntimeError("网络超时")

    monkeypatch.setattr(db_module.db_manager, "init_mongodb", _noop)
    monkeypatch.setattr(sync_lhb, "_fetch_billboard_list", _boom)

    with pytest.raises(RuntimeError, match="龙虎榜拉取失败"):
        await sync_lhb.sync_lhb_range("2026-12-07", "2026-12-07")


@pytest.mark.asyncio
async def test_sync_lhb_range_writes_merged_docs(monkeypatch):
    rows = [
        {"code": "000062", "day": "2026-12-07", "reason": "r1",
         "buy_value": 100.0, "sell_value": 40.0, "net_value": 60.0},
    ]
    written_docs = []

    async def _fake_persist(docs):
        written_docs.extend(docs)
        return len(docs)

    monkeypatch.setattr(db_module.db_manager, "init_mongodb", _noop)
    monkeypatch.setattr(sync_lhb, "_fetch_billboard_list", lambda start, end: rows)
    monkeypatch.setattr(sync_lhb, "_persist_lhb_bulk", _fake_persist)

    result = await sync_lhb.sync_lhb_range("2026-12-07", "2026-12-07")
    assert result == {"written": 1, "total": 1}
    assert written_docs[0]["code"] == "000062"
    assert written_docs[0]["net_buy_ratio"] == pytest.approx(60.0 / 140.0)


@pytest.mark.asyncio
async def test_sync_lhb_range_empty_result_returns_zero(monkeypatch):
    monkeypatch.setattr(db_module.db_manager, "init_mongodb", _noop)
    monkeypatch.setattr(sync_lhb, "_fetch_billboard_list", lambda start, end: [])

    result = await sync_lhb.sync_lhb_range("2026-12-07", "2026-12-07")
    assert result == {"written": 0, "total": 0}
