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
async def test_track_entry_prices_skips_same_day_entries():
    """当天新买入（entry_date==trade_date）：当天行情可能还没落库，不查询，
    也不报错，留给第二天再补。"""
    pipe = _offline_pipeline()
    qs = _FakeQSOhlcv({})
    pipe._query_service = qs
    positions = pd.DataFrame(
        [{"code": "600000", "weight": 0.1, "entry_date": "2024-06-05", "entry_price": None}]
    )
    out = await pipe._track_entry_prices(positions, "2024-06-05")
    assert out.iloc[0]["entry_price"] is None or out.iloc[0]["entry_price"] != out.iloc[0]["entry_price"]
    assert not qs.calls


@pytest.mark.asyncio
async def test_track_entry_prices_persists_across_days_without_requerying():
    pipe = _offline_pipeline()
    qs = _FakeQSOhlcv({"600000": _day("2024-06-01", open_=9.5, close=9.8)})
    pipe._query_service = qs
    day1 = pd.DataFrame(
        [{"code": "600000", "weight": 0.1, "entry_date": "2024-06-01", "entry_price": None}]
    )
    await pipe._track_entry_prices(day1, "2024-06-02")
    assert len(qs.calls) == 1

    # 第二天仍持有同一只、entry_price 依旧没传——应该直接用缓存，不用再查库
    day2 = pd.DataFrame(
        [{"code": "600000", "weight": 0.1, "entry_date": "2024-06-01", "entry_price": None}]
    )
    out2 = await pipe._track_entry_prices(day2, "2024-06-03")
    assert float(out2.iloc[0]["entry_price"]) == pytest.approx(9.5)
    assert len(qs.calls) == 1, "缓存命中，不该再查一次库"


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


def test_industry_narrow_max_weight_explicit_zero_empties_narrow_breadth():
    """2026-12-12 回归：rotation.py 原来写成
    `float(cfg.get("industry_narrow_max_weight", 0.30) or 0.30)`，
    `0.0 or 0.30` 会把显式配成 0 的收窄上限悄悄改回 0.30。

    构造：10 只候选里只有 1 只动量为正（positive_n=1），
    industry_min_positive_mom=2 触发"行业整体动量不足就收窄"这条规则。
    显式把 industry_narrow_max_weight 配成 0——修复前会被静默改回 0.30、
    选中的那只还能留下 30% 权重；修复后应该被压到 0，整组返回空字典。"""
    n = 80
    flat = [100.0] * n
    winner = []
    px = 100.0
    for i in range(n):
        wobble = 1.01 if i % 5 == 0 else 0.997
        px *= 1.01 * wobble
        winner.append(px)
    closes = {code: list(flat) for code in INDUSTRY_ETFS}
    closes[INDUSTRY_ETFS[0]] = list(winner)
    closes["399300"] = list(flat)

    base_params = {
        "book_regime": {
            "top_n": 4,
            "rank_buffer": 0,
            "industry_min_positive_mom": 2,
        }
    }
    # 先确认不收窄时这只 ETF 本该正常入选（排除“根本没选出来”这种假阳性）。
    unclamped = industry_targets(closes, params=base_params)
    assert INDUSTRY_ETFS[0] in unclamped

    narrowed_params = {
        "book_regime": {**base_params["book_regime"], "industry_narrow_max_weight": 0.0}
    }
    narrowed = industry_targets(closes, params=narrowed_params)
    assert narrowed == {}


def _flat_and_falling(n: int = 80) -> tuple[list[float], list[float]]:
    """flat 给指数和陪跑ETF，falling 给"已持有但门槛失败"的那只——20日动量
    明确为负，确保能真实触发门槛失败，不是碰巧算不出来。"""
    flat = [100.0] * n
    falling = []
    px = 100.0
    for i in range(n):
        wobble = 0.995 if i % 5 == 0 else 1.001
        px *= 0.995 * wobble
        falling.append(px)
    return flat, falling


def test_industry_min_hold_protects_against_gate_failure():
    """2026-12-12 新增：protected 里的代码即使动量门槛彻底失败（不是宽限期
    内的噪音，是真实下跌），也必须强制留在 chosen 里——这是"最短持有"要
    覆盖的第一种退出路径（门槛失败），比 exit_confirm_days 的宽限更强，
    不会被排名挤出。"""
    flat, falling = _flat_and_falling()
    closes = {code: list(flat) for code in INDUSTRY_ETFS}
    closes[INDUSTRY_ETFS[0]] = list(falling)
    closes["399300"] = list(flat)

    params = {
        "book_regime": {
            "top_n": 4,
            "rank_buffer": 0,
            "industry_exit_confirm_days": 0,  # 关掉宽限期，确保是 protected 在起作用，不是宽限期碰巧还没用完
        }
    }
    # 不保护：门槛失败的代码应该被正常淘汰。
    unprotected = industry_targets(
        closes, held=[INDUSTRY_ETFS[0]], params=params
    )
    assert INDUSTRY_ETFS[0] not in unprotected

    # 保护：同样的门槛失败，但因为还在最短持有期内，必须强制留住。
    protected = industry_targets(
        closes, held=[INDUSTRY_ETFS[0]], params=params, protected=[INDUSTRY_ETFS[0]]
    )
    assert INDUSTRY_ETFS[0] in protected


def test_industry_min_hold_protects_against_being_outranked():
    """2026-12-12 新增：覆盖第二种退出路径——门槛仍然通过，但被排名挤出
    top_n+rank_buffer 名额（之前完全是 0 天保护，这是用户要修的那个缺口）。"""
    n = 80
    flat = [100.0] * n
    # 构造 5 只都通过门槛的 ETF，但强度不同，排名严格递减
    closes: dict[str, list[float]] = {}
    for rank, code in enumerate(INDUSTRY_ETFS[:5]):
        px = 100.0
        series = []
        strength = 1.01 - rank * 0.001  # 排名越靠后，涨幅越小，但仍为正
        for i in range(n):
            wobble = 1.002 if i % 4 == 0 else 0.9995
            px *= strength * wobble
            series.append(px)
        closes[code] = series
    for code in INDUSTRY_ETFS[5:]:
        closes[code] = list(flat)
    closes["399300"] = list(flat)

    # top_n=4，rank_buffer=0：INDUSTRY_ETFS[4]（第5强，排名刚好在边界外）
    # 会被挤出去——先确认不保护时真的被挤出。
    params = {"book_regime": {"top_n": 4, "rank_buffer": 0}}
    unprotected = industry_targets(
        closes, held=[INDUSTRY_ETFS[4]], params=params
    )
    assert INDUSTRY_ETFS[4] not in unprotected

    # 保护后：排名依旧落在第5（被挤出），但因为在最短持有期内，必须强制留住。
    protected = industry_targets(
        closes, held=[INDUSTRY_ETFS[4]], params=params, protected=[INDUSTRY_ETFS[4]]
    )
    assert INDUSTRY_ETFS[4] in protected


def test_industry_min_hold_does_not_override_hard_stop_exclude():
    """止损（exclude）永远优先于最短持有（protected）——一只代码不会同时被
    两边判定，止损触发时即使还在最短持有期内也必须退出。"""
    flat, falling = _flat_and_falling()
    closes = {code: list(flat) for code in INDUSTRY_ETFS}
    closes[INDUSTRY_ETFS[0]] = list(falling)
    closes["399300"] = list(flat)
    params = {"book_regime": {"top_n": 4, "rank_buffer": 0}}

    out = industry_targets(
        closes,
        held=[INDUSTRY_ETFS[0]],
        params=params,
        exclude=[INDUSTRY_ETFS[0]],
        protected=[INDUSTRY_ETFS[0]],
    )
    assert INDUSTRY_ETFS[0] not in out
