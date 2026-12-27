"""DataQueryService（PostgreSQL 门面）：构造/单例与底层故障的接口约定。"""

import pytest

from test.store_fakes import FakeMarketStore
from zstock.data_management.query_service import DataQueryService, get_data_query_service


def test_get_data_query_service_singleton(monkeypatch):
    import zstock.data_management.query_service as qs

    monkeypatch.setattr(qs.DataQueryService, "_instance", None)
    a = qs.get_data_query_service()
    b = get_data_query_service()
    assert a is b
    assert isinstance(a, DataQueryService)
    DataQueryService.reset_instance()
    c = get_data_query_service()
    assert c is not a


def test_construction_has_no_storage_side_effects(monkeypatch):
    """构造不做任何 IO（连接池按需建立）：连不上库也能构造，错误在查询时暴露。"""
    import zstock.data_management.db.connection as conn

    def _boom(*_a, **_k):
        raise AssertionError("构造不应初始化存储/连接池")

    monkeypatch.setattr(conn, "get_pool", _boom)
    svc = DataQueryService()
    assert isinstance(svc, DataQueryService)


@pytest.mark.asyncio
async def test_query_errors_surface_from_store(monkeypatch):
    """底层存储故障按各方法既有约定收敛：直接抛 / ValueError / 空容器。"""
    FakeMarketStore().install(monkeypatch)
    import zstock.data_management.stores.market_store as ms

    async def _boom(*_a, **_k):
        raise RuntimeError("pg down")

    monkeypatch.setattr(ms, "ohlcv_rows", _boom)
    svc = DataQueryService()
    # get_ohlcv 不包装底层异常，直接向上抛
    with pytest.raises(RuntimeError, match="pg down"):
        await svc.get_ohlcv("603201", "2024-01-02", "2024-01-02")
    # 交易日代码查询失败按空结果处理（PIT 宇宙退化为不过滤）
    monkeypatch.setattr(ms, "traded_codes", _boom)
    assert await svc.get_traded_codes_on("2024-01-02") == []
    assert await svc.get_traded_codes_between("2024-01-02", "2024-01-03") == []
