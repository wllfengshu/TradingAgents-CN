"""信号漏斗：M1→M5 共用编排（现场 / 预计算同一套打分）。"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from zstock.common.utils.common_utils import normalize_code, ohlcv_asof, select_top_k
from zstock.factor_management.factors_dragon import DragonFactors
from zstock.factor_management.factors_force import ForceFactors
from zstock.factor_management.factors_sector import SectorFactors
from zstock.strategy_management.strategy_section import schema as signal_schema
from zstock.strategy_management.strategy_section.selection import (
    pick_one_force_per_sector,
    resolve_force_gate_settings,
    score_and_compose_final,
    score_dragons_from_raw,
    score_sectors_from_raw,
)

logger = logging.getLogger(__name__)


class SignalFunnelMixin:
    """截面打分。

    过滤股票池后依次做板块、龙头、合力门禁和最终排序；宏观仓位只由灯与波动率控制。
    现场用行情现算，预计算读已落库的因子，两条路径的打分规则相同。
    """

    # 2026-12-13 删除：_sector_polarity_override（连同 pipeline.py 里
    # _cfg_sector_polarity/_cfg_sector_polarity_by_index 两个数据源）。灯色
    # 或沪深300指数自身20日动量曾经可以直接反转 M2 板块因子的打分方向，
    # 这比缩放预算更深——改的是内层算法的方向，不是外层给内层多少钱，和
    # 用户"外层仅灯+波动率控制预算、内层各自独立打分"的要求冲突。当前
    # sector_layer 没有配置任何相关键，是关闭状态的死代码，整段删除。

    # ===================== 主流程（现场 / 预计算共用）=====================
    # 唯一编排：M1 灯色（组合层用）→ 宇宙过滤 → M2 → M3 → M4/M5。
    # source 只决定 raw 从哪来（OHLCV 现场算 vs 库内预计算行），打分/门禁/TopK 同一套。

    async def _run_funnel(
        self,
        trade_date: str,
        sentiment: Dict[str, Any],
        *,
        source: str,
        index_df: Optional[pd.DataFrame] = None,
        all_stocks: List[str],
        stock_infos: Dict[str, Dict],
        sectors: List[Dict],
        stock_ohlcv: Optional[Dict[str, pd.DataFrame]] = None,
        sector_stocks: Optional[Dict[str, List[str]]] = None,
        stock_flow_recent: Optional[Dict[str, List[Dict]]] = None,
    ) -> Dict[str, Any]:
        """M1→M5 共用漏斗。返回 early_exit / ranked_all / funnel，由入口转 DataFrame 或 list。"""
        td = trade_date
        grade = str(sentiment.get("market_risk_level") or "yellow")

        # 2026-12-13 删除：`if grade == "red" and self._factor_stops_on_red():`
        # 整段提前退出分支，连同 pipeline.py::_factor_stops_on_red（及其配置
        # market_selection.stops_on_red）一并删除。红灯不开新仓这件事已经由
        # 组合层（sleeve_combine.equity_budget/combine_by_light）唯一决定，
        # M1-M5 打分本身不需要知道灯色就该停——继续正常跑完打分，只是多算
        # 一些注定不会被买入的候选排名，不影响最终仓位。当前生产一直是
        # stops_on_red=False，这里删除的是一个从未真正触发过的早退路径，
        # 不改变任何实际产出。

        scale = 1.0
        active = self._get_active_factors()

        umode = self._universe_mode()
        if umode == "full":
            filtered_stocks = set(all_stocks)
            filtered_sectors = list(sectors or [])
            logger.info(
                f"🔍 宇宙模式 full: 股 {len(filtered_stocks)} "
                f"板块 {len(filtered_sectors)}"
            )
        else:
            # 预计算路径通常无 OHLCV：禁止依赖价量的预过滤，保证与 live 主板过滤语义一致
            if source == "precomputed" and not stock_ohlcv:
                logger.info(
                    "预计算宇宙过滤不使用 OHLCV（apply_bollinger=False，仅元数据门禁）"
                )
            universe_res = self.prefilters.filter_universe(
                all_stocks,
                stock_infos=stock_infos,
                sectors=sectors,
                stock_data=stock_ohlcv or {},
                apply_main_board=True,
                apply_bollinger=False,
                # 2026-12-12 修复：漏掉 as_of 会让 live=True 恒成立（见
                # prefilters.apply_main_board_filter），导致回测对每个历史交易日都用
                # “今天”的 ST/退市名称去筛——历史上健康、后来才变 ST 的股票会被整段历史
                # 一起清掉，是用未来信息筛过去（生存者偏差）。传 as_of=td 后，历史日期
                # （ref < today）落回 live=False，不做 ST 名称过滤，只按上市/退市日期
                # 截断——这不是“获得了历史 ST 点对点数据”（stock_infos 本身就是当前
                # 静态快照，没有这个数据源），只是不再用现在的 ST 状态倒着筛历史，偏差
                # 方向从“虚高”变回“未知但不再系统性偏向乐观”。和 universe.py::
                # _build_prefilter_universe 的既有写法一致。
                as_of=td,
            )
            filtered_stocks = set(universe_res["stocks"])
            filtered_sectors = universe_res["sectors"]
            logger.info(
                f"🔍 宇宙模式 {umode}: 股 {len(all_stocks)}→{len(filtered_stocks)} "
                f"板块 {len(sectors or [])}→{len(filtered_sectors)}"
            )

        # ----- M2 -----
        sector_raw = await self._load_sector_raw(
            source=source,
            trade_date=td,
            filtered_sectors=filtered_sectors,
            sector_stocks=sector_stocks,
            stock_ohlcv=stock_ohlcv,
            stock_flow_recent=stock_flow_recent,
            filtered_stocks=filtered_stocks,
        )
        # full/prefilter：不截板块 topN；funnel：按配置 top_sectors
        sector_top_n = (
            10_000 if umode in ("full", "prefilter") else self._cfg_top_sectors()
        )
        m2_scores = score_sectors_from_raw(
            sector_raw,
            active_factors=active,
            top_n=sector_top_n,
            gates=self._cfg_layer_gates("sector_layer"),
            mom_quantile=(
                self._cfg_sector_mom_quantile()
                if hasattr(self, "_cfg_sector_mom_quantile")
                else None
            ),
            require_short_mom=bool(
                (self.config.get("sector_layer") or {}).get("require_short_mom")
            ),
        )
        top_sectors = select_top_k(m2_scores, sector_top_n)
        logger.info(
            f"✅ M2 板块 mode={umode} n={len(top_sectors)}: "
            f"{[s[0] for s in top_sectors[:12]]}"
            f"{'…' if len(top_sectors) > 12 else ''}"
        )

        # ----- M3 -----
        dragon_by_sector = await self._load_dragon_raw_by_sector(
            source=source,
            trade_date=td,
            top_sectors=top_sectors,
            sector_stocks=sector_stocks,
            stock_ohlcv=stock_ohlcv,
            filtered_stocks=filtered_stocks,
        )
        top_per = self._cfg_top_per_sector()
        all_candidates: List[Dict] = []
        for sector_code, _ in top_sectors:
            dragon_raw = dragon_by_sector.get(sector_code) or {}
            dragon_raw = {k: v for k, v in dragon_raw.items() if k in filtered_stocks}
            if not dragon_raw:
                continue
            m3_scores = score_dragons_from_raw(
                dragon_raw,
                active_factors=active,
                gates=self._cfg_layer_gates("dragon_layer"),
            )
            if not m3_scores:
                continue
            for code, m3_score in select_top_k(m3_scores, top_per):
                raw = dragon_raw.get(code) or {}
                f35 = raw.get("f35_bollinger_trend", float("nan"))
                try:
                    f35_f = float(f35)
                except (TypeError, ValueError):
                    f35_f = float("nan")
                ret5 = raw.get("stock_return_5d", float("nan"))
                try:
                    ret5_f = float(ret5)
                except (TypeError, ValueError):
                    ret5_f = float("nan")
                all_candidates.append(
                    signal_schema.make_candidate(
                        code,
                        sector_code,
                        m3_score,
                        f35_bollinger_trend=f35_f,
                        stock_return_5d=ret5_f,
                    )
                )
        all_candidates = signal_schema.dedupe_candidates_by_code(all_candidates)
        if source == "precomputed":
            await self._fill_stock_return_5d(td, all_candidates)
        if hasattr(self, "_remember_dragon_fields"):
            self._remember_dragon_fields(
                td,
                {
                    str(c["code"]): {
                        "f35_bollinger_trend": float(
                            c.get("f35_bollinger_trend", float("nan"))
                        )
                    }
                    for c in all_candidates
                    if c.get("code")
                },
            )
        m3_codes = {str(c["code"]) for c in all_candidates if c.get("code")}
        logger.info(f"✅ M3 候选: {len(all_candidates)}")

        if not all_candidates:
            logger.error(f"{td} 无 M3 候选")
            return {
                "early_exit": True,
                "exit_reason": "no_candidates",
                "trade_date": td,
                "market_risk_level": grade,
                "position_scale_factor": scale,
                "market_composite_score": float(sentiment.get("market_composite_score", 0.0)),
                "ranked_all": [],
                "m3_codes": set(),
                "mainline_sectors": [code for code, _ in top_sectors],
                "funnel": {"n_m3": 0, "n_m4": 0, "n_buy": 0, "stop": "no_m3"},
            }

        # ----- M4 + M5 -----
        force_map = await self._load_force_docs_map(
            source=source,
            trade_date=td,
            candidates=all_candidates,
            stock_flow_recent=stock_flow_recent,
            stock_ohlcv=stock_ohlcv,
        )
        coop_cfg = self.config.get("cooperative_force") or {}
        m4_threshold, gate_mode, min_sustained = resolve_force_gate_settings(coop_cfg)
        ranked = score_and_compose_final(
            candidates=all_candidates,
            top_sectors=top_sectors,
            m5_weights=self._cfg_final_weights(),
            active_factors=active,
            force_docs_map=force_map,
            m4_threshold=m4_threshold,
            gate_mode=gate_mode,
            min_sustained_days=min_sustained,
            min_keep=0,
            sweet_spot_filter=coop_cfg.get("sweet_spot_filter"),
        )
        ranked = pick_one_force_per_sector(
            ranked, [code for code, _ in top_sectors]
        )
        logger.info(f"✅ M4+M5 合力后: {len(ranked)}")

        if not ranked:
            logger.error(f"{td} M4 合力过滤后无候选")
            return {
                "early_exit": True,
                "exit_reason": "m4_empty",
                "trade_date": td,
                "market_risk_level": grade,
                "position_scale_factor": scale,
                "market_composite_score": float(sentiment.get("market_composite_score", 0.0)),
                "ranked_all": [],
                "m3_codes": m3_codes,
                "mainline_sectors": [code for code, _ in top_sectors],
                "funnel": {
                    "n_m3": len(all_candidates),
                    "n_m4": 0,
                    "n_buy": 0,
                    "stop": "m4_empty",
                },
            }

        top_k = int(self._cfg_top_k()) if hasattr(self, "_cfg_top_k") else len(ranked)
        return {
            "early_exit": False,
            "trade_date": td,
            "market_risk_level": grade,
            "position_scale_factor": scale,
            "market_composite_score": float(sentiment.get("market_composite_score", 0.0)),
            "ranked_all": ranked,
            "m3_codes": m3_codes,
            "mainline_sectors": [code for code, _ in top_sectors],
            "funnel": {
                "n_m3": len(all_candidates),
                "n_m4": len(ranked),
                "n_buy": min(len(ranked), max(0, top_k)),
                "stop": "ok",
            },
        }

    async def _fill_stock_return_5d(self, trade_date: str, candidates: List[Dict]) -> None:
        """预计算龙头表没有 stock_return_5d，按候选现查日线补上。

        口径与现场路径相同（DragonFactors.nd_returns，要求当日有 K 线）。
        不补的话合力层的量价背离否决在预计算路径永远不触发，和现场不一致。
        """
        qs = getattr(self, "_query_service", None)
        codes = [str(c["code"]) for c in candidates if c.get("code")]
        if qs is None or not codes or not hasattr(qs, "get_ohlcv_batch"):
            return
        start = (
            datetime.strptime(trade_date[:10], "%Y-%m-%d") - timedelta(days=40)
        ).strftime("%Y-%m-%d")
        frames = await qs.get_ohlcv_batch(codes, start, trade_date[:10])
        exact = {}
        for code, frame in DragonFactors.sorted_ohlcv_map(frames or {}).items():
            bars = ohlcv_asof(frame, trade_date, require_exact=True)
            if bars is not None:
                exact[normalize_code(str(code))] = bars
        returns = DragonFactors.nd_returns(exact, list(exact), 5)
        for cand in candidates:
            value = returns.get(normalize_code(str(cand.get("code"))))
            if value is not None:
                cand["stock_return_5d"] = float(value)

    async def _load_sector_raw(
        self,
        *,
        source: str,
        trade_date: str,
        filtered_sectors: List[Dict],
        sector_stocks: Optional[Dict[str, List[str]]],
        stock_ohlcv: Optional[Dict[str, pd.DataFrame]],
        stock_flow_recent: Optional[Dict[str, List[Dict]]],
        filtered_stocks: set,
    ) -> Dict[str, Dict[str, Any]]:
        """M2 raw：预计算读文档，现场用 OHLCV 算。"""
        if source == "precomputed":
            docs = await self._load_factor_docs("get_factor_sectors", trade_date)
            if not docs:
                raise ValueError(f"无预计算 M2 数据: {trade_date}")
            allowed = {
                s.get("sector_code") for s in filtered_sectors if s.get("sector_code")
            }
            if allowed:
                docs = [d for d in docs if d.get("sector_code") in allowed]
            return SectorFactors.raw_from_docs(docs)
        return SectorFactors.calculate_all_sector_factors_raw(
            filtered_sectors,
            sector_stocks or {},
            stock_ohlcv or {},
            stock_flow_recent or {},
            trade_date=trade_date,
            eligible_codes=filtered_stocks,
        )

    async def _load_dragon_raw_by_sector(
        self,
        *,
        source: str,
        trade_date: str,
        top_sectors: List[Tuple[str, float]],
        sector_stocks: Optional[Dict[str, List[str]]],
        stock_ohlcv: Optional[Dict[str, pd.DataFrame]],
        filtered_stocks: set,
    ) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """M3 raw：{sector_code: {code: raw}}。预计算读文档，现场用 OHLCV 算。"""
        if source == "precomputed":
            codes = [sc for sc, _ in top_sectors]
            docs = await self._load_factor_docs(
                "get_factor_dragons", trade_date, sector_codes=codes
            )
            by: Dict[str, Dict[str, Dict[str, Any]]] = {}
            for d in docs or []:
                code = d.get("code")
                sc = d.get("sector_code", "")
                if not code or code not in filtered_stocks:
                    continue
                by.setdefault(sc, {})[code] = DragonFactors.raw_from_doc(d)
            return by

        jobs = []
        for sc, _ in top_sectors:
            stocks = [s for s in (sector_stocks or {}).get(sc, []) if s in filtered_stocks]
            if stocks:
                jobs.append((sc, stocks))
        fundamentals = await self._load_fundamental_asof(trade_date)
        raw_by = (
            DragonFactors.calculate_all_dragon_factors_raw(
                jobs,
                stock_ohlcv or {},
                trade_date=trade_date,
                fund_provider=fundamentals,
            )
            if jobs
            else {}
        )
        return {sc: (raw_by.get(sc) or {}) for sc, _ in jobs}

    async def _load_fundamental_asof(self, trade_date: str) -> Optional[Dict[str, Dict[str, float]]]:
        """现场 M3 直接查库，不在进程内缓存基本面。"""
        qs = self._query_service
        if qs is None or not hasattr(qs, "get_fundamental_asof"):
            return None
        try:
            data = await qs.get_fundamental_asof(trade_date)
            return data or None
        except Exception as e:
            logger.error("基本面查询失败，f39/f40 将为空: %s", e)
            return None

    async def _load_force_docs_map(
        self,
        *,
        source: str,
        trade_date: str,
        candidates: List[Dict],
        stock_flow_recent: Optional[Dict[str, List[Dict]]],
        stock_ohlcv: Optional[Dict[str, pd.DataFrame]],
    ) -> Dict[str, Dict[str, Any]]:
        """M4 raw：{code: doc}。预计算读文档，现场用资金流/OHLCV/龙虎榜算。"""
        if source == "precomputed":
            docs = await self._load_factor_docs("get_factor_forces", trade_date)
            if not docs:
                raise ValueError(f"无预计算 M4 数据: {trade_date}")
            return {d["code"]: d for d in docs if d.get("code")}

        codes = [c.get("code") for c in candidates if c.get("code")]
        try:
            stock_lhb_recent = await self._query_service.batch_get_lhb_recent(
                codes, trade_date, days=10
            )
        except Exception as e:
            logger.error("龙虎榜加载失败（longhu_board_bonus 将为 0）: %s", e)
            stock_lhb_recent = {}
        raw_list = ForceFactors.apply_cooperative_force_raw(
            candidates,
            stock_flow_recent=stock_flow_recent,
            stock_ohlcv=stock_ohlcv,
            stock_lhb_recent=stock_lhb_recent,
            trade_date=trade_date,
        )
        return {r["code"]: r for r in raw_list if r.get("code")}


