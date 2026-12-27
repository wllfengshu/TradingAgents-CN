"""订单列表的日期条件：交易日、order_id 前缀、上海 created_at 都算同一天。

2026-12-18 起订单/委托/成交时间统一写上海 ISO(+08:00)，[:10] 就是上海
自然日；改造前的历史文档是 UTC ISO(+00:00)，保留一路 UTC 范围兼容。
迁移到 PostgreSQL 后该口径收敛到 ``order_store._day_cond``（SQL 条件 + 参数）。
"""

from __future__ import annotations

import pytest

from zstock.data_management.stores.order_store import _day_cond


def test_order_day_cond_covers_trade_date_and_shanghai_created_at():
    sql, params = _day_cond("2026-12-09")
    assert "payload->>'trade_date' = %s" in sql
    assert "order_id LIKE %s" in sql
    # created_at 必须按 timestamptz 解析比较（不能用文本与 UTC 边界串字典序比，
    # 否则 +08:00 的 16:00 之后订单会同时命中次日）；脏值先由正则护栏挡掉
    assert "payload->>'created_at' ~ '" in sql and "[T ][0-9]{2}:[0-9]{2}:[0-9]{2}" in sql
    assert "(payload->>'created_at')::timestamptz" in sql
    assert ">= %s::timestamptz" in sql and "< %s::timestamptz" in sql

    text, like, start_ts, end_ts = params
    assert text == "2026-12-09"
    assert like == "20261209%"
    # 上海自然日 12-09 的起止边界（带 +08:00 偏移，交给 PG 转 timestamptz）
    assert start_ts == "2026-12-09T00:00:00+08:00"
    assert end_ts == "2026-12-10T00:00:00+08:00"


def test_order_day_cond_rejects_bad_date():
    with pytest.raises(ValueError):
        _day_cond("not-a-date")
