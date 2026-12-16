from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_resolve_stock_names_known_etf():
    from web.backend.stock_names import resolve_stock_names

    m = await resolve_stock_names(None, ["511090", "511090.SH"])
    assert m["511090"] == "30年国债 ETF"


@pytest.mark.asyncio
async def test_resolve_stock_names_mongo():
    from web.backend.stock_names import resolve_stock_names

    class FakeCursor:
        def __init__(self, rows):
            self._rows = rows

        def __aiter__(self):
            self._i = 0
            return self

        async def __anext__(self):
            if self._i >= len(self._rows):
                raise StopAsyncIteration
            row = self._rows[self._i]
            self._i += 1
            return row

    class FakeColl:
        def find(self, query, projection):
            return FakeCursor([{"code": "600000", "name": "浦发银行"}])

    class FakeDb:
        def __getitem__(self, name):
            return FakeColl()

    m = await resolve_stock_names(FakeDb(), ["600000"])
    assert m["600000"] == "浦发银行"

