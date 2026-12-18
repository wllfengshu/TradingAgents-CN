"""
Web 层策略每日信号服务

与回测共用同一条信号链路：
  StrategyPipeline.score_signals()  → StrategyPipeline.execute_full_pipeline()

API 路径通过 StrategyPipeline._generate_signals() 调用 compute_signals（预计算优先）。
一致性校验对比「回测直调 score_signals」与「API/_generate_signals」及完整管道输出。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from zstock.common.config.strategy_config import (
    build_runtime_config,
    load_strategy_params,
)
from zstock.strategy_management.market_book import (
    load_book_market_inputs,
    positions_to_weights_frame,
)
from zstock.strategy_management.pipeline import StrategyPipeline
from zstock.strategy_management.strategy_section.schema import extract_market_grade

logger = logging.getLogger(__name__)


class StrategySignalService:
    """策略信号查询与回测一致性校验。"""

    _instance: Optional["StrategySignalService"] = None
    _SIGNAL_COLUMNS = (
        "code",
        "sector_code",
        "rank",
        "signal_type",
        "final_score",
        "dragon_score",
        "force_composite_score",
        "market_grade",
        "position_scale",
        "trade_date",
    )

    def __init__(self) -> None:
        self._pipeline: Optional[StrategyPipeline] = None
        self._params_cache: Optional[Dict[str, Any]] = None
        self._runtime_config_cache: Optional[Dict[str, Dict]] = None
        self._book_lock = asyncio.Lock()
        self._book_snapshot: Optional[Dict[str, object]] = None

    @classmethod
    def instance(cls) -> "StrategySignalService":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @property
    def strategy_pipeline(self) -> StrategyPipeline:
        if self._pipeline is None:
            self._pipeline = StrategyPipeline()
        return self._pipeline

    @property
    def signal_pipeline(self) -> StrategyPipeline:
        """与 strategy_pipeline 同一实例（信号打分 + 执行）。"""
        return self.strategy_pipeline

    def _restore_book_for_date(self, trade_date: str) -> None:
        """按日对齐 Book：有快照则 restore，日期回退则 reset。"""
        pipe = self.strategy_pipeline
        if self._book_snapshot:
            pipe.book.restore(self._book_snapshot)
        pipe.book.prepare_for_date(trade_date)

    def _save_book_snapshot(self) -> None:
        self._book_snapshot = self.strategy_pipeline.book.snapshot()

    def load_strategy_params(self) -> Dict[str, Any]:
        if self._params_cache is not None:
            return self._params_cache
        self._params_cache = load_strategy_params()
        return self._params_cache

    def _load_runtime_config(self, override: Optional[Dict] = None) -> Dict[str, Dict]:
        """加载运行时配置（从 strategy_params 合并）。

        派生逻辑统一委托给 zstock.common.config.strategy_config.build_runtime_config()。
        """
        params = override or self.load_strategy_params()
        return build_runtime_config(params)

    def get_strategy_meta(self) -> Dict[str, Any]:
        params = self.load_strategy_params()
        return {
            "strategy_name": params.get("strategy_name", ""),
            "version": params.get("version", ""),
            "description": params.get("description", ""),
            "scoring_method": params.get("scoring_method", ""),
            "backtest": params.get("backtest", {}),
            "adaptive_rebalance": params.get("adaptive_rebalance", {}),
        }

    async def _load_execution_context(
        self,
        trade_date: str,
        *,
        use_qmt: bool = True,
        strict: bool = False,
    ) -> Dict[str, Any]:
        """strict=True 时 QMT 持仓/资金拿不到就直接抛错，不能静默退化。

        这份 current_positions/total_capital 会喂给 StrategyPipeline 算硬止损 /
        移动止盈 / 换手缓冲 / 回撤刹车（见 pipeline.py 的 _stops_from_positions
        等）——如果这里悄悄退化成"无当前持仓 + 默认资金"，这些风控规则在当天
        的目标权重计算里就全部不会触发，而外层看不出任何异常（只有日志里一行
        warning）。真正要下单（execute_orders）必须用 strict=True：QMT 拿不到
        就直接让这一轮失败，不能算出一份风控失效的目标仓直接喂给执行层。
        仅做信号预览 / 一致性校验（不下单）时用 strict=False 的退化行为没问题。
        """
        params = self.load_strategy_params()
        capital = float((params.get("backtest") or {}).get("initial_capital", 1e7))
        current_positions: Optional[pd.DataFrame] = None
        book = await load_book_market_inputs(trade_date)
        if use_qmt:
            try:
                from zstock.order_management.broker import QMTClientFactory

                client = QMTClientFactory.create()
                info = client.get_account_info()
                if info.total_value and info.total_value > 0:
                    capital = float(info.total_value)
                current_positions = positions_to_weights_frame(
                    client.get_positions(), capital
                )
            except Exception as exc:
                if strict:
                    raise RuntimeError(
                        f"无法获取 QMT 持仓/资金，拒绝在没有真实持仓上下文时生成下单目标: {exc}"
                    ) from exc
                logger.warning("QMT 持仓/资金不可用，使用默认资金且无当前持仓: %s", exc)
        return {
            "total_capital": capital,
            "current_positions": current_positions,
            "index_bars": book.index_bars,
            "index_closes": book.index_closes,
            "asset_closes": book.asset_closes,
        }

    async def get_daily_signals(
        self,
        trade_date: str,
        *,
        include_targets: bool = False,
        prefer_precomputed: bool = True,
        include_watch: bool = False,
        use_qmt: bool = True,
        require_qmt_context: bool = False,
    ) -> Dict[str, Any]:
        """
        获取指定交易日截面信号（与回测 score_signals 同 schema）。

        include_targets=True 时额外跑 StrategyPipeline（无当前持仓），返回目标权重。
        require_qmt_context=True 时 QMT 持仓/资金拿不到直接报错，不静默退化
        （execute_orders 真要下单时必须这样，见 _load_execution_context）。
        """
        td = trade_date
        source = "precomputed"
        try:
            signals_df = await self.strategy_pipeline.compute_signals(
                trade_date=td,
                prefer_precomputed=prefer_precomputed,
            )
        except ValueError:
            if not prefer_precomputed:
                raise
            source = "live"
            signals_df = await self.strategy_pipeline.compute_signals(
                trade_date=td,
                prefer_precomputed=False,
            )

        meta = self._extract_signal_meta(signals_df, td, source)
        buy_df = self._filter_buy(signals_df)
        payload: Dict[str, Any] = {
            "meta": meta,
            "buy_signals": self._dataframe_to_records(buy_df),
        }
        if include_watch:
            watch_df = signals_df
            if "signal_type" in signals_df.columns:
                watch_df = signals_df[signals_df["signal_type"] != "buy"]
            payload["watch_signals"] = self._dataframe_to_records(watch_df)

        if include_targets:
            runtime_cfg = self._load_runtime_config(self.load_strategy_params())
            exec_ctx = await self._load_execution_context(
                td, use_qmt=use_qmt, strict=require_qmt_context
            )
            async with self._book_lock:
                self._restore_book_for_date(td)
                summary = await self.strategy_pipeline.execute_full_pipeline(
                    trade_date=td,
                    config=runtime_cfg,
                    precomputed_signals=signals_df,
                    current_positions=exec_ctx.get("current_positions"),
                    total_capital=float(exec_ctx.get("total_capital", 1e7)),
                    index_bars=exec_ctx.get("index_bars"),
                    index_closes=exec_ctx.get("index_closes"),
                    asset_closes=exec_ctx.get("asset_closes"),
                    respect_book_rebalance_band=True,
                )
                self._save_book_snapshot()
            targets = summary.get("results", {}).get("final_holdings", pd.DataFrame())
            payload["pipeline_summary"] = {
                "status": summary.get("status"),
                "style_regime": summary.get("style_regime"),
                "regime": summary.get("regime"),
                "book_state": summary.get("book_state"),
                "book_regime": summary.get("book_regime"),
                "book_detail": summary.get("book_detail"),
                "market_grade": summary.get("market_grade"),
                "effective_top_k": summary.get("effective_top_k"),
                "reduce_only": summary.get("reduce_only"),
                "position_scale": summary.get("position_scale"),
                "attack_idle": summary.get("attack_idle"),
                "book_rebalance_skipped": summary.get("book_rebalance_skipped"),
                "statistics": summary.get("statistics"),
            }
            payload["targets"] = self._holdings_to_records(targets)

        return payload

    async def _latest_market_day(self) -> str:
        from zstock.common.utils.db_utils import get_database

        doc = await get_database()["zstock_ohlcv"].find_one(
            {"period": "D"}, {"trade_date": 1}, sort=[("trade_date", -1)]
        )
        return str(doc.get("trade_date") or "")[:10] if doc else ""

    async def _targets_from_shadow_snapshot(
        self, trade_date: str
    ) -> Tuple[pd.DataFrame, Dict[str, Any]]:
        """与 09:15 早盘一致：读 shadow/{trade_date}.json，拒绝缺档/空目标/旧 signal。"""
        from web.backend.job_scripts._base import load_shadow_for_calendar_day

        day = str(trade_date or "").strip()[:10]
        snapshot, err = load_shadow_for_calendar_day(day, require_non_empty_holdings=True)
        if err:
            raise ValueError(f"{err}，拒绝真实下单")

        signal_day = str(snapshot.get("signal_trade_date") or "").strip()[:10]
        market_day = await self._latest_market_day()
        if market_day and signal_day and signal_day < market_day:
            raise ValueError(
                f"影子账 signal_trade_date={signal_day} 落后于全市场最新行情日 "
                f"{market_day}（夜跑可能未用最新行情重算），拒绝真实下单"
            )

        holdings = snapshot.get("holdings") or []
        frame = pd.DataFrame(
            [
                {"code": str(h.get("code") or ""), "weight": float(h.get("weight") or 0.0)}
                for h in holdings
                if str(h.get("code") or "").strip()
            ]
        )
        payload: Dict[str, Any] = {
            "meta": {
                "trade_date": day,
                "source": "shadow",
                "market_grade": snapshot.get("market_grade"),
                "regime": snapshot.get("regime"),
                "book_state": snapshot.get("book_state"),
                "signal_trade_date": signal_day or None,
            },
            "shadow_snapshot": snapshot,
            "targets": self._holdings_to_records(frame),
        }
        logger.info(
            "从影子账加载目标 trade_date=%s signal_trade_date=%s holdings=%d",
            day,
            signal_day,
            len(holdings),
        )
        return frame, payload

    async def execute_orders(
        self,
        trade_date: str,
        *,
        prefer_precomputed: bool = True,
    ) -> Dict[str, Any]:
        """读当天影子账目标 → OrderManagementPipeline（与 09:15 早盘同一数据源）。"""
        from zstock.common.logging_setup import attach_file_log

        # 2026-12-10 新增：之前这条链路的日志只进 web_backend.log（单进程
        # 一份，和夜跑/盘前体检等其它日志混在一起），Job 面板里"日志 N 条"
        # 还受 API 返回条数上限约束，不是随时能查到的完整记录。这里额外
        # 挂一份 logs/order_execute/<日期>.log，和其它脚本按天分文件夹的
        # 约定一致（见 zstock/common/logging_setup.py），给这个"按钮"一份
        # 独立、完整、按天归档的记录。
        log_path = attach_file_log("order_execute")
        # 这行本身也进 job.logs（JobLogHandler 会捕获 root logger 的 INFO+），
        # 所以即使后面失败、没能走到下面 return 那行，用户也能在 Job 面板的
        # 日志区看到完整路径，不是只有成功时才看得到。
        logger.info("日志文件: %s", log_path)
        logger.info(
            "execute_orders 开始 trade_date=%s（目标来自影子账，非在线重算）",
            trade_date,
        )
        try:
            from web.backend.job_scripts._base import (
                SHADOW_LIVE_SUBMIT_STRATEGY,
                pipeline_for_shadow_live_submit,
            )

            holdings, payload = await self._targets_from_shadow_snapshot(trade_date)
            pipe = pipeline_for_shadow_live_submit()
            execution = await pipe.execute_full_pipeline(
                target_positions=holdings,
                trade_date=str(trade_date or "").strip()[:10],
                strategy=SHADOW_LIVE_SUBMIT_STRATEGY,
            )
        except Exception:
            logger.error(
                "execute_orders 失败 trade_date=%s", trade_date,
                exc_info=True,
            )
            raise
        logger.info(
            "execute_orders 结束 trade_date=%s status=%s",
            trade_date, (execution or {}).get("status"),
        )
        # log_file 带完整路径回传给前端：面板里只展示最近 100 行，完整记录
        # 要让用户能直接在本机打开这份文件看。
        return {"signals": payload, "execution": execution, "log_file": str(log_path)}

    async def validate_consistency(
        self,
        trade_date: str,
        *,
        score_tolerance: float = 1e-6,
        include_pipeline: bool = True,
        prefer_precomputed: bool = True,
    ) -> Dict[str, Any]:
        """
        回测一致性校验：
        1. backtest_path: signal_pipeline.score_signals()（回测快路径）
        2. api_path: StrategyPipeline.compute_signals()（API 路径）
        3. pipeline: execute_full_pipeline(precomputed) vs execute_full_pipeline(内部 generate)
        """
        td = trade_date
        runtime_cfg = self._load_runtime_config(self.load_strategy_params())

        backtest_df = await self.signal_pipeline.score_signals(td)
        api_df = await self.strategy_pipeline.compute_signals(
            trade_date=td,
            prefer_precomputed=prefer_precomputed,
        )

        signal_diffs = self._compare_signal_frames(
            backtest_df, api_df, score_tolerance=score_tolerance
        )
        checks: Dict[str, Any] = {
            "signals_backtest_vs_api": {
                "passed": len(signal_diffs) == 0,
                "backtest_universe": len(backtest_df),
                "api_universe": len(api_df),
                "backtest_buy_count": len(self._filter_buy(backtest_df)),
                "api_buy_count": len(self._filter_buy(api_df)),
            },
        }

        pipeline_diffs: List[Dict[str, Any]] = []
        if include_pipeline:
            exec_ctx = await self._load_execution_context(td, use_qmt=False)
            book_kwargs = {
                "index_bars": exec_ctx.get("index_bars"),
                "index_closes": exec_ctx.get("index_closes"),
                "asset_closes": exec_ctx.get("asset_closes"),
            }
            summary_bt = await self.strategy_pipeline.execute_full_pipeline(
                trade_date=td,
                config=runtime_cfg,
                precomputed_signals=backtest_df,
                **book_kwargs,
            )
            summary_api = await self.strategy_pipeline.execute_full_pipeline(
                trade_date=td,
                config=runtime_cfg,
                **book_kwargs,
            )
            pipeline_diffs = self._compare_pipeline_summaries(
                summary_bt, summary_api, weight_tolerance=score_tolerance
            )
            checks["pipeline_precomputed_vs_generator"] = {
                "passed": len(pipeline_diffs) == 0,
                "backtest_status": summary_bt.get("status"),
                "generator_status": summary_api.get("status"),
            }

        all_diffs = signal_diffs + pipeline_diffs
        return {
            "trade_date": td,
            "strategy_version": self.load_strategy_params().get("version", ""),
            "consistent": len(all_diffs) == 0,
            "checks": checks,
            "diffs": all_diffs,
        }

    @staticmethod
    def _extract_signal_meta(
        signals_df: pd.DataFrame, trade_date: str, source: str
    ) -> Dict[str, Any]:
        attrs = getattr(signals_df, "attrs", {}) or {}
        grade = extract_market_grade(signals_df)
        scale = attrs.get("position_scale", 1.0)
        if signals_df is not None and not signals_df.empty:
            if "position_scale" in signals_df.columns:
                try:
                    scale = float(signals_df["position_scale"].iloc[0])
                except (TypeError, ValueError):
                    pass
        buy_count = len(StrategySignalService._filter_buy(signals_df))
        return {
            "trade_date": trade_date,
            "source": source,
            "regime": str(attrs.get("regime", "neutral")),
            "market_grade": grade,
            "position_scale": float(scale if scale is not None else 1.0),
            "top_k": int(attrs.get("top_k", buy_count)),
            "universe_count": len(signals_df),
            "buy_count": buy_count,
        }

    @staticmethod
    def _filter_buy(signals_df: pd.DataFrame) -> pd.DataFrame:
        if signals_df is None or signals_df.empty:
            return pd.DataFrame()
        if "signal_type" in signals_df.columns:
            buy = signals_df[signals_df["signal_type"] == "buy"]
            if not buy.empty:
                return buy
        return signals_df

    @staticmethod
    def _dataframe_to_records(df: pd.DataFrame) -> List[Dict[str, Any]]:
        if df is None or df.empty:
            return []
        cols = [c for c in StrategySignalService._SIGNAL_COLUMNS if c in df.columns]
        out = df[cols].copy()
        out = out.replace({np.nan: None})
        records = out.to_dict(orient="records")
        for row in records:
            for k, v in list(row.items()):
                if isinstance(v, (np.floating, float)):
                    row[k] = float(v)
                elif isinstance(v, (np.integer, int)) and k == "rank":
                    row[k] = int(v)
        return records

    @staticmethod
    def _holdings_to_records(df: pd.DataFrame) -> List[Dict[str, Any]]:
        if df is None or df.empty:
            return []
        out = df.copy()
        out = out.replace({np.nan: None})
        records = out.to_dict(orient="records")
        for row in records:
            for k, v in list(row.items()):
                if isinstance(v, (np.floating, float)):
                    row[k] = float(v)
        return records

    @staticmethod
    def _compare_signal_frames(
        backtest_df: pd.DataFrame,
        api_df: pd.DataFrame,
        *,
        score_tolerance: float,
    ) -> List[Dict[str, Any]]:
        diffs: List[Dict[str, Any]] = []

        def _add(field: str, bv: Any, av: Any) -> None:
            diffs.append({"field": field, "backtest_value": bv, "api_value": av})

        for key in ("regime", "market_grade", "top_k"):
            bv = backtest_df.attrs.get(key) if hasattr(backtest_df, "attrs") else None
            av = api_df.attrs.get(key) if hasattr(api_df, "attrs") else None
            if bv is None and not backtest_df.empty and key in backtest_df.columns:
                bv = backtest_df[key].iloc[0]
            if av is None and not api_df.empty and key in api_df.columns:
                av = api_df[key].iloc[0]
            if str(bv) != str(av):
                _add(f"attrs.{key}", bv, av)

        bv = backtest_df.attrs.get("position_scale") if hasattr(backtest_df, "attrs") else None
        av = api_df.attrs.get("position_scale") if hasattr(api_df, "attrs") else None
        try:
            if abs(float(bv or 0) - float(av or 0)) > score_tolerance:
                _add("attrs.position_scale", bv, av)
        except (TypeError, ValueError):
            if bv != av:
                _add("attrs.position_scale", bv, av)

        buy_bt = StrategySignalService._filter_buy(backtest_df)
        buy_api = StrategySignalService._filter_buy(api_df)
        codes_bt = list(buy_bt["code"].astype(str)) if "code" in buy_bt.columns else []
        codes_api = list(buy_api["code"].astype(str)) if "code" in buy_api.columns else []
        if codes_bt != codes_api:
            _add("buy_codes", codes_bt, codes_api)

        if "code" not in backtest_df.columns or "code" not in api_df.columns:
            return diffs

        common = set(backtest_df["code"].astype(str)) & set(api_df["code"].astype(str))
        bt_idx = backtest_df.set_index(backtest_df["code"].astype(str))
        api_idx = api_df.set_index(api_df["code"].astype(str))

        for code in sorted(common):
            for col in ("rank", "final_score", "dragon_score", "force_composite_score"):
                if col not in bt_idx.columns or col not in api_idx.columns:
                    continue
                bv, av = bt_idx.at[code, col], api_idx.at[code, col]
                try:
                    if abs(float(bv) - float(av)) > score_tolerance:
                        _add(f"{code}.{col}", float(bv), float(av))
                except (TypeError, ValueError):
                    if bv != av:
                        _add(f"{code}.{col}", bv, av)

        return diffs

    @staticmethod
    def _compare_pipeline_summaries(
        summary_bt: Dict[str, Any],
        summary_api: Dict[str, Any],
        *,
        weight_tolerance: float,
    ) -> List[Dict[str, Any]]:
        diffs: List[Dict[str, Any]] = []

        def _add(field: str, bv: Any, av: Any) -> None:
            diffs.append({"field": field, "backtest_value": bv, "api_value": av})

        for key in (
            "status",
            "style_regime",
            "regime",
            "book_state",
            "market_grade",
            "effective_top_k",
            "reduce_only",
        ):
            bv, av = summary_bt.get(key), summary_api.get(key)
            if bv != av:
                _add(f"pipeline.{key}", bv, av)

        ps_bt = summary_bt.get("position_scale")
        ps_api = summary_api.get("position_scale")
        try:
            if abs(float(ps_bt or 0) - float(ps_api or 0)) > weight_tolerance:
                _add("pipeline.position_scale", ps_bt, ps_api)
        except (TypeError, ValueError):
            if ps_bt != ps_api:
                _add("pipeline.position_scale", ps_bt, ps_api)

        hold_bt = summary_bt.get("results", {}).get("final_holdings", pd.DataFrame())
        hold_api = summary_api.get("results", {}).get("final_holdings", pd.DataFrame())
        codes_bt = (
            sorted(hold_bt["code"].astype(str).tolist()) if not hold_bt.empty else []
        )
        codes_api = (
            sorted(hold_api["code"].astype(str).tolist()) if not hold_api.empty else []
        )
        if codes_bt != codes_api:
            _add("pipeline.final_holdings.codes", codes_bt, codes_api)
            return diffs

        if hold_bt.empty:
            return diffs

        bt_w = hold_bt.set_index(hold_bt["code"].astype(str))["weight"].astype(float)
        api_w = hold_api.set_index(hold_api["code"].astype(str))["weight"].astype(float)
        for code in codes_bt:
            try:
                if abs(float(bt_w[code]) - float(api_w[code])) > weight_tolerance:
                    _add(f"pipeline.weight.{code}", float(bt_w[code]), float(api_w[code]))
            except (KeyError, TypeError, ValueError):
                _add(f"pipeline.weight.{code}", bt_w.get(code), api_w.get(code))

        return diffs
