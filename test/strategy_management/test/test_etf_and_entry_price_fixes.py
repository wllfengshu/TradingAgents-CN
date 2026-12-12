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

from zstock.strategy_management.market_book import INDUSTRY_ETFS, positions_to_weights_frame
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


def test_etf_hard_stop_pct_reads_config_and_respects_enabled_flag():
    pipe = _offline_pipeline()
    assert pipe._etf_hard_stop_pct() == pytest.approx(-0.06)
    pipe.config.setdefault("book_regime", {})["etf_hard_stop_enabled"] = False
    assert pipe._etf_hard_stop_pct() is None
    pipe.config["book_regime"]["etf_hard_stop_enabled"] = True
    pipe.config["book_regime"]["etf_hard_stop_pct"] = -0.10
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
async def test_etf_stops_from_positions_triggers_on_low_breach_and_self_heals():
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
async def test_etf_stops_from_positions_same_day_buy_exempt_and_bank_gold_covered():
    pipe = _offline_pipeline()
    fake_qs = _FakeQS(
        {
            "518880": _bar("2024-06-05", low=0.80, close=0.82),  # 黄金跌破止损
            "512800": _bar("2024-06-05", low=0.95, close=0.97),  # 银行没跌破
        }
    )
    pipe._query_service = fake_qs

    positions = pd.DataFrame(
        [
            # 黄金今天刚买（entry_date==trade_date）：买入当天不触发，哪怕已经跌破
            {"code": "518880", "weight": 0.3, "entry_price": 1.0, "entry_date": "2024-06-05"},
            {"code": "512800", "weight": 0.3, "entry_price": 1.0, "entry_date": "2024-06-01"},
        ]
    )
    blocked = await pipe._etf_stops_from_positions(positions, None, "2024-06-05")
    assert blocked == set()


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


def test_industry_targets_combo_rank_score_prefers_steady_over_jumpy():
    """2026-12-12 新增：industry_rank_score="combo" 时排序分换成"纯动量+
    风险调整动量+趋势稳定度"三者当天横截面百分位排名的等权均值，默认仍是
    "momentum"（纯动量），不改变现有生产行为。

    构造两只 ETF：A 平稳上涨（波动小、全程上涨），B 大部分时间平淡、靠
    窗口末尾单日跳涨把 20 日动量拉得比 A 高，但波动大、上涨天数占比低。
    默认模式（纯动量）应该选 B；combo 模式应该选 A——这正是样本外 IC
    检验（research_etf_rotation_ic.py）显示能在 2023/2024 两个坏年份把
    "显著为负"的 IC 降到接近噪音水平的那个排序分。"""
    n = 80
    a: list[float] = []
    px = 100.0
    for i in range(n):
        wobble = 1.002 if i % 3 == 0 else 0.9995
        px *= 1.003 * wobble
        a.append(px)
    b: list[float] = []
    px = 100.0
    for i in range(n):
        if i == n - 3:
            px *= 1.20
        else:
            wobble = 1.004 if i % 2 == 0 else 0.996
            px *= wobble
        b.append(px)

    closes = {code: [100.0] * n for code in INDUSTRY_ETFS}
    closes[INDUSTRY_ETFS[0]] = list(a)
    closes[INDUSTRY_ETFS[1]] = list(b)
    closes["399300"] = [100.0] * n

    only_one = {"top_n": 1, "rank_buffer": 0}
    default_pick = industry_targets(closes, params={"book_regime": only_one})
    assert INDUSTRY_ETFS[1] in default_pick and INDUSTRY_ETFS[0] not in default_pick

    combo_pick = industry_targets(
        closes,
        params={"book_regime": {**only_one, "industry_rank_score": "combo"}},
    )
    assert INDUSTRY_ETFS[0] in combo_pick and INDUSTRY_ETFS[1] not in combo_pick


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
