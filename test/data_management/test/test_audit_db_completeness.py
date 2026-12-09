"""audit_db_completeness.py 的两处修复：大表无日期字段时不能退化成全表
$group；_code_gaps 要兼容带横杠/不带横杠两种日期格式，和它的姊妹函数
（_distinct_dates_in_window / _dup_in_window）保持一致。

不复用 FakeCollection（它的 aggregate() 不支持 $facet），这里直接用最小的
record/stub 对象，只验证"调没调用 aggregate"和"传进去的 pipeline 长什么样"。
"""

from __future__ import annotations

import pytest

from zstock.data_management.script.audit_db_completeness import _code_gaps, _dup_in_window


class _ExplodingAggregate:
    """如果被调用就说明没有真的跳过——直接报错，比断言调用次数更直白。"""

    def aggregate(self, pipeline, **kwargs):
        raise AssertionError("不该对大表、无日期字段的集合跑 $group")


@pytest.mark.asyncio
async def test_dup_in_window_skips_large_table_without_date_field():
    col = _ExplodingAggregate()
    result = await _dup_in_window(
        col,
        key_fields=["task_id"],
        date_field=None,
        start="2026-01-01",
        end="2026-12-09",
        large=True,
    )
    assert result["checked"] is False
    assert result["reason"] == "large_without_date_field_skip_full_scan"


class _RecordingCursor:
    def __init__(self, docs):
        self._docs = docs

    async def to_list(self, n):
        return self._docs


class _RecordingAggregate:
    """记录最近一次 aggregate() 收到的 pipeline，供断言 $match 条件。"""

    def __init__(self, docs=None):
        self.last_pipeline = None
        self._docs = docs or []

    def aggregate(self, pipeline, **kwargs):
        self.last_pipeline = pipeline
        return _RecordingCursor(self._docs)


@pytest.mark.asyncio
async def test_code_gaps_queries_both_dashed_and_compact_date_formats():
    col = _RecordingAggregate(docs=[{"_id": "2026-12-01"}])
    await _code_gaps(
        col,
        code_field="symbol",
        date_field="trade_date",
        codes=["600000"],
        trade_days=["2026-12-01", "2026-12-02"],
        start="2026-12-01",
        end="2026-12-02",
    )
    match_stage = col.last_pipeline[0]["$match"]
    assert match_stage["symbol"] == "600000"
    or_clause = match_stage["$or"]
    assert {"trade_date": {"$gte": "2026-12-01", "$lte": "2026-12-02"}} in or_clause
    assert {"trade_date": {"$gte": "20261201", "$lte": "20261202"}} in or_clause


@pytest.mark.asyncio
async def test_code_gaps_computes_coverage_from_matched_dates():
    col = _RecordingAggregate(docs=[{"_id": "2026-12-01"}])
    result = await _code_gaps(
        col,
        code_field="symbol",
        date_field="trade_date",
        codes=["600000"],
        trade_days=["2026-12-01", "2026-12-02"],
        start="2026-12-01",
        end="2026-12-02",
    )
    row = result["worst"][0]
    assert row["code"] == "600000"
    assert row["have"] == 1
    assert row["expect"] == 2
    assert row["missing_n"] == 1
