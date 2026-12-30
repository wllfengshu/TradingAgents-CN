"""2026-12-10：行业ETF/黄金/银行止损 + 实盘 entry_price/entry_date 回填修复。

覆盖：
1. positions_to_weights_frame 把 QMT 的 cost_price 映射为 entry_price。
2. StrategyPipeline._track_entry_dates 回填/跨日跟踪 entry_date，不覆盖已有效值。
3. StrategyPipeline._etf_hard_stop_pct 读配置、_price_stop_block 的止损判断
   （含 ohlcv_by_code 缺失时的自愈查询）。
4. industry_targets 的 exclude 参数：硬性排除，不走 rank_buffer 容忍带。
"""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from zstock.common.book_codes import INDUSTRY_ETFS
from zstock.strategy_management.market_book import positions_to_weights_frame
from zstock.strategy_management.pipeline import StrategyPipeline
from zstock.strategy_management.strategy_etf import industry_targets


def test_positions_to_weights_frame_maps_cost_price_to_entry_price():
    positions = [
        {"code": "600000", "market_value": 10000.0, "cost_price": 12.5, "volume": 1000, "current_price": 10.0},
        {"code": "512800", "market_value": 3000.0, "cost_price": 0.0, "volume": 1000, "current_price": 3.0},
    ]
    df = positions_to_weights_frame(positions, total_capital=100000.0)
    assert "entry_price" in df.columns
    row0 = df[df["code"] == "600000"].iloc[0]
    assert row0["entry_price"] == pytest.approx(12.5)
    # cost_price<=0 当作缺失，不是合法入场价
    row1 = df[df["code"] == "512800"].iloc[0]
    assert row1["entry_price"] is None or row1["entry_price"] != row1["entry_price"]


def test_positions_to_weights_frame_duck_typed_object_also_gets_entry_price():
    pos = SimpleNamespace(code="600000", market_value=10000.0, cost_price=8.8)
    df = positions_to_weights_frame([pos], total_capital=100000.0)
    assert float(df.iloc[0]["entry_price"]) == pytest.approx(8.8)


def _offline_pipeline() -> StrategyPipeline:
    """不碰 Mongo：signals=object() 让构造函数跳过 get_data_query_service()。"""
    return StrategyPipeline(signals=object())


def test_track_entry_dates_backfills_new_and_keeps_existing_valid():
    pipe = _offline_pipeline()
    # 第一次看到 A（无 entry_date）：记为今天；B 已经带着有效 entry_date：保留原值不覆盖
    positions = pd.DataFrame(
        [
            {"code": "A", "weight": 0.2, "entry_date": None},
            {"code": "B", "weight": 0.1, "entry_date": "2024-01-01"},
        ]
    )
    out = pipe._track_entry_dates(positions, "2024-06-01")
    a_row = out[out["code"] == "A"].iloc[0]
    b_row = out[out["code"] == "B"].iloc[0]
    assert str(a_row["entry_date"])[:10] == "2024-06-01"
    assert str(b_row["entry_date"])[:10] == "2024-01-01"
    assert pipe._entry_dates == {"A": "2024-06-01", "B": "2024-01-01"}


def test_track_entry_dates_persists_across_days_and_drops_closed_positions():
    pipe = _offline_pipeline()
    day1 = pd.DataFrame([{"code": "A", "weight": 0.2, "entry_date": None}])
    pipe._track_entry_dates(day1, "2024-06-01")
    assert pipe._entry_dates["A"] == "2024-06-01"

    # 第二天仍持有 A，QMT/影子账依旧不会带 entry_date —— 应该沿用昨天记的日期，不是今天
    day2 = pd.DataFrame([{"code": "A", "weight": 0.2, "entry_date": None}])
    out2 = pipe._track_entry_dates(day2, "2024-06-05")
    assert str(out2.iloc[0]["entry_date"])[:10] == "2024-06-01"

    # 第三天 A 已经不在持仓里（清仓）：状态要清掉，之后重新买入算全新入场
    day3 = pd.DataFrame([{"code": "B", "weight": 0.3, "entry_date": None}])
    pipe._track_entry_dates(day3, "2024-06-10")
    assert "A" not in pipe._entry_dates


class _FakeQSOhlcv:
    """只实现 get_ohlcv_batch，固定返回预置的逐只 DataFrame。"""

    def __init__(self, frames: dict):
        self._frames = frames
        self.calls: list[list[str]] = []

    async def get_ohlcv_batch(self, codes, start, end, **kwargs):
        self.calls.append(list(codes))
        return {c: self._frames[c] for c in codes if c in self._frames}


def _day(trade_date: str, open_: float, close: float) -> pd.DataFrame:
    return pd.DataFrame([{"trade_date": trade_date, "open": open_, "close": close}])


@pytest.mark.asyncio
async def test_track_entry_prices_backfills_from_entry_date_open():
    """2026-12-12 新增：entry_price 缺失但 entry_date 有效时，查 entry_date
    当天的开盘价回填——和回测新开仓按开盘成交的口径一致。"""
    pipe = _offline_pipeline()
    pipe._query_service = _FakeQSOhlcv({"600000": _day("2024-06-01", open_=9.5, close=9.8)})
    positions = pd.DataFrame(
        [{"code": "600000", "weight": 0.1, "entry_date": "2024-06-01", "entry_price": None}]
    )
    out = await pipe._track_entry_prices(positions, "2024-06-05")
    row = out[out["code"] == "600000"].iloc[0]
    assert float(row["entry_price"]) == pytest.approx(9.5)
    assert pipe._entry_prices["600000"] == pytest.approx(9.5)


@pytest.mark.asyncio
async def test_track_entry_prices_falls_back_to_close_when_open_missing():
    pipe = _offline_pipeline()
    frame = pd.DataFrame([{"trade_date": "2024-06-01", "open": None, "close": 9.8}])
    pipe._query_service = _FakeQSOhlcv({"600000": frame})
    positions = pd.DataFrame(
        [{"code": "600000", "weight": 0.1, "entry_date": "2024-06-01", "entry_price": None}]
    )
    out = await pipe._track_entry_prices(positions, "2024-06-05")
    assert float(out.iloc[0]["entry_price"]) == pytest.approx(9.8)


@pytest.mark.asyncio
async def test_track_entry_prices_does_not_overwrite_existing_valid_value():
    pipe = _offline_pipeline()
    qs = _FakeQSOhlcv({"600000": _day("2024-06-01", open_=9.5, close=9.8)})
    pipe._query_service = qs
    positions = pd.DataFrame(
        [{"code": "600000", "weight": 0.1, "entry_date": "2024-06-01", "entry_price": 7.0}]
    )
    out = await pipe._track_entry_prices(positions, "2024-06-05")
    assert float(out.iloc[0]["entry_price"]) == pytest.approx(7.0)
    assert not qs.calls, "已经有合法 entry_price 的行不该触发任何查询"


@pytest.mark.asyncio
async def test_track_entry_prices_covers_same_day_entries():
    """收盘后运行，当天开盘价已经入库，当天买入的也要有入场价。"""
    pipe = _offline_pipeline()
    pipe._query_service = _FakeQSOhlcv({"600000": _day("2024-06-05", open_=9.5, close=9.8)})
    positions = pd.DataFrame(
        [{"code": "600000", "weight": 0.1, "entry_date": "2024-06-05", "entry_price": None}]
    )
    out = await pipe._track_entry_prices(positions, "2024-06-05")
    assert float(out.iloc[0]["entry_price"]) == pytest.approx(9.5)


@pytest.mark.asyncio
async def test_entry_price_follows_ex_dividend_rebase():
    """除权后库内历史整体缩放，买入价要跟着变，不能把分红当成亏损止损。"""
    pipe = _offline_pipeline()
    pipe.config.setdefault("exit_rules", {}).update(hard_stop_enabled=True, hard_stop_loss_pct=-0.08)
    pos = pd.DataFrame([{"code": "600000", "weight": 0.1, "entry_date": "2024-06-03"}])
    for day, scale in (("2024-06-04", 1.0), ("2024-06-05", 0.9)):  # 第二天除权 10%
        px = [10.0 * scale] * 3
        pipe._query_service = _FakeQSOhlcv({"600000": pd.DataFrame(
            {"trade_date": ["2024-06-03", "2024-06-04", "2024-06-05"], "open": px, "close": px})})
        out = await pipe._track_entry_prices(pos, day)
        assert float(out.iloc[0]["entry_price"]) == pytest.approx(10.0 * scale)
        assert await pipe._stops_from_positions(out, None, day) == set()


@pytest.mark.asyncio
async def test_track_entry_prices_drops_cache_when_position_closed():
    pipe = _offline_pipeline()
    pipe._query_service = _FakeQSOhlcv({"600000": _day("2024-06-01", open_=9.5, close=9.8)})
    day1 = pd.DataFrame(
        [{"code": "600000", "weight": 0.1, "entry_date": "2024-06-01", "entry_price": None}]
    )
    await pipe._track_entry_prices(day1, "2024-06-02")
    assert "600000" in pipe._entry_prices

    day2 = pd.DataFrame([{"code": "600001", "weight": 0.1, "entry_date": "2024-06-02", "entry_price": None}])
    await pipe._track_entry_prices(day2, "2024-06-03")
    assert "600000" not in pipe._entry_prices


@pytest.mark.asyncio
async def test_track_entry_prices_wrong_day_bar_is_rejected():
    """查到的 bar 如果不恰好落在 entry_date 当天（比如停牌缺数据，查询窗口
    里只有更早的一根），不能拿来当这一天的成交价——宁可继续缺着。"""
    pipe = _offline_pipeline()
    pipe._query_service = _FakeQSOhlcv({"600000": _day("2024-05-28", open_=9.0, close=9.1)})
    positions = pd.DataFrame(
        [{"code": "600000", "weight": 0.1, "entry_date": "2024-06-01", "entry_price": None}]
    )
    out = await pipe._track_entry_prices(positions, "2024-06-05")
    val = out.iloc[0]["entry_price"]
    assert val is None or val != val
    assert "600000" not in pipe._entry_prices


def test_export_and_load_runtime_state_roundtrips_entry_prices():
    pipe = _offline_pipeline()
    pipe._entry_prices = {"600000": 9.5, "512800": 3.2}
    state = pipe.export_runtime_state()
    assert state["entry_prices"] == {"600000": 9.5, "512800": 3.2}

    pipe2 = _offline_pipeline()
    pipe2.load_runtime_state(state)
    assert pipe2._entry_prices == {"600000": 9.5, "512800": 3.2}


def test_etf_hard_stop_pct_reads_config_and_respects_enabled_flag():
    pipe = _offline_pipeline()
    assert pipe._etf_hard_stop_pct() == pytest.approx(-0.06)
    pipe.config.setdefault("book_regime", {})["etf_hard_stop_enabled"] = False
    assert pipe._etf_hard_stop_pct() is None
    pipe.config["book_regime"]["etf_hard_stop_enabled"] = True
    pipe.config["book_regime"]["etf_hard_stop_pct"] = -0.10
    assert pipe._etf_hard_stop_pct() == pytest.approx(-0.10)


def test_gold_hard_stop_pct_is_independent_of_etf_hard_stop_pct():
    """2026-12-13：行业ETF轮动池和黄金原来共用同一个 etf_hard_stop_pct，
    现在拆成两个独立配置键，默认值相同但互不影响。"""
    pipe = _offline_pipeline()
    assert pipe._gold_hard_stop_pct() == pytest.approx(-0.06)
    pipe.config["book_regime"]["etf_hard_stop_pct"] = -0.10
    # 只改了行业ETF那一个键，黄金的默认值不受影响。
    assert pipe._etf_hard_stop_pct() == pytest.approx(-0.10)
    assert pipe._gold_hard_stop_pct() == pytest.approx(-0.06)
    pipe.config["book_regime"]["gold_hard_stop_pct"] = -0.03
    assert pipe._gold_hard_stop_pct() == pytest.approx(-0.03)
    assert pipe._etf_hard_stop_pct() == pytest.approx(-0.10)


class _FakeQS:
    """只实现 get_ohlcv_batch，用于验证 _price_stop_block 的自愈查询路径。"""

    def __init__(self, frames: dict):
        self._frames = frames
        self.calls: list[list[str]] = []

    async def get_ohlcv_batch(self, codes, start, end, **kwargs):
        self.calls.append(list(codes))
        return {c: self._frames[c] for c in codes if c in self._frames}


def _bar(trade_date: str, low: float, close: float) -> pd.DataFrame:
    return pd.DataFrame([{"trade_date": trade_date, "low": low, "close": close}])


@pytest.mark.asyncio
async def test_etf_stops_from_positions_triggers_on_close_and_self_heals():
    pipe = _offline_pipeline()
    fake_qs = _FakeQS({"515220": _bar("2024-06-05", low=0.90, close=0.92)})
    pipe._query_service = fake_qs

    positions = pd.DataFrame(
        [{"code": "515220", "weight": 0.2, "entry_price": 1.0, "entry_date": "2024-06-01"}]
    )
    # ohlcv_by_code 故意传 None（模拟实盘 web/backend 一直没传的历史状况）：
    # 止损判断必须自己查到数据，不能因为没收到 ohlcv_by_code 就放行。
    blocked = await pipe._etf_stops_from_positions(positions, None, "2024-06-05")
    assert blocked == {"515220"}
    assert fake_qs.calls, "应该走自愈查询，不是直接放行"


@pytest.mark.asyncio
async def test_etf_stops_from_positions_uses_independent_gold_and_etf_thresholds():
    """黄金止损线收紧到 -3%，行业ETF止损线仍是 -6%：同样跌破买入价 4%，
    行业ETF不该触发（没到6%），黄金应该触发（超过3%）——证明两条线现在
    是真的独立生效，不是共用同一个数字算出来的巧合。"""
    pipe = _offline_pipeline()
    pipe.config.setdefault("book_regime", {})["gold_hard_stop_pct"] = -0.03
    fake_qs = _FakeQS(
        {
            "518880": _bar("2024-06-05", low=0.96, close=0.97),  # 跌 4%，超过黄金的3%止损线
            "512480": _bar("2024-06-05", low=0.96, close=0.97),  # 跌 4%，没到ETF的6%止损线
        }
    )
    pipe._query_service = fake_qs

    positions = pd.DataFrame(
        [
            {"code": "518880", "weight": 0.3, "entry_price": 1.0, "entry_date": "2024-06-01"},
            {"code": "512480", "weight": 0.3, "entry_price": 1.0, "entry_date": "2024-06-01"},
        ]
    )
    blocked = await pipe._etf_stops_from_positions(positions, None, "2024-06-05")
    assert blocked == {"518880"}


@pytest.mark.asyncio
async def test_stop_looks_at_close_only_and_covers_same_day_buys():
    pipe = _offline_pipeline()
    pipe._query_service = _FakeQS(
        {
            "518880": _bar("2024-06-05", low=0.90, close=0.93),  # 当天买入，收盘跌破 6%
            "512800": _bar("2024-06-05", low=0.80, close=0.97),  # 盘中刺破，收盘收回
        }
    )
    positions = pd.DataFrame(
        [
            {"code": "518880", "weight": 0.3, "entry_price": 1.0, "entry_date": "2024-06-05"},
            {"code": "512800", "weight": 0.3, "entry_price": 1.0, "entry_date": "2024-06-01"},
        ]
    )
    assert await pipe._etf_stops_from_positions(positions, None, "2024-06-05") == {"518880"}


@pytest.mark.asyncio
async def test_stops_from_positions_stock_path_unaffected_by_etf_codes():
    """股票止损（is_stock 过滤）不会被 ETF 代码误触发，二者互相独立。"""
    pipe = _offline_pipeline()
    pipe.config.setdefault("exit_rules", {})["hard_stop_enabled"] = True
    pipe.config["exit_rules"]["hard_stop_loss_pct"] = -0.08
    fake_qs = _FakeQS({"600000": _bar("2024-06-05", low=0.90, close=0.92)})
    pipe._query_service = fake_qs

    positions = pd.DataFrame(
        [{"code": "600000", "weight": 0.2, "entry_price": 1.0, "entry_date": "2024-06-01"}]
    )
    blocked = await pipe._stops_from_positions(positions, None, "2024-06-05")
    assert blocked == {"600000"}



def test_industry_targets_exclude_hard_removes_even_when_held():
    """exclude 里的代码即使在 held 里也不会被 rank_buffer 容忍带留住。"""
    n = 80
    flat = [100.0] * n
    # 纯复利上涨日收益是常数，年化波动算出来是 0，会被 vol 过滤踢掉；
    # 加个 wobble 制造真实波动，和 test_market_book.py 里验证过的写法一致。
    up = []
    px = 100.0
    for i in range(n):
        wobble = 1.01 if i % 5 == 0 else 0.997
        px *= 1.01 * wobble
        up.append(px)
    closes = {code: list(flat) for code in INDUSTRY_ETFS}
    closes[INDUSTRY_ETFS[0]] = list(up)
    closes["399300"] = list(flat)

    # 不排除时，上涨的 INDUSTRY_ETFS[0] 应该正常入选
    normal = industry_targets(closes, held=[INDUSTRY_ETFS[0]])
    assert INDUSTRY_ETFS[0] in normal

    # 排除后（模拟它今天刚触发止损），即使继续传 held，也不能再入选
    excluded = industry_targets(
        closes, held=[INDUSTRY_ETFS[0]], exclude=[INDUSTRY_ETFS[0]]
    )
    assert INDUSTRY_ETFS[0] not in excluded
