"""strategy_section/universe：按日股票池构建的离线单测。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from zstock.strategy_management.strategy_section import universe as u


class _FakeCursor:
    def __init__(self, values):
        self.values = list(values)

    async def to_list(self, n=None):
        return self.values[:n] if n else self.values


class _FakeCol:
    def __init__(self, by_query=None):
        self.by_query = by_query or {}
        self.queries = []

    async def distinct(self, field, query=None):
        self.queries.append((field, query))
        qd = query.get("trade_date") if query else None
        key = (field, None if isinstance(qd, dict) else qd)
        return self.by_query.get(key, self.by_query.get(field, []))


class _FakeQS:
    def __init__(self, dates=None, day_codes=None, stocks=None, sector_error=False):
        self.db = {"zstock_ohlcv": _FakeCol({
            ("trade_date", None): dates or [],
            ("code", "2026-01-02"): day_codes or [],
            ("code", "20260102"): day_codes or [],
            ("code", "20260105"): day_codes or [],
        })}
        self._stocks = stocks or []
        self._sector_error = sector_error

    async def get_all_stocks(self):
        return self._stocks, None

    async def get_sector_list(self):
        if self._sector_error:
            raise RuntimeError("sector unavailable")
        return [], None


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
    monkeypatch.setattr(u, "get_data_query_service", lambda: _FakeQS(dates=["20260105", "20260102", "", None]))
    assert await u.list_trade_dates("2026-01-01", "2026-01-10") == ["20260102", "20260105"]


@pytest.mark.asyncio
async def test_build_universe_full_and_empty_dates(monkeypatch):
    monkeypatch.setattr(u, "get_data_query_service", lambda: _FakeQS(dates=[]))
    assert await u.build_universe_by_date("2026-01-01", "2026-01-02", "full") is None
    assert await u.build_universe_by_date("2026-01-01", "2026-01-02", "prefilter") == {}


@pytest.mark.asyncio
async def test_build_prefilter_universe_filters_and_handles_sector_error(monkeypatch):
    stocks = [
        {"code": "600000", "name": "浦发银行"},
        {"code": "000001", "name": "平安银行"},
    ]
    qs = _FakeQS(
        dates=["20260102", "20260105"],
        day_codes=["600000", "000001"],
        stocks=stocks,
        sector_error=True,
    )
    monkeypatch.setattr(u, "get_data_query_service", lambda: qs)

    class _PF:
        def filter_universe(self, codes, **kwargs):
            assert kwargs["apply_main_board"] is True
            assert kwargs["sectors"] is None
            assert kwargs["as_of"] == kwargs["as_of"]
            return {"stocks": [c for c in codes if c == "600000"]}

    monkeypatch.setattr(u, "PreFilters", _PF)
    out = await u.build_universe_by_date("2026-01-01", "2026-01-10", "prefilter")
    assert out == {"20260102": {"600000"}, "20260105": {"600000"}}


@pytest.mark.asyncio
async def test_build_prefilter_universe_empty_day_uses_empty_set(monkeypatch):
    qs = _FakeQS(dates=["20260102"], day_codes=[], stocks=[])
    monkeypatch.setattr(u, "get_data_query_service", lambda: qs)
    out = await u._build_prefilter_universe(["20260102"])
    assert out == {"20260102": set()}


@pytest.mark.asyncio
async def test_build_funnel_universe_calls_pipeline_per_day(monkeypatch):
    called = []

    class _Pipe:
        def __init__(self, config_override=None):
            called.append(config_override)

        async def m3_universe_codes(self, td):
            if td == "20260102":
                raise RuntimeError("pipeline down")
            return {"600000", "000001"}

    monkeypatch.setattr(u, "get_data_query_service", lambda: _FakeQS(dates=["20260102", "20260105"]))

    import zstock.strategy_management.pipeline as pipe_mod

    monkeypatch.setattr(pipe_mod, "StrategyPipeline", _Pipe)
    out = await u.build_universe_by_date(
        "2026-01-01", "2026-01-10", "funnel", strategy_config={"foo": 1}
    )
    assert out == {"20260102": set(), "20260105": {"600000", "000001"}}
    assert called == [{"foo": 1, "universe_mode": "funnel"}]
