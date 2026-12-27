from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_resolve_stock_names_known_etf():
    from web.backend.stock_names import resolve_stock_names

    m = await resolve_stock_names(None, ["511090", "511090.SH"])
    assert m["511090"] == "30年国债 ETF"


@pytest.mark.asyncio
async def test_resolve_stock_names_from_market_store(monkeypatch):
    """名称缺失时经 market_store.stock_names 读 stock_info / ohlcv.name。"""
    from test.store_fakes import FakeMarketStore
    from web.backend.stock_names import resolve_stock_names

    market = FakeMarketStore()
    market.stock_info_rows.append({"code": "600000", "name": "浦发银行"})
    market.install(monkeypatch)

    m = await resolve_stock_names(None, ["600000"])
    assert m["600000"] == "浦发银行"
