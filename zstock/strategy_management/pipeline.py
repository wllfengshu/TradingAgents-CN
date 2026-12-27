"""
策略管道（StrategyPipeline）—— 情绪+选股+账户层编排

领域实现：
  sentiment.py   红/黄/绿
  market_book.py 红黄绿账户

流程：取数 → 情绪 → 板块 → 龙头 → 合力合成 → 信号表
      → Book(红黄绿) → 组合 → 风控 → 换手

因子公式在 factor_management；本包只消费 raw。
"""

from __future__ import annotations

import logging
import asyncio
import copy
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd

from zstock.common.prefilters import PreFilters
from zstock.common.config.strategy_config import (
    _deep_merge_dicts,
    build_runtime_config,
    load_strategy_params,
    resolve_active_factors,
    resolve_runtime_config,
)
from zstock.common.utils.common_utils import (
    get_index_ohlcv_df,
    normalize_code,
    raw_price,
    normalize_date,
)
from zstock.data_management.query_service import get_data_query_service
from zstock.strategy_management.market_book import (
    MIN_UTILIZATION,
    REBALANCE_BAND,
    BookDecision,
    MarketBook,
    book_result,
    holdings_frame,
    needs_book_trade,
    weight_map,
)
from zstock.strategy_management.strategy_section.funnel import SignalFunnelMixin
from zstock.strategy_management.strategy_section import schema as signal_schema
from .strategy_section.turnover_controller import TurnoverController
from zstock.common.config.strategy_config import get_neutral_style
from zstock.strategy_management.sentiment import (
    detect_style,
    score_market_from_doc,
    score_market_from_doc_series,
    score_market_sentiment,
)

logger = logging.getLogger(__name__)

# 个股窗口与预计算一致。指数单独拉长：60 个日历日只有大约 40 根 K 线，120 日均线会判成数据不足。
FACTOR_LOOKBACK_DAYS = 120
INDEX_LOOKBACK_DAYS = 400


def _risky_sum(weights: Dict[str, float], risky) -> float:
    return sum(weight for code, weight in weights.items() if risky(code))


def _state_for_grade(grade: str) -> str:
    return {"green": "attack", "yellow": "neutral", "red": "defense"}.get(
        str(grade or "").lower(), "neutral"
    )


def _theme_cap(cfg: Dict[str, Any]) -> Optional[int]:
    raw = (cfg.get("book_regime") or {}).get("theme_name_cap")
    if raw is None:
        return None
    try:
        cap = int(raw)
    except (TypeError, ValueError):
        return None
    return cap if cap > 0 else None


def _name_cap(cfg: Dict[str, Any]) -> Optional[int]:
    theme = _theme_cap(cfg)
    if theme is not None:
        return theme
    return _sector_name_cap(cfg)


def _vol_by_code(stocks: Dict[str, float], ohlcv_by_code, window: int = 20, ret: bool = False) -> Dict[str, float]:
    out: Dict[str, float] = {}
    if not ohlcv_by_code:
        return out
    for code in stocks:
        frame = ohlcv_by_code.get(code)
        if frame is None or getattr(frame, "empty", True) or "close" not in getattr(frame, "columns", []):
            continue
        closes = pd.to_numeric(frame["close"], errors="coerce").dropna()
        if len(closes) < window + 1:
            continue
        if ret:
            prev = float(closes.iloc[-window - 1])
            if prev > 0:
                out[code] = float(closes.iloc[-1]) / prev - 1.0
        else:
            returns = closes.pct_change().dropna().tail(window)
            if len(returns) < max(10, window // 2):
                continue
            vol = float(returns.std(ddof=1))
            if vol > 0:
                out[code] = vol
    return out


def _same_day_buy_floors(positions: Optional[pd.DataFrame], trade_date: str) -> Dict[str, float]:
    """买入当天的股票份额。A 股 T+1，这些份额当天不能卖。"""
    from zstock.strategy_management.sleeve_combine import is_stock

    if positions is None or getattr(positions, "empty", True) or "code" not in positions.columns:
        return {}
    today = str(trade_date)[:10]
    floors: Dict[str, float] = {}
    for _, row in positions.iterrows():
        code = normalize_code(str(row.get("code")))
        if not is_stock(code):
            continue
        if str(row.get("entry_date") or "")[:10] != today:
            continue
        try:
            weight = float(row.get("weight") or 0.0)
        except (TypeError, ValueError):
            continue
        if weight > 1e-8:
            floors[code] = weight
    return floors


def _sector_by_code(signals: pd.DataFrame) -> Dict[str, str]:
    if signals is None or getattr(signals, "empty", True):
        return {}
    if "code" not in signals.columns or "sector_code" not in signals.columns:
        return {}
    out: Dict[str, str] = {}
    for _, row in signals.iterrows():
        code = normalize_code(str(row["code"]))
        sector = str(row.get("sector_code") or "").strip()
        if code and sector and code not in out:
            out[code] = sector
    return out


def _sector_name_cap(cfg: Dict[str, Any]) -> Optional[int]:
    # 之前这里有一条到 cfg["dragon_layer"]["top_per_sector"] 的回退，但
    # build_runtime_config() 派生出的执行态 cfg 里根本不含 dragon_layer 这个键
    # （只有 sector_layer/dragon_layer/active_factors 等信号层键留在原始 JSON，
    # 不会进 runtime），这条分支在标准调用路径下永远不会触发，是死代码，已删除。
    # book_regime.sector_name_cap 缺失时直接返回 None（不限制），不要悄悄回退到
    # 一个取不到值的键上。
    raw = (cfg.get("book_regime") or {}).get("sector_name_cap")
    if raw is None:
        return None
    try:
        cap = int(raw)
    except (TypeError, ValueError):
        return None
    return cap if cap > 0 else None


class StrategyPipeline(SignalFunnelMixin):
    """
    编排：情绪+选股 → Book(红黄绿账户) → 组合 → 风控 → 换手。

    因子定义在 factor_management；本类负责「怎么用因子」产出买卖信号并落仓。
    """

    def __init__(
        self,
        config_path: str = None,
        config_override: Optional[Dict] = None,
        turnover_controller: Optional[TurnoverController] = None,
        signals: Optional[Any] = None,
    ):
        """
        Args:
            config_path: 备用策略参数文件；None 则用 strategy_config 生产 SSOT
            config_override: 覆盖配置（改权重/门槛/topK，供网格搜索）
            turnover_controller: 换手控制组件（全账户换手缓冲+成本估算，真正被
                pipeline 主流程消费）。
                之前这里还有 portfolio_optimizer/risk_manager 两个参数，但
                PortfolioOptimizer/RiskManager 从未被 pipeline.py 或
                strategy_section 下任何模块实际读取/消费——真正的仓位分配、
                单票/板块上限是 sleeve_combine.py 的纯函数直接读 cfg["portfolio"]
                做的，和这两个对象无关。已删除，避免误导读者以为改它们的参数
                能影响最终持仓。
            signals: 测试用 duck-typed 对象（仅需 score_signals/compute_signals）；
                若设置，_generate_signals 委托给它，否则用 self.compute_signals
        """
        self._signals = signals
        if config_path:
            self.config = load_strategy_params(config_path)
        else:
            self.config = copy.deepcopy(load_strategy_params())
        if config_override:
            self._apply_config_override(config_override)
        self._sync_runtime()
        if signals is None:
            self.prefilters = PreFilters()
            self._query_service = get_data_query_service()
        else:
            # duck-typed signals：跳过 query 初始化，供离线测试
            self.prefilters = None
            self._query_service = None
        self._all_stocks_cache: Optional[List[Dict[str, Any]]] = None
        self._all_stocks_cache_asof: Optional[str] = None
        self._sectors_cache: Optional[List[Dict[str, Any]]] = None
        self._sectors_cache_asof: Optional[str] = None
        self._sentiment_cache: Dict[str, Dict[str, Any]] = {}
        self._style_cache: Dict[str, Dict[str, object]] = {}
        if turnover_controller is None:
            tov = self.runtime.get("turnover_control", {})
            turnover_controller = TurnoverController(
                buffer_threshold=float(tov.get("buffer_threshold", 0.10)),
                min_hold_days=int(tov.get("min_hold_days", 3)),
                fee_rate=float(tov.get("fee_rate", 0.0015)),
                # 2026-12-13 修复：之前没有传这个参数，TurnoverController自己
                # 的默认行为是"没传就落回fee_rate"（和股票同一个费率），导致
                # 不经过Backtester构造的StrategyPipeline（生产实盘/web后端
                # 走的正是这条路径）里，ETF换手成本估算一直在用股票的佣金率，
                # 不是真实的ETF佣金率——回测数字不受影响，因为Backtester.
                # __init__会在构造完这里之后手动patch成正确值，但生产路径没有
                # 任何代码做这个patch。见strategy_config.py::build_runtime_
                # config新增的turnover_control.etf_fee_rate派生。
                etf_fee_rate=float(tov.get("etf_fee_rate", tov.get("fee_rate", 0.0015))),
                stamp_tax=float(tov.get("stamp_tax", 0.0005)),
                slippage_bps_per_side=float(tov.get("slippage_bps_per_side", 0.0)),
                fill_open_slots=bool(tov.get("fill_open_slots", False)),
            )
        self._turnover_controller = turnover_controller
        self._pipeline_result: Dict[str, Any] = {}
        self.book = MarketBook(params=self.config)
        self._dragon_field_cache: Dict[str, Dict[str, Dict[str, float]]] = {}
        self._entry_streak: Dict[str, int] = {}
        self._sector_of: Dict[str, str] = {}
        self._stock_scores: Dict[str, float] = {}
        self._entry_dates: Dict[str, str] = {}
        # 2026-12-12 新增：entry_date 的数值版——见 _track_entry_prices 文档，
        # 补的是 entry_date 当时同一次修复漏掉的另一半（硬止损需要的是具体
        # 买入价，不是买入日期本身）。
        self._entry_prices: Dict[str, float] = {}
        self._runtime_state_path: Optional[str] = None
        self._runtime_state_loaded = False
        self._hard_stop_block: Set[str] = set()
        self._exit_latch: Set[str] = set()
        self._last_pipeline_date: Optional[str] = None
        logger.info("✅ StrategyPipeline 初始化完成")

    # ----- 配置读取（编排旋钮，不下沉）-----
    # 分层查找 / by_regime 是 pipeline 取「这一层取几个、怎么加权」的入口。
    # 不放进 strategy_config：那边是 JSON→派生结构，这边是当日编排读数。

    def _sync_runtime(self) -> None:
        """self.config（原始 JSON）→ self.runtime（执行态）；信号与执行同源。"""
        self.runtime = build_runtime_config(self.config if self.config else None)

    def _apply_config_override(self, override: Dict) -> None:
        """网格搜索用：与 resolve_runtime_config 一致的深合并。"""
        self.config = _deep_merge_dicts(self.config or {}, override)
        self._sync_runtime()
        tc = getattr(self, "_turnover_controller", None)
        if tc is not None:
            tov = self.runtime.get("turnover_control") or {}
            if "stamp_tax" in tov:
                tc.stamp_tax = float(tov["stamp_tax"])
            if "fee_rate" in tov:
                tc.fee_rate = float(tov["fee_rate"])
            if "etf_fee_rate" in tov:
                tc.etf_fee_rate = float(tov["etf_fee_rate"])
            if "slippage_bps_per_side" in tov:
                tc.slippage_bps_per_side = float(tov["slippage_bps_per_side"])
                tc.slippage_rate = tc.slippage_bps_per_side / 10000.0
            if "min_hold_days" in tov:
                try:
                    tc.min_hold_days = max(0, int(tov["min_hold_days"] or 0))
                except (TypeError, ValueError):
                    pass
            if "buffer_threshold" in tov:
                try:
                    tc.buffer_threshold = float(tov["buffer_threshold"])
                except (TypeError, ValueError):
                    pass
            if "fill_open_slots" in tov:
                tc.fill_open_slots = bool(tov["fill_open_slots"])

    def _cfg_from_layered_config(self, layer_key: str, config_key: str, default: Any) -> Any:
        """统一的分层配置查询（先查分层，再查全局）。使用 None 检查避免 falsy 值被忽略。"""
        val = self.config.get(layer_key, {}).get(config_key)
        if val is not None:
            return val
        return self.config.get(config_key, default)

    def _cfg_top_sectors(self) -> int:
        return int(self._cfg_from_layered_config("sector_layer", "top_sectors", 4))

    # 2026-12-13 删除：_cfg_sector_polarity / _cfg_sector_polarity_by_index。
    # 两者都是让灯色或沪深300指数自身的20日动量直接反转M2板块因子的打分
    # 方向——这是比缩放预算更深的一种越权：改变的是内层算法的方向，不是
    # 外层给内层多少钱。当前 sector_layer 没有配置 green_polarity/
    # yellow_polarity/polarity_by_index_mom20 任何一个键，是关闭状态的死
    # 代码路径。按用户要求（外层仅灯+波动率控制预算，内层各自独立打分，
    # 不接受外层直接改写内层打分方向）整段删除，不保留"关着的开关"。见
    # funnel.py::_sector_polarity_override（同一次改动一并删除）。

    def _cfg_sector_mom_quantile(self):
        """板块动量过滤：(字段, 下限分位, 上限分位)。缺省 None 不过滤。"""
        cfg = (self.config.get("sector_layer") or {}).get("mom_quantile")
        if not cfg:
            return None
        try:
            lo = float(cfg.get("lo", 0.0))
            hi = float(cfg.get("hi", 1.0))
        except (TypeError, ValueError, AttributeError):
            return None
        field = str(cfg.get("field", "f21_rps_20d"))
        return (field, lo, hi)

    def _cfg_top_per_sector(self) -> int:
        return int(self._cfg_from_layered_config("dragon_layer", "top_per_sector", 2))

    def _universe_mode(self) -> str:
        """full=全市场；prefilter=准入过滤；funnel=策略漏斗（默认）。"""
        mode = str(self.config.get("universe_mode") or "funnel").strip().lower()
        if mode not in ("full", "prefilter", "funnel"):
            logger.error("未知 universe_mode=%r，回退 funnel", mode)
            return "funnel"
        return mode

    def _cfg_top_k(self) -> int:
        fs = self.config.get("final_score") or {}
        return int(fs.get("top_k", 5))

    def _exit_universe_n(self) -> int:
        """每天的候选名单长度。买入仍是 top_k。"""
        fs = self.config.get("final_score") or {}
        raw = fs.get("candidate_n")
        if raw is None:
            return max(self._cfg_top_k() * 2, 10)
        return max(int(raw), self._cfg_top_k())

    def _cfg_final_weights(self) -> Dict[str, float]:
        default = {"sector": 0.4, "dragon": 0.35, "cooperative": 0.25}
        cfg = self._cfg_from_layered_config("final_score", "weights", {}) or {}
        return {**default, **cfg}

    def _cfg_layer_gates(self, layer_key: str) -> Optional[List[Dict[str, Any]]]:
        """sector_layer / dragon_layer 的 gates；缺省键则返回 None（默认门禁回调）。"""
        layer = self.config.get(layer_key) or {}
        if "gates" not in layer:
            return None
        gates = layer.get("gates")
        return list(gates) if gates is not None else []

    # 2026-12-13 删除：_market_selection/_factor_stops_on_red/
    # _allow_new_open_in_signals，连同配置键 market_selection.stops_on_red/
    # strategy_blocks_new_on_red。这三者是"red 在多处被反复手写判断"里的
    # 两处：_factor_stops_on_red 控制红灯时要不要整段跳过 M1-M5 打分（生产
    # 一直是 False，打分照样跑），_allow_new_open_in_signals 控制红灯时
    # 信号表的 signal_type 标成 buy 还是 watch（生产一直是 True，红灯标
    # watch）。两者都不影响最终仓位——红灯时仓位已经由 equity_budget
    # （sleeve_combine.py，light="red"→0）和 combine_by_light 的 red 分支
    # 唯一决定，这里再根据灯色单独判断一次，是对同一个"红灯不开新仓"结论
    # 的重复确认，不是公式的例外。删除后：M1-M5 打分不再区分红灯/非红灯，
    # 永远正常跑完（之前 stops_on_red=False 时已经是这个行为，这里是去掉
    # 从未真正生效过的早退路径，不改变实际产出）；signal_type 不再在红灯
    # 时被强制标成 watch——这一点是真实可见的行为变化：红灯日的信号表会和
    # 平时一样按排名标 buy/watch，而不是全部标 watch。这只影响 Web 端"买入
    # 候选"展示列表这一个只读字段，不影响任何下单权重（_targets_by_light
    # 产出的仓位不读这个字段），但如果有人习惯靠这个字段的 watch 标记来
    # 判断红灯日"系统已经不建议买"，需要知道现在要看最终持仓权重，不能再看
    # 这个标记。
    # 2026-12-12 删除：_output_position_scale/_resolve_position_scale。
    # 原来 _output_position_scale(grade, m1_scale, regime) 在
    # position_scale_applied_in="strategy"（生产一直用这个值）时无条件
    # 返回 1.0，三个参数全部被忽略；核实过"factor"分支（会读 m1_scale 和
    # market_overlay 配置）从未在生产/回测里真正走到过。保留一个"参数
    # 都在、逻辑不在"的方法只会误导后来人以为改 m1_scale 或配置能影响
    # 结果——两个调用点（funnel.py）已经改成直接写 `scale = 1.0`，仓位
    # 缩放交给组合层（book_regime.equity_scale，见
    # sleeve_combine.equity_budget）。

    def _get_active_factors(self) -> Dict[str, Any]:
        return resolve_active_factors(self.config)

    async def _get_all_stocks_cached(
        self, as_of: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        key = normalize_date(as_of) if as_of else "_default"
        if self._all_stocks_cache is None or self._all_stocks_cache_asof != key:
            docs, _ = await self._query_service.get_all_stocks(as_of=as_of)
            self._all_stocks_cache = docs
            self._all_stocks_cache_asof = key
        return self._all_stocks_cache

    async def _get_sectors_cached(
        self, as_of: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        key = normalize_date(as_of) if as_of else "_default"
        if self._sectors_cache is None or self._sectors_cache_asof != key:
            # 库里的板块成分是当前快照，没有历史时点。as_of 只做缓存键，不能当成当日成分。
            if as_of and not getattr(self, "_sector_pit_warned", False):
                logger.error(
                    "板块成分没有历史时点，%s 使用的是当前申万名单", as_of
                )
                self._sector_pit_warned = True
            sector_list, _ = await self._query_service.get_sector_list()
            self._sectors_cache = sector_list or []
            self._sectors_cache_asof = key
        return self._sectors_cache

    async def market_sentiment(
        self,
        trade_date: str,
        *,
        index_df: Optional[pd.DataFrame] = None,
        index_closes: Optional[List[float]] = None,
    ) -> Dict[str, Any]:
        """当日 M1 信号灯。传入收盘或行情时按 120 日均线现算，并覆盖缓存。"""
        td = normalize_date(trade_date)
        if index_df is None and index_closes is None:
            cached = self._sentiment_cache.get(td)
            if cached is not None:
                return cached
        sentiment = None
        if index_df is not None:
            sentiment = score_market_sentiment(
                index_df,
                index_name="沪深300",
                trade_date=td,
                params=self.config,
            )
        elif index_closes is not None:
            from zstock.strategy_management.sentiment import score_market_from_closes

            sentiment = score_market_from_closes(index_closes, params=self.config)
            if (sentiment.get("detail") or {}).get("reason") == "data_insufficient":
                sentiment = None
        if sentiment is None:
            # 实盘/预计算路径没有现成的指数收盘序列，只能从已落库的 M1 文档
            # 回读历史：用 score_market_from_doc_series 在内存里重放连续
            # confirm_days 天确认的状态机，和 score_market_from_closes（有
            # 完整收盘序列时走的现算路径）用同一套规则，灯色不会因为走哪条
            # 路径而不同。按日历天取 confirm_days*4 天的窗口兜住节假日，
            # 实际参与状态机重放的只是其中真正落过库的交易日文档。
            from zstock.common.config.strategy_config import get_market_factors_config

            confirm_days = int(get_market_factors_config(self.config).get("confirm_days", 5))
            lookback_days = max(10, confirm_days * 4)
            start = (
                datetime.strptime(td, "%Y-%m-%d") - timedelta(days=lookback_days)
            ).strftime("%Y-%m-%d")
            market_docs: List[Dict[str, Any]] = []
            try:
                market_docs = await self._load_factor_docs(
                    "get_factor_market_range", start, end_date=td
                )
            except Exception as exc:
                logger.error("M1 文档区间读取失败 %s: %s", td, exc)
            market_docs = [
                doc for doc in (market_docs or []) if str(doc.get("trade_date") or "") <= td
            ]
            market_docs.sort(key=lambda d: str(d.get("trade_date") or ""))
            if not market_docs:
                from zstock.strategy_management.sentiment import _neutral_market_result

                sentiment = _neutral_market_result(
                    "沪深300",
                    reason="no_market_doc",
                    params=self.config,
                    data_missing=True,
                )
            else:
                sentiment = score_market_from_doc_series(market_docs, params=self.config)
        self._sentiment_cache[td] = sentiment
        return sentiment

    async def note_market_day(
        self,
        trade_date: str,
        *,
        index_closes: Optional[List[float]] = None,
        asset_closes: Optional[Dict[str, List[float]]] = None,
        held: Optional[List[str]] = None,
        nav: Optional[float] = None,
        index_df: Optional[pd.DataFrame] = None,
    ) -> BookDecision:
        """当日只走这一处：M1 灯 → 账户状态。回测和执行层都调用它。"""
        td = normalize_date(trade_date)
        sentiment = await self.market_sentiment(
            td, index_df=index_df, index_closes=index_closes
        )
        grade = str(sentiment.get("market_risk_level") or "yellow").lower()
        if grade not in ("red", "yellow", "green"):
            grade = "yellow"
        self.book.prepare_for_date(td)
        return self.book.step(
            trade_date=td,
            grade=grade,
            index_closes=index_closes,
            nav=nav,
            closes=asset_closes,
            held=held,
            params=self.config,
        )

    def export_runtime_state(self) -> Dict[str, Any]:
        """跨日要留的状态：买入确认天数、板块、分数、强制退出名单、持仓入场日。"""
        return {
            "entry_streak": {str(k): int(v) for k, v in self._entry_streak.items()},
            "sector_of": {str(k): str(v) for k, v in self._sector_of.items()},
            "stock_scores": {str(k): float(v) for k, v in self._stock_scores.items()},
            "exit_latch": sorted(self._exit_latch),
            "entry_dates": {str(k): str(v) for k, v in self._entry_dates.items()},
            "entry_prices": {str(k): float(v) for k, v in self._entry_prices.items()},
        }

    def load_runtime_state(self, state: Optional[Dict[str, Any]]) -> None:
        """用上一交易日留下的状态覆盖内存。空字典则保持初始值。"""
        if not state:
            return
        streak = state.get("entry_streak") or {}
        cleaned_streak: Dict[str, int] = {}
        for code, value in streak.items():
            name = normalize_code(str(code))
            if not name:
                continue
            try:
                cleaned_streak[name] = int(value)
            except (TypeError, ValueError):
                continue
        self._entry_streak = cleaned_streak
        sectors = state.get("sector_of") or {}
        self._sector_of = {str(k): str(v) for k, v in sectors.items() if v}
        scores = state.get("stock_scores") or {}
        cleaned: Dict[str, float] = {}
        for code, value in scores.items():
            try:
                cleaned[str(code)] = float(value)
            except (TypeError, ValueError):
                continue
        self._stock_scores = cleaned
        latch = state.get("exit_latch") or []
        self._exit_latch = {
            normalize_code(str(code)) for code in latch if normalize_code(str(code))
        }
        entry_dates = state.get("entry_dates") or {}
        cleaned_entry_dates: Dict[str, str] = {}
        for code, value in entry_dates.items():
            name = normalize_code(str(code))
            if name and value:
                cleaned_entry_dates[name] = str(value)[:10]
        self._entry_dates = cleaned_entry_dates
        entry_prices = state.get("entry_prices") or {}
        cleaned_entry_prices: Dict[str, float] = {}
        for code, value in entry_prices.items():
            name = normalize_code(str(code))
            if not name:
                continue
            try:
                price = float(value)
            except (TypeError, ValueError):
                continue
            if price > 0:
                cleaned_entry_prices[name] = price
        self._entry_prices = cleaned_entry_prices

    def bind_runtime_state(self, path: str) -> None:
        """实盘进程每天新建管道时，从这份文件读昨天的状态，收盘再写回。"""
        self._runtime_state_path = path

    def _load_runtime_file(self) -> None:
        path = self._runtime_state_path
        if not path:
            return
        import json
        from pathlib import Path

        file = Path(path)
        backup = file.with_name(file.name + ".bak")
        if not file.exists() and not backup.exists():
            return  # 第一次运行，没有历史状态
        for candidate in (file, backup):
            if not candidate.exists():
                continue
            try:
                state = json.loads(candidate.read_text(encoding="utf-8"))
                if not isinstance(state, dict):
                    raise ValueError("状态文件内容不是 JSON 对象")
            except (OSError, ValueError) as exc:
                logger.error("运行状态读取失败 %s: %s", candidate, exc)
                continue
            if candidate is backup:
                logger.error("主状态文件不可用，已改用上一份备份 %s", backup)
            self.load_runtime_state(state)
            return
        # 用空状态继续会把所有持仓当成今天刚买入，止损基准和买入日全部重置
        raise RuntimeError(
            f"运行状态文件及备份都无法读取，拒绝用空状态继续: {path}"
        )

    def _save_runtime_file(self) -> None:
        path = self._runtime_state_path
        if not path:
            return
        import json
        import os
        import shutil
        from pathlib import Path

        file = Path(path)
        tmp = file.with_name(file.name + ".tmp")
        try:
            file.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.export_runtime_state(), fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            if file.exists():
                try:
                    json.loads(file.read_text(encoding="utf-8"))
                except ValueError:
                    pass  # 主文件已损坏，不能拿它覆盖好的备份
                else:
                    shutil.copy2(file, file.with_name(file.name + ".bak"))
            os.replace(tmp, file)  # 原子替换，中途崩溃不会留下半截文件
        except OSError as exc:
            logger.error("运行状态写入失败 %s: %s", path, exc)
            raise RuntimeError(f"运行状态写入失败，下一交易日的止损基准会丢失: {path}") from exc

    @staticmethod
    def _etf_min_hold_protected(
        current_positions: Optional[pd.DataFrame],
        trade_date: str,
        min_hold_days: int,
        industry_codes: Set[str],
    ) -> Set[str]:
        """持有天数（日历日）还没到 min_hold_days 的行业ETF代码，不管门槛/
        排名判断结果如何都强制保留（见 rotation.py::industry_targets 的
        protected 参数文档）。

        2026-12-12 新增。天数按日历日算（entry_date 到 trade_date 的日历日
        差，不是交易日差）——和 TurnoverController._trading_days_between
        没有交易日历时的回退规则一致，是仓库里已有的同一种近似：跨周末时
        会比"交易日差"多算 1~2 天，min_hold_days 取值较小（比如 2）时，这个
        近似只会让保护期略长，不会算短，不会出现"交易日意义上还没到最短
        持有、但这里已经判定可以卖"的反向错误。entry_date 依赖
        `_track_entry_dates` 已经对所有代码（不只是股票）补全，这里不用
        再回填一次。
        """
        protected: Set[str] = set()
        if min_hold_days <= 0:
            return protected
        if current_positions is None or getattr(current_positions, "empty", True):
            return protected
        if "code" not in current_positions.columns or "entry_date" not in current_positions.columns:
            return protected
        try:
            today = datetime.strptime(str(trade_date)[:10], "%Y-%m-%d")
        except ValueError:
            return protected
        for _, row in current_positions.iterrows():
            code = normalize_code(str(row.get("code")))
            if code not in industry_codes:
                continue
            try:
                weight = float(row.get("weight") or 0.0)
            except (TypeError, ValueError):
                weight = 0.0
            if weight <= 1e-8:
                continue
            entry_raw = row.get("entry_date")
            if not entry_raw:
                continue
            try:
                entry_dt = datetime.strptime(str(entry_raw)[:10], "%Y-%m-%d")
            except ValueError:
                continue
            if (today - entry_dt).days < min_hold_days:
                protected.add(code)
        return protected

    def _track_entry_dates(
        self, current_positions: Optional[pd.DataFrame], trade_date: str
    ) -> Optional[pd.DataFrame]:
        """确保 current_positions 有可用的 entry_date：已经有效值的行不改；缺失/
        空值的行从跨日持久状态（self._entry_dates）回填，第一次出现的代码记为
        今天入场；不再持有的代码从状态里移除（之后重新买入算全新入场）。

        2026-12-10 新增：实盘（web/backend/signal_service.py 用 QMT 真实持仓
        构造 current_positions）和影子账（live_target.py 只读回自己的
        code/weight）都从来没有往 current_positions 里塞 entry_date，导致
        硬止损/移动止盈/当日买入保护/最短持有这些依赖 entry_date 的机制在
        实盘里从未真正生效过——回测里一直正常是因为 backtester.py 自己模拟
        成交时会补全这一列。这里让 pipeline 自己记住"这只代码是哪天第一次被
        我看到持有的"，不再要求调用方把 entry_date 塞进 DataFrame。
        已经带着有效 entry_date 的行（比如 backtester.py 自己模拟出来的）不
        覆盖，保持原有回测行为不变。
        """
        today = str(trade_date)[:10]
        if (
            current_positions is None
            or getattr(current_positions, "empty", True)
            or "code" not in current_positions.columns
        ):
            self._entry_dates = {}
            return current_positions

        df = current_positions.copy()
        if "entry_date" not in df.columns:
            df["entry_date"] = None
        new_tracked: Dict[str, str] = {}
        entry_dates_col: List[Any] = []
        for _, row in df.iterrows():
            code = normalize_code(str(row.get("code")))
            try:
                weight = float(row.get("weight") or 0.0)
            except (TypeError, ValueError):
                weight = 0.0
            raw_entry = row.get("entry_date")
            has_valid = raw_entry is not None and str(raw_entry) not in ("", "nan", "NaT", "None")
            if weight > 1e-8 and code:
                if has_valid:
                    stamped = str(raw_entry)[:10]
                else:
                    stamped = self._entry_dates.get(code) or today
                entry_dates_col.append(stamped)
                new_tracked[code] = stamped
            else:
                entry_dates_col.append(raw_entry)
        df["entry_date"] = entry_dates_col
        self._entry_dates = new_tracked
        return df

    async def _track_entry_prices(
        self, current_positions: Optional[pd.DataFrame], trade_date: str
    ) -> Optional[pd.DataFrame]:
        """确保 current_positions 有可用的 entry_price：已经有效值的行不改；
        缺失/非正数但有 entry_date 的行，查 entry_date 当天的开盘价（缺开盘
        用收盘，和 backtester.py 新开仓按开盘成交的口径一致）回填，回填结果
        跨日缓存在 self._entry_prices，不用每天都查库。entry_date 就是今天
        （当天新买）的不查——明天这一天的行情才会出现在库里，且止损本来就
        不检查当天买入的仓位（见 _price_stop_block 的 same-day 判断）。不再
        持有的代码从缓存里移除，之后重新买入算全新入场，不沿用旧的
        entry_price。

        2026-12-10 的 _track_entry_dates 修的是"实盘/影子账的 current_
        positions 从来没有 entry_date 这一列"——但那次修复只管了"这只股票
        算不算当天买的"（entry_date 本身），没有管 _price_stop_block 真正
        用来算止损线的数值 entry_price：那段代码在 entry_price 缺失时直接
        `return set()`，没有自愈。结果是个股硬止损（-8%）和行业ETF/黄金/
        银行止损（-6%）在实盘和影子账里从 2026-12-10 那次修复之后，entry_
        date 对了，但止损仍然从未真正触发过——这是同一个问题被分两次发现、
        这次才补完整的另一半。
        """
        today = str(trade_date)[:10]
        if (
            current_positions is None
            or getattr(current_positions, "empty", True)
            or "code" not in current_positions.columns
        ):
            self._entry_prices = {}
            return current_positions

        def _valid_price(value: Any) -> Optional[float]:
            try:
                price = float(value)
            except (TypeError, ValueError):
                return None
            return price if price > 0 else None

        df = current_positions.copy()
        if "entry_price" not in df.columns:
            df["entry_price"] = None

        held_codes: Set[str] = set()
        missing: Dict[str, str] = {}
        for _, row in df.iterrows():
            code = normalize_code(str(row.get("code")))
            try:
                weight = float(row.get("weight") or 0.0)
            except (TypeError, ValueError):
                weight = 0.0
            if weight <= 1e-8 or not code:
                continue
            held_codes.add(code)
            if _valid_price(row.get("entry_price")) is not None:
                continue
            entry_date = str(row.get("entry_date") or "")[:10]
            if not entry_date or entry_date == today or code in self._entry_prices:
                continue
            missing[code] = entry_date

        if missing and self._query_service is not None:
            from zstock.strategy_management.strategy_section.rank_hold import last_bar_asof

            codes = list(missing)
            start = (
                datetime.strptime(min(missing.values()), "%Y-%m-%d") - timedelta(days=5)
            ).strftime("%Y-%m-%d")
            try:
                batch = await self._query_service.get_ohlcv_batch(codes, start, today)
            except Exception as exc:
                logger.error("回填 entry_price 批量查询失败: %s", exc)
                batch = {}
            for code, entry_date in missing.items():
                # code 已经是 normalize_code 过的（missing 的 key 来自上面
                # held_codes 的构造），get_ohlcv_batch 返回的字典 key 同样是
                # normalize_code 过的，不需要也不能用 `or` 做第二次兜底查找
                # ——DataFrame 的真值判断是模糊的，`a or b` 会在 a 非空时报错。
                frame = (batch or {}).get(code)
                if frame is None or getattr(frame, "empty", True):
                    continue
                bar = last_bar_asof(frame, entry_date)
                # _asof 是 _bars_through 自己按 normalize_date 加的规范化日期列，
                # 和这里的 entry_date（同样经过 normalize_date）比较才可靠；原始
                # trade_date 列的格式不保证一致。只认恰好落在 entry_date 当天的
                # 那根——之前/之后的 bar 不能当成这一天的成交价，宁可继续缺着，
                # 不要用错误的价格去判断止损。
                if bar is None or str(bar.get("_asof") or "")[:10] != entry_date:
                    continue
                price = _valid_price(bar.get("open"))
                if price is None:
                    price = _valid_price(bar.get("close"))
                if price is not None:
                    self._entry_prices[code] = price

        entry_price_col: List[Any] = []
        for _, row in df.iterrows():
            code = normalize_code(str(row.get("code")))
            raw = row.get("entry_price")
            existing = _valid_price(raw)
            if existing is not None:
                self._entry_prices[code] = existing
                entry_price_col.append(raw)
                continue
            cached = self._entry_prices.get(code)
            entry_price_col.append(cached if cached is not None else raw)
        df["entry_price"] = entry_price_col
        self._entry_prices = {c: v for c, v in self._entry_prices.items() if c in held_codes}
        return df

    def _min_stock_price(self) -> float:
        try:
            return float((self.config.get("exit_rules") or {}).get("min_stock_price") or 5)
        except (TypeError, ValueError):
            return 5.0

    def _hard_stop_pct(self) -> Optional[float]:
        rules = self.config.get("exit_rules") or {}
        if not bool(rules.get("hard_stop_enabled", False)):
            return None
        try:
            stop = float(rules.get("hard_stop_loss_pct"))
        except (TypeError, ValueError):
            return None
        return stop if stop < 0 else None

    def _stop_pct_from_book(self, key: str, default: float) -> Optional[float]:
        book_cfg = self.config.get("book_regime") or {}
        if not bool(book_cfg.get("etf_hard_stop_enabled", True)):
            return None
        try:
            stop = float(book_cfg.get(key, default))
        except (TypeError, ValueError):
            return None
        return stop if stop < 0 else None

    def _etf_hard_stop_pct(self) -> Optional[float]:
        """行业 ETF 轮动池（含银行）止损比例，默认 6%（不是股票的 8%）。

        2026-12-10 新增：之前这几个 sleeve 完全没有基于买入价的止损，只靠每天
        重新排名/双均线状态间接"退出"——真正大幅不利的单日波动之间没有任何
        兜底。先定一个固定值，不随参数网格搜索调整（和黄金止损+冷却那套一样，
        没有验证依据的参数不应该先调参再上线）。

        2026-12-13：原来这个比例和黄金共用同一个数字（etf_hard_stop_pct），
        两者概念上分属不同 sleeve（行业ETF轮动 vs 低波防御），按用户要求
        拆成两个独立配置键（本方法 / _gold_hard_stop_pct），默认值仍各自是
        -0.06，不改变当前任何实际行为，只是以后两者可以分别调整，不会改一个
        影响另一个。
        """
        return self._stop_pct_from_book("etf_hard_stop_pct", -0.06)

    def _gold_hard_stop_pct(self) -> Optional[float]:
        """黄金止损比例，独立于行业 ETF 轮动池的止损比例，默认同为 6%。

        见 _etf_hard_stop_pct 的 2026-12-13 说明：两者原来共用一个配置键，
        现在拆成 gold_hard_stop_pct 独立配置，默认值不变。
        """
        return self._stop_pct_from_book("gold_hard_stop_pct", -0.06)

    def note_hard_stop_sells(self, codes) -> None:
        """当天已经因止损卖掉的股票，这次选股不能再买回。"""
        blocked = set(getattr(self, "_hard_stop_block", set()) or set())
        for code in codes or []:
            norm = normalize_code(str(code))
            if norm:
                blocked.add(norm)
        self._hard_stop_block = blocked

    async def _price_stop_block(
        self,
        positions: Optional[pd.DataFrame],
        ohlcv_by_code,
        trade_date: str,
        stop_pct: Optional[float],
        code_filter,
    ) -> Set[str]:
        """持仓里满足 code_filter 的标的，当天最低价触及买入价 stop_pct 的止损线
        就列入当天禁买；买入当天不触发。

        ohlcv_by_code 没给某只的今天行情时自己现查最近几天兜底（和
        _trail_break_codes 的自愈逻辑一致）——2026-12-10 补上：实盘入口
        （web/backend/signal_service.py）一直没往 execute_full_pipeline 传
        ohlcv_by_code，这个止损（以及股票原有的硬止损）在实盘里从未真正算出
        触发过，回测里之所以一直正常是因为 backtester.py 自己把全量行情塞进
        了 ohlcv_by_code。改成自愈后不再依赖调用方记得传这个参数。
        """
        from zstock.strategy_management.strategy_section.rank_hold import last_bar_asof

        if stop_pct is None or positions is None or getattr(positions, "empty", True):
            return set()
        if "code" not in positions.columns or "entry_price" not in positions.columns:
            return set()
        candidates: List[Tuple[str, float]] = []
        for _, row in positions.iterrows():
            code = normalize_code(str(row.get("code")))
            if not code_filter(code):
                continue
            try:
                entry = float(row.get("entry_price"))
            except (TypeError, ValueError):
                continue
            if not (entry > 0):
                continue
            if str(row.get("entry_date") or "")[:10] == trade_date[:10]:
                continue
            candidates.append((code, entry))
        if not candidates:
            return set()

        frames: Dict[str, pd.DataFrame] = {}
        for code, _entry in candidates:
            frame = (ohlcv_by_code or {}).get(code)
            if frame is not None and not getattr(frame, "empty", True):
                frames[code] = frame
        missing = [code for code, _ in candidates if code not in frames]
        if missing and self._query_service is not None:
            start = (
                datetime.strptime(trade_date[:10], "%Y-%m-%d") - timedelta(days=10)
            ).strftime("%Y-%m-%d")
            try:
                batch = await self._query_service.get_ohlcv_batch(missing, start, trade_date[:10])
            except Exception as exc:
                logger.error("止损行情读取失败: %s", exc)
                batch = {}
            for code, frame in (batch or {}).items():
                frames[normalize_code(str(code))] = frame

        blocked: Set[str] = set()
        for code, entry in candidates:
            frame = frames.get(code)
            if frame is None or getattr(frame, "empty", True):
                continue
            bar = last_bar_asof(frame, trade_date)
            if bar is None:
                continue
            try:
                low = float(bar.get("low")) if "low" in getattr(bar, "index", []) else float("nan")
            except (TypeError, ValueError):
                low = float("nan")
            if not (low == low and low > 0):
                try:
                    low = float(bar.get("close"))
                except (TypeError, ValueError):
                    continue
            if low == low and low > 0 and low <= entry * (1.0 + stop_pct) + 1e-12:
                blocked.add(code)
        return blocked

    async def _stops_from_positions(
        self,
        positions: Optional[pd.DataFrame],
        ohlcv_by_code,
        trade_date: str,
    ) -> Set[str]:
        """手里的股票，当天最低价触及买入价的止损线，就列入当天禁买。"""
        from zstock.strategy_management.sleeve_combine import is_stock

        return await self._price_stop_block(
            positions, ohlcv_by_code, trade_date, self._hard_stop_pct(), is_stock
        )

    async def _etf_stops_from_positions(
        self,
        positions: Optional[pd.DataFrame],
        ohlcv_by_code,
        trade_date: str,
        industry_codes: Optional[Set[str]] = None,
    ) -> Set[str]:
        """手里的行业 ETF（含银行）/ 黄金，当天最低价触及各自买入价的止损线，
        就列入当天禁买。

        2026-12-13：行业 ETF 轮动池和黄金现在各自用独立的止损比例
        （_etf_hard_stop_pct / _gold_hard_stop_pct，默认值相同，都是 -0.06），
        分两次调用 _price_stop_block，不再共用同一个数字——两者概念上分属
        不同 sleeve（行业ETF轮动 vs 低波防御），独立配置后以后调整一个不会
        影响另一个。银行（512800）已经并入 INDUSTRY_ETFS（见 book_codes.py
        的改动说明），走行业 ETF 的那条止损线，不需要单独处理。
        """
        from zstock.common.book_codes import GOLD, industry_etfs

        pool = industry_codes if industry_codes is not None else industry_etfs()
        etf_codes = {normalize_code(c) for c in pool}
        gold_code = normalize_code(GOLD)
        etf_blocked = await self._price_stop_block(
            positions,
            ohlcv_by_code,
            trade_date,
            self._etf_hard_stop_pct(),
            lambda code: code in etf_codes,
        )
        gold_blocked = await self._price_stop_block(
            positions,
            ohlcv_by_code,
            trade_date,
            self._gold_hard_stop_pct(),
            lambda code: code == gold_code,
        )
        return etf_blocked | gold_blocked

    def _entry_confirm_days(self, cfg: Dict[str, Any]) -> int:
        try:
            days = int((cfg.get("final_score") or {}).get("entry_confirm_days") or 2)
        except (TypeError, ValueError):
            days = 2
        return max(days, 1)

    def _trail_pct(self, cfg: Dict[str, Any]) -> float:
        # 之前这里有一条到 self.config（实例自己的原始配置，不是传入的 cfg）的
        # 隐藏回退，和 _entry_confirm_days 只读 cfg 的写法不一致。正常调用路径下
        # cfg 经过 resolve_runtime_config/build_runtime_config 派生，
        # exit_rules.trend_trail_pct 一定会被填上默认值 -0.05，这条回退从未触发，
        # 是死代码；但它是个陷阱：一旦有代码绕过派生直接手写 cfg["exit_rules"]
        # （比如单测），会悄悄读到和 cfg 场景不一致的 self.config，造成参数来源
        # 串台。已删除，统一只读 cfg，和 _entry_confirm_days 保持一致。
        rules = (cfg or {}).get("exit_rules") or {}
        try:
            trail = float(rules.get("trend_trail_pct"))
        except (TypeError, ValueError):
            trail = -0.05
        return trail if trail < 0 else -0.05

    def _trail_requires_profit(self, cfg: Dict[str, Any]) -> bool:
        rules = (cfg or {}).get("exit_rules") or {}
        return bool(rules.get("trend_trail_requires_profit", True))

    def _trail_arm_min_profit_pct(self, cfg: Dict[str, Any]) -> float:
        rules = (cfg or {}).get("exit_rules") or {}
        try:
            return float(rules.get("trend_trail_arm_min_profit_pct", 0.05))
        except (TypeError, ValueError):
            return 0.05

    async def _trail_break_codes(
        self,
        positions: Optional[pd.DataFrame],
        ohlcv_by_code,
        trade_date: str,
        trail: float,
        *,
        requires_profit: bool = True,
        arm_min_profit_pct: float = 0.05,
    ) -> Set[str]:
        """收盘离买入以来最高收盘达到 trail 就卖。没有买入日的先留着。

        requires_profit 为真时须有浮盈（最高收盘高于买入价×(1+arm)）才启用移动止盈。
        """
        from zstock.strategy_management.sleeve_combine import is_stock
        from zstock.strategy_management.strategy_section.rank_hold import (
            closes_asof,
            last_bar_asof,
            trail_from_high_broken,
        )

        if positions is None or getattr(positions, "empty", True):
            return set()
        if "code" not in positions.columns:
            return set()
        entry_of: Dict[str, str] = {}
        entry_px: Dict[str, float] = {}
        for _, row in positions.iterrows():
            code = normalize_code(str(row.get("code")))
            if not is_stock(code):
                continue
            raw_entry = row.get("entry_date")
            if raw_entry is None or str(raw_entry) in ("", "nan", "NaT", "None"):
                continue
            entry = str(raw_entry)[:10]
            if entry == trade_date[:10]:
                continue
            entry_of[code] = entry
            if requires_profit:
                try:
                    px = float(row.get("entry_price"))
                except (TypeError, ValueError):
                    px = 0.0
                if px > 0:
                    entry_px[code] = px
        if not entry_of:
            return set()
        frames: Dict[str, pd.DataFrame] = {}
        for code in entry_of:
            frame = (ohlcv_by_code or {}).get(code)
            if frame is not None and not getattr(frame, "empty", True):
                frames[code] = frame
        missing = [code for code in entry_of if code not in frames]
        if missing and self._query_service is not None:
            start = min(entry_of[code] for code in missing)
            try:
                batch = await self._query_service.get_ohlcv_batch(
                    missing, start, trade_date[:10]
                )
            except Exception as exc:
                logger.error("移动止盈行情读取失败: %s", exc)
                batch = {}
            for code, frame in (batch or {}).items():
                frames[normalize_code(str(code))] = frame
        broken: Set[str] = set()
        for code, entry in entry_of.items():
            kw: Dict[str, Any] = {}
            if requires_profit:
                px = entry_px.get(code)
                if px is None or px <= 0:
                    continue
                kw["entry_price"] = px
                kw["arm_min_profit_pct"] = arm_min_profit_pct
            if trail_from_high_broken(
                closes_asof(frames.get(code), trade_date, entry),
                trail,
                **kw,
            ):
                broken.add(code)
        return broken

    def _remember_sectors(self, signals: Optional[pd.DataFrame]) -> None:
        if signals is None or getattr(signals, "empty", True):
            return
        if "code" not in signals.columns or "sector_code" not in signals.columns:
            return
        for _, row in signals.iterrows():
            code = normalize_code(str(row["code"]))
            sector = str(row.get("sector_code") or "").strip()
            if code and sector:
                self._sector_of[code] = sector

    def _liquidity_floor(self) -> Optional[float]:
        """新买入要求的最近 liquidity_window 日均成交额（元）。<=0 表示不启用。"""
        rules = self.config.get("exit_rules") or {}
        try:
            floor = float(rules.get("min_avg_amount") or 0.0)
        except (TypeError, ValueError):
            return None
        return floor if floor > 0 else None

    def _liquidity_window(self) -> int:
        rules = self.config.get("exit_rules") or {}
        try:
            window = int(rules.get("liquidity_window") or 20)
        except (TypeError, ValueError):
            window = 20
        return max(window, 1)

    async def _drop_untradable_stocks(
        self, signals: Optional[pd.DataFrame], trade_date: str
    ) -> Optional[pd.DataFrame]:
        """股价低于 5 元、报价不是正数、或流动性不足时，不新买。已持有的不在这里卖。

        2026-12-10 新增流动性筛选：之前从选股到下单全链路没有任何地方检查
        候选股票的成交额，M3 龙头候选可能是日均成交额很薄的小票——回测按
        开盘/收盘价直接成交的假设在实盘会失真（滑点大、甚至成交不掉）。
        这里按最近 liquidity_window（默认 20）个交易日的平均成交额过滤，
        不达标或历史不够都不新买（不能悄悄放行，和报价缺失同一个处理原则）。
        只挡新买入：已经持有的不因为这条被强制卖出——强制卖一只流动性已经
        变差的票本身就是另一个流动性风险，不该用这条机械触发。
        """
        from zstock.strategy_management.sleeve_combine import is_stock
        from zstock.strategy_management.strategy_section.rank_hold import (
            amounts_asof,
            last_bar_asof,
        )

        if signals is None or getattr(signals, "empty", True) or "code" not in signals.columns:
            return signals
        if self._query_service is None:
            return signals
        codes = []
        for raw in signals["code"].tolist():
            code = normalize_code(str(raw))
            if is_stock(code):
                codes.append(code)
        if not codes:
            return signals
        liquidity_window = self._liquidity_window()
        liquidity_floor = self._liquidity_floor()
        # 20 个交易日大约对应 30 个日历日；再加一倍余量防节假日把窗口挤空。
        lookback_days = max(10, liquidity_window * 2) if liquidity_floor else 10
        start = (
            datetime.strptime(trade_date[:10], "%Y-%m-%d") - timedelta(days=lookback_days)
        ).strftime("%Y-%m-%d")
        try:
            batch = await self._query_service.get_ohlcv_batch(codes, start, trade_date[:10])
        except Exception as exc:
            # 查不到行情就无法验证价格和流动性，当天不新买；已有持仓不受影响。
            logger.error("报价检查失败，当天不新买任何股票: %s", exc)
            batch = {}
        bad = set()
        illiquid = set()
        for code, frame in (batch or {}).items():
            if frame is None or getattr(frame, "empty", True) or "close" not in frame.columns:
                bad.add(normalize_code(str(code)))
                continue
            bar = last_bar_asof(frame, trade_date)
            if bar is None:
                bad.add(normalize_code(str(code)))
                continue
            try:
                close = float(bar.get("close"))
            except (TypeError, ValueError):
                bad.add(normalize_code(str(code)))
                continue
            opened = close
            try:
                opened = float(bar.get("open"))
            except (TypeError, ValueError):
                opened = close
            floor = self._min_stock_price()
            # 最低价门槛看当时真实股价，不看前复权价
            close = raw_price(close, bar.get("adj_factor"))
            if close != close or close < floor or (opened == opened and opened < 0):
                bad.add(normalize_code(str(code)))
                continue
            if liquidity_floor is not None:
                amounts = amounts_asof(frame, trade_date)
                recent = amounts[-liquidity_window:]
                if len(recent) < liquidity_window or (sum(recent) / len(recent)) < liquidity_floor:
                    illiquid.add(normalize_code(str(code)))
        # 这批里取不到任何行情的代码（batch 没返回），和报价缺失同样不能悄悄放行。
        returned = {normalize_code(str(c)) for c in (batch or {})}
        bad |= {c for c in codes if c not in returned}
        if not bad and not illiquid:
            return signals
        if bad:
            logger.info("报价异常，不买入: %s", ",".join(sorted(bad)))
        if illiquid:
            logger.info(
                "近%s日均成交额低于%.0f万元（或历史不足），不买入: %s",
                liquidity_window, (liquidity_floor or 0) / 1e4, ",".join(sorted(illiquid)),
            )
        excluded = bad | illiquid
        keep = signals["code"].map(lambda value: normalize_code(str(value)) not in excluded)
        kept = signals.loc[keep].copy()
        kept.attrs = dict(getattr(signals, "attrs", {}))
        return kept

    async def _load_factor_docs(self, method: str, trade_date: str, **kwargs):
        """按日从 query_service 读取已落库因子（生产在 factor_management 预计算脚本）。"""
        return await getattr(self._query_service, method)(trade_date, **kwargs)

    async def _detect_style(
        self,
        trade_date: str,
        index_ohlcv: Optional[pd.DataFrame] = None,
    ) -> Dict[str, object]:
        """编排：取指数行情 → sentiment.detect_style。"""
        if not self.config.get("style_switching"):
            return get_neutral_style()
        td = normalize_date(trade_date)
        if td in self._style_cache:
            return self._style_cache[td]
        try:
            df = index_ohlcv
            if df is None and self._query_service is not None:
                end_dt = datetime.strptime(td, "%Y-%m-%d")
                start_date = (end_dt - timedelta(days=400)).strftime("%Y-%m-%d")
                df, _ = await self._query_service.get_ohlcv(
                    "399300", start_date, td, period="daily"
                )
            result = detect_style(df, td, params=self.config)
        except Exception as e:
            logger.error(f"风格检测失败，使用中性默认: {e}")
            result = get_neutral_style()
        self._style_cache[td] = result
        return result

    def _remember_dragon_fields(
        self, trade_date: str, by_code: Dict[str, Dict[str, float]]
    ) -> None:
        """漏斗写入当日龙头字段缓存，供回测趋势退出同步读取。"""
        import math

        td = normalize_date(trade_date)
        bucket = self._dragon_field_cache.setdefault(td, {})
        for code, fields in by_code.items():
            cur = bucket.setdefault(str(code), {})
            for k, v in fields.items():
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(fv):
                    cur[str(k)] = fv

    def dragon_field_by_code(
        self,
        trade_date: str,
        field: str,
        codes: Optional[Set[str]] = None,
    ) -> Dict[str, float]:
        """同步读取漏斗缓存的龙头字段（如 f35）；无缓存则空 dict。"""
        td = normalize_date(trade_date)
        bucket = self._dragon_field_cache.get(td) or {}
        out: Dict[str, float] = {}
        wanted = {str(c) for c in codes} if codes is not None else None
        for code, fields in bucket.items():
            if wanted is not None and code not in wanted:
                continue
            if field in fields:
                out[code] = float(fields[field])
        return out

    # ----- M0 现场取数（编排 query_service，因子类禁止查库）-----

    async def load_real_data(
        self,
        trade_date: Optional[str] = None,
        lookback_days: int = FACTOR_LOOKBACK_DAYS,
        sectors: Optional[List[str]] = None,
        max_stocks: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        从数据库加载真实数据，返回 score_signals_live 所需的入参字典

        数据源：PostgreSQL（通过 query_service）

        Args:
            trade_date: 交易日期（YYYY-MM-DD 格式），默认今天
            lookback_days: 个股回溯日历天数（默认 120，与预计算一致）。指数至少再取 400 天。
            sectors: 指定板块列表，None 表示全量板块
            max_stocks: 限制处理的股票数量，None 表示全量

        Returns:
            包含以下字段的字典：
            - trade_date: 交易日期
            - all_stocks: 股票代码列表
            - stock_infos: 股票信息字典 {code: {name, is_st, ...}}
            - stock_ohlcv: OHLCV 数据字典 {code: DataFrame}
            - stock_flow_recent: 近期资金流字典 {code: List[Dict]}
            - sectors: 板块列表
            - sector_stocks: 板块成分股字典 {sector_code: [stock_codes]}
            - index_ohlcv: 指数 OHLCV 数据（沪深 300）
            - index_name: 指数名称
        """
        qs = self._query_service or get_data_query_service()

        # 1. 确定交易日期
        td = trade_date or datetime.now().strftime('%Y-%m-%d')
        start_date = (datetime.strptime(td, '%Y-%m-%d') - timedelta(days=lookback_days)).strftime('%Y-%m-%d')
        index_start = (
            datetime.strptime(td, '%Y-%m-%d') - timedelta(days=max(lookback_days, INDEX_LOOKBACK_DAYS))
        ).strftime('%Y-%m-%d')
        logger.info(
            f"📥 [real-data] 开始加载数据: trade_date={td}, "
            f"lookback={lookback_days}天 ({start_date} ~ {td}), 指数自 {index_start}"
        )

        # 2. 并发加载基础元数据（互不依赖）；股票池按 as_of 做 PIT
        all_stock_result, sector_result = await asyncio.gather(
            qs.get_all_stocks(as_of=td),
            qs.get_sector_list(),
        )
        all_stock_docs, _ = all_stock_result
        if max_stocks:
            all_stock_docs = all_stock_docs[:max_stocks]
        all_stocks = [d['code'] for d in all_stock_docs]
        stock_infos: Dict[str, Dict] = {
            doc['code']: {
                'code': doc['code'],
                'name': doc.get('name', ''),
                'is_st': doc.get('is_st', False),
                'is_mainboard': doc.get('is_mainboard', False),
            }
            for doc in all_stock_docs
        }
        logger.info(f"✅ [real-data] 股票信息加载完成: {len(all_stocks)} 只")

        # 3. 处理板块数据
        sector_list, _ = sector_result
        sector_list = sector_list or []
        if sectors:
            sector_list = [s for s in sector_list if s.get('sector_code') in sectors]

        # 构建板块成分股映射
        sector_stocks_map = {}
        for sector in sector_list:
            sector_code = sector.get('sector_code')
            stocks = sector.get('stocks', [])
            # 只保留在 all_stocks 中的股票
            stocks = [s for s in stocks if s in all_stocks]
            if stocks:  # 只保留有成分股的板块
                sector_stocks_map[sector_code] = stocks

        logger.info(f"✅ [real-data] 板块数据加载完成: {len(sector_stocks_map)} 个板块")

        # 4. 并发加载依赖 all_stocks 的大表数据
        flow_days = max(15, lookback_days // 4)
        stock_ohlcv, stock_flow_recent, index_ohlcv = await asyncio.gather(
            qs.get_ohlcv_batch(all_stocks, start_date, td),
            qs.get_capital_flow_recent_days(all_stocks, end_date=td, days=flow_days),
            qs.get_ohlcv_batch(['399300'], index_start, td),
        )

        logger.info(f"✅ [real-data] OHLCV 数据加载完成: {len(stock_ohlcv)} 只股票")
        logger.info(
            f"✅ [real-data] 资金流数据加载完成: {len(stock_flow_recent)} 只股票 "
            f"(days={flow_days})"
        )

        # 5. 指数数据（沪深 300）
        index_name = '沪深 300'
        logger.info(f"✅ [real-data] 指数数据加载完成: {index_name}")

        return {
            'trade_date': td,
            'all_stocks': all_stocks,
            'stock_infos': stock_infos,
            'stock_ohlcv': stock_ohlcv,
            'stock_flow_recent': stock_flow_recent,
            'sectors': sector_list,
            'sector_stocks': sector_stocks_map,
            'index_ohlcv': index_ohlcv,
            'index_name': index_name,
        }

    def _result_to_signals_df(self, result: Dict[str, Any]) -> pd.DataFrame:
        return signal_schema.result_to_signals_df(
            result,
            exit_universe_n=self._exit_universe_n(),
            top_k=self._cfg_top_k(),
            allow_new_open=True,
        )

    async def _run_funnel_live(self, data: Dict[str, Any], trade_date: str) -> Dict[str, Any]:
        idx_df = get_index_ohlcv_df(data.get("index_ohlcv") or {})
        sentiment = await self.market_sentiment(trade_date, index_df=idx_df)
        return await self._run_funnel(
            trade_date,
            sentiment,
            source="live",
            index_df=idx_df,
            all_stocks=data["all_stocks"],
            stock_infos=data["stock_infos"],
            sectors=data["sectors"],
            stock_ohlcv=data.get("stock_ohlcv"),
            sector_stocks=data.get("sector_stocks"),
            stock_flow_recent=data.get("stock_flow_recent"),
        )

    async def compute_signals(
        self,
        trade_date: Optional[str] = None,
        lookback_days: int = FACTOR_LOOKBACK_DAYS,
        sectors: Optional[List[str]] = None,
        max_stocks: Optional[int] = None,
        prebuilt_data: Optional[Dict[str, Any]] = None,
        prefer_precomputed: bool = True,
    ) -> pd.DataFrame:
        """对外推荐入口：预计算优先，失败则现场。两条路径都走 _run_funnel。"""
        td = trade_date or datetime.now().strftime("%Y-%m-%d")
        if prebuilt_data is None and prefer_precomputed:
            try:
                logger.info(f"🔍 {td} 尝试预计算信号（预计算快速路径）")
                return await self.score_signals(td)
            except ValueError as e:
                logger.info(f"预计算不可用，降级到实时计算: {e}")
        logger.info(f"📊 {td} 实时计算信号（M0~M5 完整流程）")
        return await self.score_signals_live(
            trade_date=td,
            lookback_days=lookback_days,
            sectors=sectors,
            max_stocks=max_stocks,
            prebuilt_data=prebuilt_data,
        )

    async def score_signals_live(
        self,
        trade_date: str,
        lookback_days: int = FACTOR_LOOKBACK_DAYS,
        sectors: Optional[List[str]] = None,
        max_stocks: Optional[int] = None,
        prebuilt_data: Optional[Dict[str, Any]] = None,
    ) -> pd.DataFrame:
        """现场路径：M0 OHLCV → _run_funnel(source=live) → signals DataFrame。"""
        td = trade_date
        if prebuilt_data is not None:
            data = prebuilt_data
        else:
            data = await self.load_real_data(
                trade_date=td,
                lookback_days=lookback_days,
                sectors=sectors,
                max_stocks=max_stocks,
            )
        result = await self._run_funnel_live(data, data.get("trade_date", td))
        return self._result_to_signals_df(result)

    async def score_signals(self, trade_date: str) -> pd.DataFrame:
        """预计算路径：库内预计算行 → _run_funnel(source=precomputed) → signals DataFrame。"""
        result = await self._run_funnel_precomputed(trade_date)
        return self._result_to_signals_df(result)

    async def _run_funnel_precomputed(self, trade_date: str) -> Dict[str, Any]:
        """预计算路径漏斗结果（含 ranked_all / funnel）。"""
        td = trade_date
        sentiment = await self.market_sentiment(td)
        if sentiment.get("data_missing"):
            raise ValueError(f"无预计算 M1 数据: {td}")
        # 2026-12-13 删除：红灯+_factor_stops_on_red() 时提前传空列表短路这段
        # 逻辑（_factor_stops_on_red 本身已删除）。红灯日照样正常加载全市场、
        # 跑完整的 M1-M5 打分——打分结果本来就不影响最终仓位（红灯仓位由
        # equity_budget/combine_by_light 唯一决定），少跑这段只是一个（而且
        # 从未真正生效过：生产一直是 stops_on_red=False）的性能优化，不是
        # 正确性所需的分支。
        all_stocks_docs = await self._get_all_stocks_cached(as_of=td)
        return await self._run_funnel(
            td,
            sentiment,
            source="precomputed",
            all_stocks=[d["code"] for d in all_stocks_docs],
            stock_infos={d["code"]: d for d in all_stocks_docs},
            sectors=await self._get_sectors_cached(as_of=td),
        )

    async def m3_universe_codes(self, trade_date: str) -> Set[str]:
        """策略漏斗按日宇宙：M3 候选代码（用于因子测评注入）。"""
        prev = self.config.get("universe_mode")
        self.config["universe_mode"] = "funnel"
        self._sync_runtime()
        try:
            result = await self._run_funnel_precomputed(trade_date)
        finally:
            if prev is None:
                self.config.pop("universe_mode", None)
            else:
                self.config["universe_mode"] = prev
            self._sync_runtime()
        codes = result.get("m3_codes") or set()
        return {str(c) for c in codes if c}

    # ===================== 账户 / 组合 / 风控 / 换手 =====================

    async def _generate_signals(
        self,
        trade_date: Optional[str] = None,
        lookback_days: int = FACTOR_LOOKBACK_DAYS,
        sectors: Optional[list] = None,
        max_stocks: Optional[int] = None,
        prebuilt_data: Optional[Dict] = None,
        prefer_precomputed: bool = True,
    ) -> pd.DataFrame:
        td = trade_date or datetime.now().strftime("%Y-%m-%d")
        logger.info(f"🎯 生成截面信号: trade_date={td}")
        compute = (
            self._signals.compute_signals
            if self._signals is not None
            else self.compute_signals
        )
        df = await compute(
            trade_date=td,
            lookback_days=lookback_days,
            sectors=sectors,
            max_stocks=max_stocks,
            prebuilt_data=prebuilt_data,
            prefer_precomputed=prefer_precomputed,
        )
        logger.info(
            f"✅ 信号生成完成: universe={len(df)} "
            f"grade={df.attrs.get('market_grade', '?')}"
        )
        return df

    async def execute_full_pipeline(
        self,
        trade_date: Optional[str] = None,
        lookback_days: int = FACTOR_LOOKBACK_DAYS,
        sectors: Optional[List[str]] = None,
        max_stocks: Optional[int] = None,
        current_positions: Optional[pd.DataFrame] = None,
        total_capital: float = 1e7,
        config: Optional[Dict] = None,
        prebuilt_data: Optional[Dict] = None,
        precomputed_signals: Optional[pd.DataFrame] = None,
        ohlcv_by_code: Optional[Dict[str, pd.DataFrame]] = None,
        prev_f35_by_code: Optional[Dict[str, float]] = None,
        index_closes: Optional[List[float]] = None,
        asset_closes: Optional[Dict[str, List[float]]] = None,
        index_bars: Optional[List[dict]] = None,
        respect_book_rebalance_band: bool = False,
        book_decision: Optional[BookDecision] = None,
        industry_weights: Optional[Dict[str, float]] = None,
        low_vol_weights: Optional[Dict[str, float]] = None,
    ) -> Dict:
        """
        Args:
            trade_date: 交易日，'YYYY-MM-DD'，默认今天。
            lookback_days: OHLCV 回看天数。
            sectors: 关心的板块名列表，None 走默认。
            max_stocks: 限制处理股票数（调试用）。
            current_positions: 当前持仓（code, weight, [score]）。
            total_capital: 总资金（用于换手成本估算）。
            config: 完整 strategy_params 或运行态覆盖；None 则用本实例 self.runtime。
            prebuilt_data: 离线测试时直接注入信号计算的入参，
                跳过 query_service 真实拉数。
            ohlcv_by_code: 趋势退出用的个股日线；缺省则「未创新高」支路为 False。
            prev_f35_by_code: 上一交易日 f35，供 bollinger_require_declining。
            index_bars: 指数行情。灯色用 index_closes（含判定日收盘）相对 120 日均线现算。
            respect_book_rebalance_band: 中性/防守日在偏离带内时保留当前持仓。
            book_decision: 回测层已 step 过的 Book 决策；传入则不再二次 step。
        """
        # config 覆盖必须先同步进 self.config，再派生 cfg：信号层(M1-M5，
        # _cfg_top_sectors/_cfg_sector_polarity/resolve_active_factors/
        # score_market_from_doc 等，见 _generate_signals 调用链)
        # 全部直接读 self.config/self.runtime 实例状态，从不接收这里的
        # config 参数；如果只用 _resolve_exec_config 派生出 cfg 给执行层
        # (_targets_by_light) 用，signal 和 execution 会读到两份不同配置
        # （signal 读旧的 self.config，execution 读这次传入的 config）。
        # 目前 backtester.py 会在调用前手动 _apply_config_override 规避，
        # 但这条路径本身不应该依赖调用方记得这么做——这里让
        # execute_full_pipeline 自己保证同源，_apply_config_override 对
        # 同样内容重复调用是幂等的，不会有副作用。
        if config:
            self._apply_config_override(config)
        cfg = self._resolve_exec_config(None)
        td = trade_date or datetime.now().strftime('%Y-%m-%d')
        if self._runtime_state_path and not self._runtime_state_loaded:
            self._load_runtime_file()
            self._runtime_state_loaded = True

        # _hard_stop_block 记录的是"当天"因硬止损卖出、当天禁止买回的股票，
        # 跨日必须清空。它不像 _exit_latch 那样每次调用都会和 held_now 取交集
        # 自我清理——note_hard_stop_sells/_stops_from_positions 只会往里加，
        # 从不基于日期移除，如果调用方（如 backtester.py）某天忘了在换日时
        # 显式清空，这个集合就会把前一天的禁买名单一直带到后面的交易日。
        # 这里让 pipeline 自己认日期：trade_date 变化（含回测逐日前进、或
        # 日期回退重跑）就重置，不依赖调用方记得清空。
        if self._last_pipeline_date is not None and self._last_pipeline_date != td:
            self._hard_stop_block = set()
        self._last_pipeline_date = td

        # 补全/跟踪 entry_date：已经带着有效值的不覆盖（回测自己模拟出来的，
        # 行为不变）；实盘/影子账传进来的 current_positions 从来没有这一列，
        # 这里从跨日状态回填——否则硬止损/移动止盈/当日买入保护/最短持有这些
        # 依赖 entry_date 的机制在实盘里不会触发（见 _track_entry_dates 文档）。
        current_positions = self._track_entry_dates(current_positions, td)
        # 2026-12-12 新增：entry_date 回填只解决了"算不算当天买的"，硬止损
        # 真正要用的数值 entry_price 还是缺的，见 _track_entry_prices 文档。
        current_positions = await self._track_entry_prices(current_positions, td)

        logger.info("=" * 60)
        logger.info(f"🚀 策略层管道启动 trade_date={td}")
        logger.info("=" * 60)

        results: Dict[str, Any] = {}

        if index_bars and index_closes is None:
            index_closes = [float(r["close"]) for r in index_bars]

        # 1. 信号
        if precomputed_signals is not None:
            signals_df = precomputed_signals
            logger.info(f"✅ 使用预计算信号: {len(signals_df)} 只候选")
        else:
            signals_df = await self._generate_signals(
                trade_date=td,
                lookback_days=lookback_days,
                sectors=sectors,
                max_stocks=max_stocks,
                prebuilt_data=prebuilt_data,
            )
        results['signals'] = signals_df
        style_regime = "neutral"
        if cfg.get("style_switching"):
            idx_df = pd.DataFrame(index_bars) if index_bars else None
            style = await self._detect_style(td, idx_df)
            style_regime = str(style.get("regime") or "neutral")
            results["style_detail"] = style
        results["style_regime"] = style_regime
        if hasattr(signals_df, "attrs"):
            signals_df.attrs["regime"] = style_regime
        if book_decision is not None:
            decision = book_decision
        else:
            held: List[str] = []
            if (
                current_positions is not None
                and not current_positions.empty
                and "code" in current_positions.columns
            ):
                held = [str(code) for code in current_positions["code"].tolist()]
            decision = await self.note_market_day(
                td,
                index_closes=index_closes,
                asset_closes=asset_closes,
                held=held,
                nav=float(total_capital) if total_capital else None,
            )
        from zstock.strategy_management.sleeve_combine import resolve_risk_gate

        trend_grade = str(decision.grade).lower()
        if trend_grade not in ("red", "yellow", "green"):
            trend_grade = "yellow"
        risk_gate = resolve_risk_gate(trend_grade)
        results["trend_grade"] = trend_grade
        results["risk_gate"] = risk_gate
        results["market_grade"] = trend_grade
        results["book_state"] = _state_for_grade(results["market_grade"])
        self._stamp_grade(signals_df, results["market_grade"])
        try:
            return await self._targets_by_light(
                td,
                grade=results["market_grade"],
                state=results["book_state"],
                signals_df=signals_df,
                current_positions=current_positions,
                total_capital=total_capital,
                cfg=cfg,
                results=results,
                ohlcv_by_code=ohlcv_by_code,
                prev_f35_by_code=prev_f35_by_code,
                respect_band=respect_book_rebalance_band,
                industry_weights=industry_weights,
                low_vol_weights=low_vol_weights,
                index_closes=index_closes,
            )
        finally:
            self._save_runtime_file()

    def _volatility_brake_metrics(
        self, index_closes: Optional[List[float]], brake: Dict[str, Any]
    ) -> Tuple[float, str]:
        """市场波动三档 → 风险仓缩放系数（股票+ETF）。"""
        from zstock.strategy_management.market_book import resolve_volatility_brake

        return resolve_volatility_brake(index_closes, brake)

    def _note_volatility_scale(
        self, index_closes: Optional[List[float]], brake: Dict[str, Any]
    ) -> float:
        """波动率刹车缩放系数（兼容旧调用方与单测）。"""
        scale, _ = self._volatility_brake_metrics(index_closes, brake)
        return scale

    async def _targets_by_light(
        self,
        trade_date: str,
        *,
        grade: str,
        state: str,
        signals_df: pd.DataFrame,
        current_positions: Optional[pd.DataFrame],
        total_capital: float,
        cfg: Dict[str, Any],
        results: Dict[str, Any],
        ohlcv_by_code,
        prev_f35_by_code,
        respect_band: bool,
        industry_weights: Optional[Dict[str, float]] = None,
        low_vol_weights: Optional[Dict[str, float]] = None,
        index_closes: Optional[List[float]] = None,
    ) -> Dict[str, Any]:
        """三个策略都跑，再按灯和当前持仓合成目标仓。

        股票要连续出现才买。卖掉看个股走势。行业 ETF 只占用股票预算没花完的部分，
        并且不买和手里股票同一类的；入选名单不变就沿用已有权重。
        其余给低波。
        """
        from zstock.common.book_codes import industry_etfs
        from zstock.strategy_management.sleeve_combine import (
            RISK_GATE_CLOSED,
            RISK_GATE_OPEN,
            RISK_GATE_STOCK_NO_NEW,
            RISK_GATE_REDUCE_ONLY,
            apply_drawdown_brake,
            cap_stock_budget,
            combine_grade_for_gate,
            cross_sleeve_blocked,
            equity_budget,
            combine_by_light,
            etf_sector_map,
            lock_same_day_buys,
            fit_industry_beside_stocks,
            is_risky,
            is_stock,
            resolve_risk_gate,
            theme_key,
        )
        from zstock.strategy_management.strategy_section.turnover_controller import (
            should_keep_positions,
        )
        from zstock.strategy_management.strategy_etf import IndustryEtfStrategy
        from zstock.strategy_management.strategy_etf.rotation import resolve_min_hold_days
        from zstock.strategy_management.strategy_low import LowVolatilityStrategy
        from zstock.strategy_management.strategy_low.allocation import park_weights
        from zstock.strategy_management.strategy_section.rank_hold import (
            intended_buys,
            rank_stock_weights,
        )

        # 宏观：闸门开/关/只减不增；波动率刹车在后面缩仓。连续出现才买。
        fs = cfg.get("final_score") or {}
        n = int(fs.get("top_k", 5))
        risk_gate = str(results.get("risk_gate") or "").lower()
        if risk_gate not in (
            RISK_GATE_CLOSED,
            RISK_GATE_STOCK_NO_NEW,
            RISK_GATE_REDUCE_ONLY,
            RISK_GATE_OPEN,
        ):
            risk_gate = resolve_risk_gate(str(results.get("trend_grade") or grade))
            results["risk_gate"] = risk_gate
        light_now = str(grade).lower()
        equity_scale = (cfg.get("book_regime") or {}).get("equity_scale")
        stock_room = equity_budget(
            light_now,
            str(results.get("style_regime") or "neutral"),
            equity_scale,
        )
        if risk_gate == RISK_GATE_CLOSED:
            stock_room = 0.0
        stock_no_new = risk_gate in (RISK_GATE_STOCK_NO_NEW, RISK_GATE_REDUCE_ONLY)
        # 2026-12-12 修复：原来先读 cfg["portfolio_optimization"]["max_weight_
        # per_stock"]，读不到才回退到 cfg["portfolio"]——但 build_runtime_
        # config 从来不会往 portfolio_optimization 这个键里写值（只会从
        # portfolio.max_weight_per_stock 抄一份到别的派生段），所以这个
        # "优先读 A"的分支从来没有被真正读到过的机会,只是看起来像是一个
        # 可以独立覆盖的配置入口，容易误导——真正的唯一来源一直只有
        # cfg["portfolio"]["max_weight_per_stock"]，现在直接读这一个。
        cap = float((cfg.get("portfolio") or {}).get("max_weight_per_stock", 0.2))
        held_stocks = [
            code for code in weight_map(current_positions) if is_stock(code)
        ]
        blocked = set()
        trailed = set()
        # 2026-12-12 删除：stock_sleeve_lock / stock_sleeve_drawdown_lock
        # 驱动的 self._sleeve_locked 锁仓分支——两个配置键在当前
        # strategy_params.json 里都不存在，锁仓代码本身也随之删除（见
        # backtester.py 同一次改动），这里不再需要按 _sleeve_locked
        # 分流，直接走原来 else 分支的逻辑。
        signals_df = await self._drop_untradable_stocks(signals_df, trade_date)
        blocked = set(getattr(self, "_hard_stop_block", set()) or set())
        blocked |= await self._stops_from_positions(
            current_positions, ohlcv_by_code, trade_date
        )
        self._hard_stop_block = blocked
        if blocked and signals_df is not None and not signals_df.empty and "code" in signals_df.columns:
            attrs = dict(getattr(signals_df, "attrs", {}))
            keep = signals_df["code"].map(lambda value: normalize_code(str(value)) not in blocked)
            signals_df = signals_df.loc[keep].copy()
            signals_df.attrs = attrs
        held_stocks = [code for code in held_stocks if code not in blocked]
        rank_signals = signals_df
        if _theme_cap(cfg) is not None and signals_df is not None and "sector_code" in signals_df.columns:
            rank_signals = signals_df.copy()
            rank_signals["sector_code"] = rank_signals["sector_code"].map(
                lambda value: theme_key(str(value or ""))
            )
        self._remember_sectors(rank_signals)
        name_cap = _name_cap(cfg)
        eligible = intended_buys(rank_signals, n, name_cap)
        streak = self._entry_streak
        # 黄灯：禁止股票新开，已持仓可维护；行业 ETF / 低波不受影响。
        if stock_no_new:
            held_buy_set = {normalize_code(c) for c in held_stocks if normalize_code(c)}
            eligible = [c for c in eligible if c in held_buy_set]
            for code in list(streak):
                if code not in held_buy_set:
                    streak.pop(code, None)
        eligible_set = set(eligible)
        for code in list(streak):
            if code not in eligible_set:
                streak.pop(code, None)
        for code in eligible:
            streak[code] = int(streak.get(code, 0)) + 1
        need = self._entry_confirm_days(cfg)
        confirmed = {code for code, days in streak.items() if days >= need}
        trailed = await self._trail_break_codes(
            current_positions,
            ohlcv_by_code,
            trade_date,
            self._trail_pct(cfg),
            requires_profit=self._trail_requires_profit(cfg),
            arm_min_profit_pct=self._trail_arm_min_profit_pct(cfg),
        )
        if trailed:
            logger.info("%s 最高收盘回撤卖出: %s", trade_date, ",".join(sorted(trailed)))
        stocks = rank_stock_weights(
            rank_signals,
            held_stocks,
            n=n,
            cap=cap,
            exit_codes=blocked | trailed,
            confirmed=confirmed,
            max_per_sector=name_cap,
            remembered_sectors=self._sector_of,
        )
        # 2026-12-13 删除：ma_stock_gate_window / index_mom20_gate(+floor) /
        # stock_mom_gate 三套独立的"再砍一次股票预算"机制。三者分别用沪深
        # 300 相对均线、指数20日动量、候选股平均动量 vs 全市场中位数动量
        # 三种不同口径，在 equity_budget 已经算出 stock_room 之后
        # 再追加一次缩放/清零——与灯/波动率并列的未承认宏观层。当前 book_regime
        # 没有配置这三个键。按用户要求（外层仅灯+波动率+硬顶）整段删除，不保留"关着的
        # 开关"。budget 现在就是 equity_budget 算出的 stock_room 本身。
        stocks = cap_stock_budget(stocks, stock_room)
        stocks = self._apply_turnover_buffer(
            stocks, current_positions, signals_df, trade_date,
            force_exit_codes=blocked | trailed,
        )
        stocks = cap_stock_budget(stocks, stock_room)
        fresh_exit = {
            normalize_code(str(code))
            for code in (blocked | trailed)
            if normalize_code(str(code))
        }
        same_day = set(_same_day_buy_floors(current_positions, trade_date))
        held_now = {
            normalize_code(code)
            for code, weight in weight_map(current_positions).items()
            if weight > 1e-8 and is_stock(code)
        }
        self._exit_latch &= held_now
        self._exit_latch -= same_day
        self._exit_latch |= fresh_exit - same_day
        must_exit = set(self._exit_latch)
        if must_exit:
            stocks = {
                code: weight
                for code, weight in stocks.items()
                if normalize_code(code) not in must_exit
            }
        # 行业ETF（含银行）/黄金当天触发止损的，这一轮都不选（无冷却，第二天
        # 满足条件可以立刻再买回——2026-12-10 新增，和股票的硬止损同一套机制。
        industry_codes = {normalize_code(code) for code in industry_etfs(cfg)}
        etf_stop_codes = await self._etf_stops_from_positions(
            current_positions, ohlcv_by_code, trade_date, industry_codes
        )
        qs = self._query_service
        if industry_weights is None:
            if qs is None:
                industry = {}
            else:
                held_etf = [
                    code
                    for code in (normalize_code(c) for c in weight_map(current_positions))
                    if code in industry_codes and code not in etf_stop_codes
                ]
                etf_min_hold = resolve_min_hold_days(cfg)
                etf_protected = self._etf_min_hold_protected(
                    current_positions, trade_date, etf_min_hold, industry_codes
                )
                industry = await IndustryEtfStrategy(query_service=qs).select(
                    trade_date,
                    held=held_etf,
                    params=cfg,
                    exclude=etf_stop_codes & industry_codes,
                    protected=etf_protected,
                )
        else:
            industry = dict(industry_weights)
        # 已删除的旁路（yellow_no_industry 黄灯清空 ETF / sleeve_lock）见
        # docs/decisions.md「2026-12-15 合成层旁路清理」。
        if low_vol_weights is None:
            if qs is None:
                # "没有数据源时停泊在哪里"是低波层自己的决定，合成层只把
                # 这份结果填进剩余权重（2026-12-15：字面量从 pipeline 移到
                # strategy_low.park_weights，行为不变）。
                low_vol = park_weights()
            else:
                # 低波档只看黄金（2026-12-13 起不再二选一——银行已经并入
                # 行业ETF轮动池，见 book_codes.py 的改动说明），不挑ETF轮动
                # 今天已经选中的黄金，也不挑今天刚止损卖出的黄金：前者是避免
                # 两个 sleeve 各自独立选中同一只标的、实际敞口被悄悄叠加；
                # 后者是止损卖出当天不能立刻换个 sleeve 的名义买回来，等于
                # 没止损。industry 里不会出现黄金（它不在 INDUSTRY_ETFS 里），
                # 这里的 exclude 实际只会命中 etf_stop_codes 那部分。
                low_vol = await LowVolatilityStrategy(query_service=qs).select(
                    trade_date,
                    params=cfg,
                    # 跨 sleeve 去重归合成层：低波层不需要知道 ETF 轮动今天
                    # 选了什么，只接收一份"今天不能买"的代码集合。
                    exclude=cross_sleeve_blocked(industry, etf_stop_codes),
                )
        else:
            low_vol = dict(low_vol_weights)
        current = weight_map(current_positions)
        book = cfg.get("book_regime") or {}
        held_etf_now = {
            code: weight
            for code, weight in current.items()
            if code in industry_codes and weight > 1e-8
        }
        combine_grade = combine_grade_for_gate(risk_gate)
        # 2026-12-26 1.38.5（采纳 k1，黄灯存量风险腿对称降档）：黄灯（stock_no_new）时
        # 既有行业 ETF 与既有股票的目标权重分别 × yellow_etf_scale / yellow_stock_scale
        # （当前均 0.5，先按原目标放好再整体乘，存量一起缩、不是只限新开）；少拿的权重
        # 由 combine_by_light 按既有优先序给低波。绿灯不传（1.0），红灯清股清 ETF 是
        # 既有行为（combine_by_light 的 red 分支）。两键改回 1.0 即退回 1.38.4 行为。
        etf_light_scale = 1.0
        stock_light_scale = 1.0
        if risk_gate == RISK_GATE_STOCK_NO_NEW:
            try:
                etf_light_scale = float(book.get("yellow_etf_scale", 1.0))
            except (TypeError, ValueError):
                etf_light_scale = 1.0
            try:
                stock_light_scale = float(book.get("yellow_stock_scale", 1.0))
            except (TypeError, ValueError):
                stock_light_scale = 1.0
        # 2026-12-25 实验（默认关闭）：红灯对 ETF 只“禁止新开仓”，不强平已有持仓。
        # 保留“当前持有且仍被 ETF 选码 select 选中”的 ETF，权重沿用当前权重
        # （不新开、不加仓、不重新归一）；ETF 自己选码不再选中（含硬止损/门槛
        # 失败/最短持有保护外的）就卖出，腾出的权重给低波。股票腿仍按红灯清零。
        red_hold_etf = bool(book.get("red_hold_etf")) and combine_grade == "red"
        # stock_room = equity_budget(灯[,风格])；波动率三档在合成后统一缩风险腿。
        stock_budget = stock_room
        industry_room = stock_room
        if red_hold_etf:
            industry = {
                code: weight
                for code, weight in held_etf_now.items()
                if code in industry
            }
            industry_room = 0.0
        else:
            industry = fit_industry_beside_stocks(
                industry,
                stocks,
                _sector_by_code(signals_df),
                held_etf_now,
                industry_room,
                etf_sw2=etf_sector_map(cfg),
                per_code_cap=book.get("max_weight"),
            )
        target = combine_by_light(
            combine_grade,
            stocks,
            industry,
            low_vol,
            red_hold_industry=red_hold_etf,
            etf_scale=etf_light_scale,
            stock_scale=stock_light_scale,
        )
        target = lock_same_day_buys(target, _same_day_buy_floors(current_positions, trade_date))
        # 2026-12-12 删除：账户净值回撤刹车（drawdown_brake / _note_drawdown_
        # scale）——用户要求不根据账户自己的盈亏历史做判断，只靠每个标的自己
        # 管好自己（个股硬止损/移动止盈、ETF/黄金/银行各自的止损）。现在只剩
        # 波动率刹车这一个风险敞口缩放输入，它看的是沪深300指数自己的波动率
        # 分位，不是账户的盈亏，符合"不依赖账户自身表现"这条要求。
        vol_brake = (cfg.get("book_regime") or {}).get("volatility_brake") or {}
        scale, vol_regime = self._volatility_brake_metrics(index_closes, vol_brake)
        if scale < 1.0 - 1e-12:
            target = apply_drawdown_brake(target, low_vol, scale)
        results["position_scale"] = scale
        results["volatility_regime"] = vol_regime
        results["industry_weights"] = industry
        results["low_vol_weights"] = low_vol
        book_cfg = cfg.get("book_regime") or {}
        # 2026-12-13 删除：`str(grade).lower() == "red" or` 这半句。
        # stock_budget 就是 equity_budget(light_now,...)，红灯时这个公式本来
        # 就恒为 0（除非管理员显式把 equity_scale.light.red 配成非零——那种
        # 情况下也应该尊重配置算出的真实预算，不该再用灯色字符串比较强行
        # 覆盖），`stock_budget <= 1e-12` 单独一个条件已经完全覆盖红灯场景，
        # 前半句是对同一个结论的第三次重复确认，删掉不改变当前配置下的任何
        # 实际行为。
        must_sell_stocks = stock_budget <= 1e-12 and any(
            is_stock(code) and weight > 1e-8 for code, weight in current.items()
        )
        held_must_exit = any(
            weight > 1e-8
            and is_stock(code)
            and normalize_code(code) in must_exit
            for code, weight in current.items()
        )
        if respect_band and current and not must_sell_stocks and not held_must_exit:
            band = float(book_cfg.get("rebalance_band", REBALANCE_BAND))
            min_util = float(book_cfg.get("min_utilization", MIN_UTILIZATION))
            if should_keep_positions(
                current, target, band=band, min_utilization=min_util
            ):
                keep = current_positions.copy() if current_positions is not None else holdings_frame(current)
                if "weight" not in keep.columns:
                    keep["weight"] = 0.0
                return self._book_result(
                    trade_date,
                    results,
                    state,
                    keep,
                    total_capital,
                    current_positions=current_positions,
                    rebalance_skipped=True,
                )
        booked = holdings_frame(target)
        scores = getattr(self, "_stock_scores", None) or {}
        if scores and "code" in booked.columns:
            stamped = []
            for code, row_score in zip(booked["code"], booked["score"]):
                val = scores.get(normalize_code(str(code)))
                stamped.append(float(row_score) if val is None else float(val))
            booked["score"] = stamped
        return self._book_result(
            trade_date,
            results,
            state,
            booked,
            total_capital,
            current_positions=current_positions,
        )

    def _apply_turnover_buffer(
        self,
        stocks: Dict[str, float],
        current_positions: Optional[pd.DataFrame],
        signals_df: Optional[pd.DataFrame],
        trade_date: str,
        *,
        force_exit_codes: Optional[set] = None,
    ) -> Dict[str, float]:
        """换手缓冲和最短持有。实盘和回测都走这里。

        force_exit_codes：今天已经被硬止损/移动止盈强制卖出的代码（见调用方的
        blocked | trailed）。必须传给 TurnoverController，否则一旦 min_hold_days>0，
        _protected_holds 只看"今天还在不在新目标里"，不知道这只是被风控强制平
        仓的，会把它保护回持仓——等于最短持有锁住了止损单。
        """
        from zstock.strategy_management.sleeve_combine import is_stock

        tc = getattr(self, "_turnover_controller", None)
        if tc is None:
            return stocks
        score_map: Dict[str, float] = {}
        if (
            signals_df is not None
            and not getattr(signals_df, "empty", True)
            and "code" in signals_df.columns
            and "final_score" in signals_df.columns
        ):
            for _, row in signals_df.iterrows():
                code = normalize_code(str(row["code"]))
                try:
                    score_map[code] = float(row["final_score"])
                except (TypeError, ValueError):
                    continue
        new_rows = [
            {"code": code, "weight": float(weight), "score": score_map.get(code, float("nan"))}
            for code, weight in stocks.items()
            if float(weight) > 1e-8
        ]
        new_df = pd.DataFrame(new_rows, columns=["code", "weight", "score"])
        cur_rows = []
        if (
            current_positions is not None
            and not getattr(current_positions, "empty", True)
            and "code" in current_positions.columns
        ):
            for _, row in current_positions.iterrows():
                code = normalize_code(str(row["code"]))
                if not is_stock(code):
                    continue
                # 分数优先用今天刚算出来的（score_map，来自当天 signals_df）：
                # 持仓只要还在今天的候选宇宙里，就应该用它最新的排名分，不能让
                # "明显优于当前最弱持仓"的比较拿一个可能是好几天前的旧分数当
                # 基准。只有今天的候选宇宙里完全没有这只代码（比如它已经跌出
                # 候选名单、但还靠 buffer/min_hold 留着）时，才退回它上一次留
                # 下的分数——这种情况下没有更新的数据可用。
                if code in score_map:
                    score = score_map[code]
                else:
                    try:
                        score = float(row.get("score"))
                    except (TypeError, ValueError):
                        score = float("nan")
                cur_rows.append(
                    {
                        "code": code,
                        "weight": float(row.get("weight") or 0.0),
                        "score": score,
                        "entry_date": row.get("entry_date"),
                    }
                )
        cur_df = pd.DataFrame(cur_rows, columns=["code", "weight", "score", "entry_date"])
        buffered = tc.apply_buffer_mechanism(
            new_df, cur_df, trade_date=trade_date, force_exit_codes=force_exit_codes
        )
        if buffered is None or buffered.empty:
            return {}
        out: Dict[str, float] = {}
        for _, row in buffered.iterrows():
            code = normalize_code(str(row["code"]))
            if is_stock(code):
                out[code] = float(row["weight"])
                try:
                    score_map[code] = float(row.get("score"))
                except (TypeError, ValueError):
                    pass
        self._stock_scores = score_map
        return out

    @staticmethod
    def _stamp_grade(signals_df: pd.DataFrame, grade: str) -> None:
        """信号表上的灯与账户用的 M1 保持同一份。"""
        if signals_df is None or not hasattr(signals_df, "attrs"):
            return
        stamped = str(signals_df.attrs.get("market_grade") or "")
        if stamped and stamped != grade:
            logger.error("信号灯 %s 与当日 M1 %s 不一致，改为 %s", stamped, grade, grade)
        signals_df.attrs["market_grade"] = grade
        if "market_grade" in getattr(signals_df, "columns", []):
            signals_df["market_grade"] = grade

    def _book_result(
        self,
        trade_date: str,
        results: Dict[str, Any],
        state: str,
        holdings: pd.DataFrame,
        total_capital: float,
        *,
        current_positions: Optional[pd.DataFrame] = None,
        rebalance_skipped: bool = False,
    ) -> Dict[str, Any]:
        if rebalance_skipped:
            trading_costs = {
                "turnover": 0.0,
                "cost_pct": 0.0,
                "cost_amount": 0.0,
                "fee_rate": float(getattr(self._turnover_controller, "fee_rate", 0.0)),
                "stamp_tax": float(getattr(self._turnover_controller, "stamp_tax", 0.0)),
            }
        else:
            trading_costs = self._turnover_controller.estimate_trading_costs(
                current_holdings=current_positions,
                new_holdings=holdings,
                total_capital=total_capital,
            )
        summary = book_result(
            trade_date,
            results,
            state,
            holdings,
            total_capital,
            rebalance_skipped=rebalance_skipped,
            trading_costs=trading_costs,
        )
        self._pipeline_result = summary
        logger.info("✅ 三状态账户 %s: %d 个目标", state, len(holdings))
        return summary

    def _resolve_exec_config(self, override: Optional[Dict] = None) -> Dict[str, Dict]:
        """执行态配置：与 self.config 同源，禁止再回落到另一份生产 cache。"""
        base_params = self.config if self.config else None
        return resolve_runtime_config(override, base_params=base_params)
