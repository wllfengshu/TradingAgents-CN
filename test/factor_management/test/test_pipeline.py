"""管道静态方法 + 注入预计算缓存的 score_signals（2024-01-02 真实原始值）。"""

import pytest

from zstock.strategy_management.pipeline import StrategyPipeline
from test.factor_management.test.conftest import make_offline_pipeline
from zstock.strategy_management.strategy_section import schema as signal_schema


def test_unknown_export_raises():
    import zstock.factor_management as fm

    with pytest.raises(AttributeError):
        fm.definitely_missing
    with pytest.raises(AttributeError):
        getattr(fm, "FactorCalculator")


@pytest.mark.asyncio
async def test_detect_style_disabled_is_neutral(strategy_params):
    cfg = dict(strategy_params)
    cfg["style_switching"] = False
    pipe = make_offline_pipeline(cfg)
    out = await pipe._detect_style("2024-01-02")
    assert out["regime"] == "neutral"


@pytest.mark.asyncio
async def test_detect_style_uses_injected_index(strategy_params, hs300_ohlcv):
    pipe = make_offline_pipeline(strategy_params)
    out = await pipe._detect_style("2024-01-02", index_ohlcv=hs300_ohlcv)
    assert out["regime"] in {"momentum", "reversal", "neutral"}


@pytest.mark.asyncio
async def test_detect_style_query_failure_is_neutral(strategy_params):
    pipe = make_offline_pipeline(strategy_params)

    class QS:
        async def get_ohlcv(self, *args, **kwargs):
            raise RuntimeError("down")

    pipe._query_service = QS()
    out = await pipe._detect_style("2024-01-02")
    assert out["regime"] == "neutral"


def test_position_scale_overlay(strategy_params):
    # 2026-12-12：_output_position_scale/_resolve_position_scale/
    # market_overlay 都已删除（生产 position_scale_applied_in 一直是
    # "strategy"，那个分支从未真正生效过）；funnel.py 现在直接写死
    # `scale = 1.0`，没有方法可测，这个函数名保留只是为了不打乱下面
    # 仍然有效的 top_k 断言。
    pipe = make_offline_pipeline(strategy_params)
    # 2026-12-11 修复：真实 strategy_params.json 的 final_score 段现在是
    # 扁平的 top_k=4，没有 by_regime 分 regime 覆盖这件事了（历史上曾经按
    # regime 分过 3/5 两档，后来简化掉了）——"reversal" 没有专属覆盖时应该
    # 和 "momentum" 一样落回同一个扁平 top_k，不该假设一个已经不存在的
    # 分档值 3。
    assert pipe._cfg_top_k("reversal") == int(strategy_params["final_score"]["top_k"])
    assert pipe._cfg_top_k("momentum") == int(strategy_params["final_score"]["top_k"])
    assert pipe._cfg_top_sectors() == int(strategy_params["sector_layer"]["top_sectors"])
    assert pipe._cfg_top_per_sector() == int(strategy_params["dragon_layer"]["top_per_sector"])
    w = pipe._cfg_final_weights()
    assert abs(w["sector"] + w["dragon"] + w["cooperative"] - 1.0) < 1e-9


def test_dedupe_keeps_higher_dragon_score():
    rows = [
        {"code": "603201", "dragon_score": 10, "sector_code": "A"},
        {"code": "603201", "dragon_score": 80, "sector_code": "B"},
        {"code": "000060", "dragon_score": 50, "sector_code": "C"},
        {"code": "", "dragon_score": 99},
    ]
    out = signal_schema.dedupe_candidates_by_code(rows)
    by_code = {r["code"]: r for r in out}
    assert by_code["603201"]["dragon_score"] == 80
    assert by_code["603201"]["sector_code"] == "B"
    assert "000060" in by_code


def test_empty_and_ranked_signals_schema(strategy_params):
    empty = signal_schema.empty_signals_df("2024-01-02", "red", 0.0)
    assert empty.empty
    assert empty.attrs["market_grade"] == "red"
    pipe = make_offline_pipeline(strategy_params)
    ranked = [
        {
            "code": "603201",
            "sector_code": "SW2汽车零部件",
            "final_score": 75.36,
            "dragon_score": 80.0,
            "force_composite_score": 50.0,
        },
        {
            "code": "000060",
            "sector_code": "SW2工业金属",
            "final_score": 60.0,
            "dragon_score": 70.0,
            "force_composite_score": 50.0,
        },
    ]
    df = signal_schema.ranked_to_signals_df(ranked, "2024-01-02", "yellow", 0.4, top_k=pipe._cfg_top_k("momentum"), regime="momentum")
    assert list(df["code"]) == ["603201", "000060"]
    assert df.iloc[0]["signal_type"] == "buy"
    assert df.attrs["regime"] == "momentum"
    # 2026-12-11 修复：硬编码的旧值 5 对应的是已经不存在的 by_regime 分档
    # 配置；这里传进去的 top_k 本来就是 pipe._cfg_top_k("momentum")（上面
    # 第 99 行），断言要跟同一个来源对比，不是另编一个固定数字。
    assert df.attrs["top_k"] == pipe._cfg_top_k("momentum")


class _FakeQS:
    def __init__(self, factor_raw, names):
        self.factor_raw = factor_raw
        self.names = names

    async def get_factor_market(self, td):
        return self.factor_raw["market"]

    async def get_factor_sectors(self, td):
        seen = {}
        for d in list(self.factor_raw.get("sectors") or []) + list(self.names.get("sectors") or []):
            seen[d["sector_code"]] = d
        return list(seen.values())

    async def get_factor_dragons(self, td, sector_codes=None):
        docs = list(self.names.get("dragons") or []) + list(self.factor_raw.get("dragons") or [])
        if sector_codes:
            allow = set(sector_codes)
            docs = [d for d in docs if d.get("sector_code") in allow]
        return docs

    async def get_factor_forces(self, td):
        return list(self.names.get("forces") or []) + list(self.factor_raw.get("forces") or [])

    async def get_factor_market_range(self, start, end_date, sink=None):
        docs = [self.factor_raw["market"]]
        if sink:
            sink(docs)
            return []
        return docs

    async def get_factor_sectors_range(self, start, end, sink=None):
        docs = await self.get_factor_sectors("2024-01-02")
        if sink:
            sink(docs)
            return []
        return docs

    async def get_factor_dragons_range(self, start, end, sink=None):
        docs = await self.get_factor_dragons("2024-01-02")
        if sink:
            sink(docs)
            return []
        return docs

    async def get_factor_forces_range(self, start, end, sink=None):
        docs = await self.get_factor_forces("2024-01-02")
        if sink:
            sink(docs)
            return []
        return docs

    async def get_all_stocks(self, as_of=None):
        infos = [v for v in self.names.get("stock_infos", {}).values() if isinstance(v, dict)]
        extras = [
            {"code": d["code"], "is_mainboard": True, "is_st": False, "name": d.get("stock_name", "")}
            for d in self.factor_raw.get("dragons") or []
        ]
        by = {d["code"]: d for d in extras + infos}
        return list(by.values()), "fixture"

    async def get_sector_list(self, prefix="SW2"):
        meta = list(self.names.get("sector_meta") or [])
        for d in self.factor_raw.get("sectors") or []:
            meta.append({"sector_code": d["sector_code"], "sector_name": d.get("sector_name", d["sector_code"])})
        return meta, "fixture"


@pytest.mark.asyncio
async def test_score_signals_from_dumped_raw(strategy_params, factor_raw, signal_names_raw):
    qs = _FakeQS(factor_raw, signal_names_raw)
    pipe = make_offline_pipeline(strategy_params, qs=qs)
    pipe._all_stocks_cache = (await qs.get_all_stocks())[0]
    pipe._sectors_cache = (await qs.get_sector_list())[0]

    async def _style(_td, _index_df=None):
        return {
            "regime": "momentum",
            "momentum_weight": 0.7,
            "reversal_weight": 0.3,
            "autocorr": 0.1,
        }

    pipe._detect_style = _style  # type: ignore[method-assign]
    df = await pipe.score_signals("2024-01-02")
    assert df.attrs["market_grade"] in {"yellow", "green", "red"}
    if df.empty:
        pytest.skip("注入的预计算截面当天未产出候选（红灯或 M4 全被挡）")
    assert set(df["code"]).issubset(
        {d["code"] for d in signal_names_raw["dragons"]}
        | {d["code"] for d in factor_raw.get("dragons") or []}
    )


@pytest.mark.asyncio
async def test_score_signals_missing_market_raises(strategy_params):
    class EmptyQS:
        async def get_factor_market(self, td):
            return None

        async def get_factor_market_range(self, start, end_date, sink=None):
            return []

    pipe = make_offline_pipeline(strategy_params, qs=EmptyQS())
    with pytest.raises(ValueError, match="无预计算 M1"):
        await pipe.score_signals("2024-01-02")


def test_pipeline_constructs_from_ssot(monkeypatch, strategy_params):
    monkeypatch.setattr(
        "zstock.strategy_management.pipeline.get_data_query_service",
        lambda: object(),
    )
    pipe = StrategyPipeline()
    assert pipe.config["version"] == strategy_params["version"]
    pipe._apply_config_override({"final_score": {"top_k": 7}})
    assert pipe._cfg_top_k("momentum") == 7


@pytest.mark.asyncio
async def test_score_signals_red_market(strategy_params, factor_raw):
    market = dict(factor_raw["market"])
    market["trend_gap"] = -0.05
    from zstock.common.config.strategy_config import get_market_factors_config
    from zstock.strategy_management.sentiment import score_market_from_gap

    sent = score_market_from_gap(float(market["trend_gap"]), params=strategy_params)
    if sent["market_risk_level"] != "red":
        pytest.skip("该组压力参数仍未落到红灯")

    # 实盘/预计算路径现在要连续 confirm_days 天都落在红灯区间才真正确认转红
    # （score_market_from_doc_series，和回测路径 score_market_from_closes 用
    # 同一套确认规则），单日 trend_gap 不足以让状态机跳过 yellow 直接到 red。
    # 这里构造 confirm_days 天的红灯序列，模拟"已经连续多日处于红灯区间，
    # 今天是确认之后的某一天"，而不是只给一天的 trend_gap。
    confirm_days = int(get_market_factors_config(strategy_params).get("confirm_days", 5))
    docs = [
        {**market, "trade_date": f"2024-01-{i:02d}"} for i in range(1, confirm_days + 2)
    ]

    class RedQS:
        async def get_factor_market(self, td):
            return market

        async def get_factor_market_range(self, start, end_date, sink=None):
            return docs

        # 2026-12-13：market_selection.stops_on_red 已删除——红灯日
        # score_signals 不再提前短路，照样会调用 _get_all_stocks_cached/
        # _get_sectors_cached 再进 M1-M5。这里不给任何股票，让打分自然在
        # M3（无候选）阶段早退，验证"红灯不开新仓"这件事现在是靠空候选
        # 得到空信号表，不是靠灯色本身的专属分支（sectors 不能给空列表——
        # prefilters.apply_blacklist_filters 对空列表和 None 的处理不同，
        # 给一个真实板块走正常路径，避免撞上这个和本次改动无关的既有分支）。
        async def get_all_stocks(self, as_of=None):
            return [], None

        async def get_sector_list(self):
            return [{"sector_code": "SW2A"}], None

        async def get_factor_sectors(self, trade_date, **kwargs):
            return [{"sector_code": "SW2A", "f21_rps_10d": 0.0}]

        async def get_factor_dragons(self, trade_date, **kwargs):
            return []

    cfg = dict(strategy_params)
    pipe = make_offline_pipeline(cfg, qs=RedQS())
    df = await pipe.score_signals(docs[-1]["trade_date"])
    assert df.empty
    assert df.attrs["market_grade"] == "red"

