"""订单列表的日期条件：交易日、order_id 前缀、UTC created_at 都算同一天。"""

from datetime import datetime, timedelta, timezone

from web.backend.routers.orders import order_date_clause


def test_order_date_clause_covers_trade_date_and_utc_created_at():
    clause = order_date_clause("2026-12-09")
    ors = clause["$or"]
    assert {"trade_date": "2026-12-09"} in ors
    assert ors[1]["order_id"]["$regex"] == "^20261209"
    tz = datetime.now().astimezone().tzinfo
    start = datetime(2026, 12, 9, tzinfo=tz)
    end = start + timedelta(days=1)
    window = ors[2]["created_at"]
    assert window["$gte"] == start.astimezone(timezone.utc).isoformat()
    assert window["$lt"] == end.astimezone(timezone.utc).isoformat()
