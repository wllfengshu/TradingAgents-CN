"""订单列表的日期条件：交易日、order_id 前缀、上海 created_at 都算同一天。

2026-12-18 起订单/委托/成交时间统一写上海 ISO(+08:00)，[:10] 就是上海
自然日；改造前的历史文档是 UTC ISO(+00:00)，保留一路 UTC 范围兼容。
"""

from datetime import datetime, timedelta, timezone

from web.backend.routers.orders import order_date_clause


def test_order_date_clause_covers_trade_date_and_shanghai_created_at():
    clause = order_date_clause("2026-12-09")
    ors = clause["$or"]
    assert {"trade_date": "2026-12-09"} in ors
    assert ors[1]["order_id"]["$regex"] == "^20261209"

    # 新口径：上海 ISO 的日期前缀范围（同格式字符串可字典序比较）
    window = ors[2]["created_at"]
    assert window["$gte"] == "2026-12-09"
    assert window["$lt"] == "2026-12-10"

    # 旧口径：历史 UTC ISO 文档，上海 12-09 00:00 == UTC 12-08 16:00
    legacy = ors[3]["created_at"]
    assert legacy["$gte"] == "2026-12-08T16:00:00+00:00"
    assert legacy["$lt"] == "2026-12-09T16:00:00+00:00"
