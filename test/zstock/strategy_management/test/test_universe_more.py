"""strategy_section/universe：按日股票池构建的离线单测。"""

from __future__ import annotations

import pytest

from test.store_fakes import FakeMarketStore
from zstock.strategy_management.strategy_section import universe as u


class _FakeQS:
    def __init__(self, stocks=None, sector_error=False):
        self._stocks = stocks or []
        self._sector_error = sector_error

    async def get_all_stocks(self):
        return self._stocks, None

    async def get_sector_list(self):
        if self._sector_error:
            raise RuntimeError("sector unavailable")
        return [], None


def _market(monkeypatch, rows):
    """rows: [(code, trade_date), ...] 写入 FakeMarketStore 的 OHLCV。"""
    market = FakeMarketStore()
    for code, day in rows:
        market.ohlcv.append({"code": code, "trade_date": day, "period": "D"})
    market.install(monkeypatch)
    return market


@pytest.mark.parametrize(
    "mode,default,expected",
    [
        (None, "full", "full"),
        (" FULL ", "full", "full"),
        ("Prefilter", "full", "prefilter"),
        ("funnel", "full", "funnel"),
        (None, "prefilter", "prefilter"),
    ],
)
def test_normalize_universe_mode(mode, default, expected):
    assert u.normalize_universe_mode(mode, default=default) == expected


def test_normalize_universe_mode_rejects_unknown():
    with pytest.raises(ValueError, match="不支持的 universe_mode"):
        u.normalize_universe_mode("bogus")


@pytest.mark.asyncio
async def test_list_trade_dates_sorted_and_filtered(monkeypatch):
    _market(monkeypatch, [
        ("600000", "2026-01-05"),
        ("600000", "2026-01-02"),
        ("600000", "2026-01-15"),  # 区间外
    ])
    assert await u.list_trade_dates("2026-01-01", "2026-01-10") == ["2026-01-02", "2026-01-05"]


@pytest.mark.asyncio
async def test_build_universe_full_and_empty_dates(monkeypatch):
    _market(monkeypatch, [])
    assert await u.build_universe_by_date("2026-01-01", "2026-01-02", "full") is None
    assert await u.build_universe_by_date("2026-01-01", "2026-01-02", "prefilter") == {}


@pytest.mark.asyncio
async def test_build_prefilter_universe_filters_and_handles_sector_error(monkeypatch):
    stocks = [
        {"code": "600000", "name": "浦发银行"},
        {"code": "000001", "name": "平安银行"},
    ]
    qs = _FakeQS(stocks=stocks, sector_error=True)
    _market(monkeypatch, [
        ("600000", "2026-01-02"), ("000001", "2026-01-02"),
        ("600000", "2026-01-05"), ("000001", "2026-01-05"),
    ])
    monkeypatch.setattr(u, "get_data_query_service", lambda: qs)

    class _PF:
        def filter_universe(self, codes, **kwargs):
            assert kwargs["apply_main_board"] is True
            assert kwargs["sectors"] is None
            assert kwargs["as_of"] == kwargs["as_of"]
            return {"stocks": [c for c in codes if c == "600000"]}

    monkeypatch.setattr(u, "PreFilters", _PF)
    out = await u.build_universe_by_date("2026-01-01", "2026-01-10", "prefilter")
    assert out == {"2026-01-02": {"600000"}, "2026-01-05": {"600000"}}


@pytest.mark.asyncio
async def test_build_prefilter_universe_empty_day_uses_empty_set(monkeypatch):
    _market(monkeypatch, [])
    monkeypatch.setattr(u, "get_data_query_service", lambda: _FakeQS(stocks=[]))
    out = await u._build_prefilter_universe(["2026-01-02"])
    assert out == {"2026-01-02": set()}


@pytest.mark.asyncio
async def test_build_funnel_universe_calls_pipeline_per_day(monkeypatch):
    called = []

    class _Pipe:
        def __init__(self, config_override=None):
            called.append(config_override)

        async def m3_universe_codes(self, td):
            if td == "2026-01-02":
                raise RuntimeError("pipeline down")
            return {"600000", "000001"}

    _market(monkeypatch, [("600000", "2026-01-02"), ("600000", "2026-01-05")])
    import zstock.strategy_management.pipeline as pipe_mod

    monkeypatch.setattr(pipe_mod, "StrategyPipeline", _Pipe)
    out = await u.build_universe_by_date(
        "2026-01-01", "2026-01-10", "funnel", strategy_config={"foo": 1}
    )
    assert out == {"2026-01-02": set(), "2026-01-05": {"600000", "000001"}}
    assert called == [{"foo": 1, "universe_mode": "funnel"}]
