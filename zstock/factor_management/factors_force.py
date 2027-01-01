"""
合力因子计算模块（M4 raw）

公开接口（行情与资金流由调用方传入，本模块不查库）：
- fcoop1_main_net_ratio / fcoop2_main_retail_ratio / fcoop3_sustained_days
- fcoop4_turnover_quality / fcoop5_main_flow_acceleration
- fcoop6_main_force_aggression / fcoop7_super_large_net_ratio
- fcoop8_main_flow_trend_5d / f_mean_reversion_signal 等
- apply_cooperative_force_raw / lhb_bonus

M4 门禁与 M5 合成见 strategy_management。
"""

from __future__ import annotations

import logging
from bisect import bisect_right
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from zstock.common.utils.common_utils import (
    ensure_ohlcv_sorted,
    flow_docs_asof,
    is_limit_down,
    limit_price_vec,
    limit_ratio_needs_dates,
    ohlcv_asof,
    WAN_TO_YUAN,
)

from zstock.common.entity.factor_spec import FactorRegistry, FactorSpec, factor

logger = logging.getLogger(__name__)


def _ewm_adjust_false(x: np.ndarray, alpha: float) -> np.ndarray:
    """与 pandas ``Series.ewm(span=..., adjust=False).mean()`` 等价的向量化实现。

    y[0] = x[0]; y[t] = (1-alpha) * y[t-1] + alpha * x[t]
    """
    x = np.asarray(x, dtype=float)
    out = np.empty_like(x)
    if x.size == 0:
        return out
    out[0] = x[0]
    if x.size == 1:
        return out
    # 递推 y[t] = a*x[t] + b*y[t-1]，用 scipy C 实现（无 scipy 时退化为 Python 循环）
    b = 1.0 - alpha
    try:
        from scipy.signal import lfilter

        out, _ = lfilter([alpha], [1.0, -b], x, zi=[b * x[0]])
        return out
    except Exception:
        for i in range(1, x.size):
            out[i] = b * out[i - 1] + alpha * x[i]
        return out


# 预计算多窗口（网格搜索用）
_SUSTAINED_WINDOWS = (3, 5, 10)
_DEFAULT_SUSTAINED_WINDOW = 5

# P1a 龙虎榜加分（LHB）阈值
#
# 2026-12-09 数据源从 akshare/东方财富切到 stockdb 的 get_billboard_list()：
# 后者只给"股票+上榜原因"级别的买入额/卖出额/净额汇总，不像东方财富那样提供
# 逐个营业部席位的买入占比明细，所以原来按"机构席位占比""买一席位占比"算的
# inst_buy_ratio / top1_buy_ratio 这两个字段在新数据源下根本算不出来。改成
# 唯一能从汇总数字里稳健算出的信号：净买额占（买入+卖出）总额的比例——
# 买方资金越是压倒性地多于卖方，越接近"资金一致看多"的信号，用来近似原来
# "机构买入占比"想表达的意图（强资金倾向），但不再区分资金来源是机构还是
# 游资（那个区分依赖席位名称，现在拿不到）。
_LHB_NET_BUY_RATIO_THRESHOLD = 0.30  # 净买额占比 >30% 加分
_LHB_NET_BUY_BONUS = 15.0  # 净买额占比够高的加分（替代原机构+游资两项加分的合并）
_LHB_BASE_BONUS = 5.0   # 上榜基础加分（不变）
# 龙虎榜加分只认含截面日在内的最近若干个交易日。按“最近 N 条上榜记录”取数
# 会把几年前的上榜一直带到后面，查询接口和预计算切片都必须用这个窗口。
LHB_RECENT_TRADING_DAYS = 10


def lhb_recent_window_start(
    trade_dates: Sequence[str],
    trade_date: str,
    days: int = LHB_RECENT_TRADING_DAYS,
) -> Optional[str]:
    """返回含 trade_date 在内、向前数 days 个交易日的窗口起始日。

    trade_dates 必须是升序交易日。trade_date 当天若不是交易日，从不超过它的
    最近一个交易日起算。可用交易日不足 days 个时，从最早一个交易日起算。
    没有任何不超过 trade_date 的交易日时返回 None。
    """
    if days <= 0 or not trade_date:
        return None
    cutoff = str(trade_date)[:10]
    dates = [str(d)[:10] for d in trade_dates if str(d)[:10] <= cutoff]
    if not dates:
        return None
    # 调用方通常已升序；这里再保证一次，避免窗口起点取错。
    if dates != sorted(dates):
        dates = sorted(set(dates))
    right = bisect_right(dates, cutoff)
    if right <= 0:
        return None
    return dates[max(0, right - int(days))]

# 各因子字段名（apply_cooperative_force_raw 输出）：
#   fcoop1 主力净流入占比 / fcoop2 主散比(四档净额绝对值和为分母) / fcoop3 持续性 / fcoop4 换手质量 /
#   fcoop5 主力流入加速度 / fcoop6 主力进攻强度 / fcoop7 超大单净占比 / fcoop8 主力净流入5日趋势
#   及 A级因子 f_power_divergence / f_main_force_persistence / f_mean_reversion_signal


class ForceFactors:
    """合力层因子（M4）：公开单因子算子 + 批处理 raw。"""

    # ===================== 公开接口 =====================

    @staticmethod
    def apply_cooperative_force_raw(
        candidates: List[Dict],  # 候选列表 [{"code": "600000", "sector_code": "金融"}, ...]
        stock_flow_recent: dict = None,  # {code: [资金流文档]} 由 query_service.get_stock_flow_recent() 提供
        stock_ohlcv: dict = None,  # {code: DataFrame} 个股 OHLCV 数据，用于降级取成交额
        stock_lhb_recent: dict = None,  # {code: [龙虎榜文档]} 由 query_service.get_lhb_recent() 提供
        assume_sorted: bool = False,  # True 时跳过 OHLCV 排序，性能优化
        trade_date: Optional[str] = None,  # 截面日期，YYYY-MM-DD 格式
        lhb_window_start: Optional[str] = None,  # 龙虎榜有效窗口起始日，早于该日的上榜不加分
    ) -> List[Dict]:
        """
        【公开接口】返回全部候选（含未通过门槛的）的4个合力子因子原始值。

        Args:
            stock_lhb_recent: {code: [近N日龙虎榜文档]}，由 query_service.get_lhb_recent() 提供

        Returns:
            List[Dict]，含 fcoop1~4 及多窗口 fcoop3_sustained_days_{3,5,10}d，以及龙虎榜加分
        """
        _flow = stock_flow_recent or {}
        _ohlcv = stock_ohlcv or {}
        _lhb = stock_lhb_recent or {}

        result = []
        for c in candidates:
            code = c.get("code", "?")
            sector = c.get("sector_code", "?")

            metrics = ForceFactors._extract_candidate_metrics(
                c,
                _flow,
                _ohlcv,
                assume_sorted=assume_sorted,
                trade_date=trade_date,
            )
            main_flow = metrics["main_flow"]
            retail_flow = metrics["retail_flow"]
            total_volume = metrics["total_volume"]
            day_docs = metrics["day_docs"]
            from_inject = metrics["from_inject"]

            fcoop1 = ForceFactors.fcoop1_main_net_ratio(main_flow, total_volume)
            fcoop2 = ForceFactors.fcoop2_main_retail_ratio(
                main_flow, retail_flow, tier_flows=metrics.get("tier_flows")
            )

            fcoop4 = ForceFactors.fcoop4_turnover_quality(metrics["turnover_rate"])

            # 【新因子】主力流入加速度
            main_flow_accel = ForceFactors.fcoop5_main_flow_acceleration(metrics["day_docs"])

            # 【新因子】龙头持续性（近5日未跌停天数）
            limit_down_free = ForceFactors.limit_down_free_days(metrics.get("ohlcv_df"), code)

            # 【A级因子1】资金价格背离度
            power_divergence = ForceFactors.f_power_divergence(metrics.get("ohlcv_df"))

            # 【A级因子2】主力执着度
            main_force_persistence = ForceFactors.f_main_force_persistence(metrics["day_docs"])

            # 【A级因子3】超涨反转信号
            mean_reversion_signal = ForceFactors.f_mean_reversion_signal(metrics.get("ohlcv_df"))

            # 【P0新因子】fcoop6: 主力进攻强度
            main_force_aggression = ForceFactors.fcoop6_main_force_aggression(metrics["day_docs"])

            # 【P0新因子】fcoop7: 超大单净占比
            super_large_net_ratio = ForceFactors.fcoop7_super_large_net_ratio(metrics["day_docs"])

            # 【P0新因子】fcoop8: 主力净流入5日趋势
            main_flow_trend_5d = ForceFactors.fcoop8_main_flow_trend_5d(metrics["day_docs"])

            # P1a：龙虎榜加分因子。2026-12-14：显式透传 trade_date 给
            # lhb_bonus 做防御性截断（见该函数文档），这里本来就持有
            # trade_date 参数，只是之前没传下去。
            lhb_bonus = ForceFactors.lhb_bonus(
                code, _lhb, trade_date=trade_date, window_start=lhb_window_start
            )

            row: Dict[str, Any] = {
                "code": code,
                "sector_code": sector,
                "fcoop1_main_net_ratio": fcoop1,
                "fcoop2_main_retail_ratio": fcoop2,
                "fcoop4_turnover_quality": fcoop4,
                "fcoop5_main_flow_acceleration": main_flow_accel,  # 新因子
                "dragon_consistency_5d": limit_down_free,  # 新因子
                "f_power_divergence": power_divergence,  # A级因子1
                "f_main_force_persistence": main_force_persistence,  # A级因子2
                "f_mean_reversion_signal": mean_reversion_signal,  # A级因子3
                "longhu_board_bonus": lhb_bonus,
                "fcoop6_main_force_aggression": main_force_aggression,  # P0新因子
                "fcoop7_super_large_net_ratio": super_large_net_ratio,  # P0新因子
                "fcoop8_main_flow_trend_5d": main_flow_trend_5d,  # P0新因子
            }

            if from_inject:
                # 注入路径只有单日口径，多窗口非默认填 nan
                default_days = metrics["main_flow_days"]
                for w in _SUSTAINED_WINDOWS:
                    row[f"fcoop3_sustained_days_{w}d"] = (
                        default_days if w == _DEFAULT_SUSTAINED_WINDOW else float("nan")
                    )
                row["fcoop3_sustained_days"] = default_days
            else:
                for w in _SUSTAINED_WINDOWS:
                    row[f"fcoop3_sustained_days_{w}d"] = ForceFactors.fcoop3_sustained_days(
                        day_docs, w
                    )
                row["fcoop3_sustained_days"] = row[
                    f"fcoop3_sustained_days_{_DEFAULT_SUSTAINED_WINDOW}d"
                ]

            result.append(row)

        logger.info(f"✅ M4 原始因子收集完成: {len(result)} 只候选（含全部，不过滤）")
        return result

    @staticmethod
    @factor(
        FactorSpec(
            field="fcoop1_main_net_ratio",
            name_en="main_net_ratio",
            name_cn="主力净流入占比",
            definition="main_flow / total_volume",
            inputs=("main_flow", "total_volume"),
            outputs=("float",),
            layer="force",
            default_polarity="positive",
            regimes=("momentum",),
        )
    )
    def fcoop1_main_net_ratio(main_flow: float, total_volume: float) -> float:
        """主力净流入占比：main_flow / total_volume。流出为负，无效为 NaN。"""
        try:
            flow = float(main_flow)
            total = float(total_volume)
        except (TypeError, ValueError):
            return float("nan")
        if not np.isfinite(flow) or not np.isfinite(total) or total <= 0:
            return float("nan")
        return flow / total

    @staticmethod
    @factor(
        FactorSpec(
            field="fcoop2_main_retail_ratio",
            name_en="main_retail_ratio",
            name_cn="主力/散户比",
            definition="main / (|xl| + |l| + |m| + |s|)（四档净额绝对值之和）",
            inputs=("main_flow", "tier_flows"),
            outputs=("float",),
            layer="force",
            default_polarity="positive",
            regimes=("momentum",),
        )
    )
    def fcoop2_main_retail_ratio(
        main_flow: float,
        retail_flow: float,
        tier_flows: Optional[Dict[str, float]] = None,
    ) -> float:
        """主散比（主力资金净强度）：main / (|xl| + |l| + |m| + |s|)。

        2026-12-29 修复：原口径 ``main / (|main| + |retail|)`` 下，
        ``capital_flow`` 三档净额恒满足 ``main_net + m_net + s_net ≡ 0``，
        而 ``retail = (m_net + s_net) * WAN_TO_YUAN ≡ -main``，分母恒等于
        ``2|main|``，结果只剩 ±0.5 两个取值（99.99997% 的行落在 ±0.5±0.005），
        没有任何横截面排序信息。

        新口径分母改为四档净额绝对值之和（超大单/大单/中单/小单）：
        - 分子仍是主力净额，流出为负，极性不变；
        - 分母恒 ≥ 2|main|，取值落在 (0, ±0.5]，且能反映大单与超大单、
          中单与小单之间的对冲程度，分布连续（实测 sd≈0.35、1 万+ 个不同值）；
        - ``tier_flows`` 缺失（注入路径未提供四档）时退回旧两参数公式，
          保持接口兼容。
        """
        try:
            main = float(main_flow)
        except (TypeError, ValueError):
            return float("nan")
        if not np.isfinite(main):
            return float("nan")
        tiers = tier_flows or {}
        vals = []
        for key in ("xl", "l", "m", "s"):
            v = tiers.get(key) if isinstance(tiers, dict) else None
            if v is None:
                vals = []
                break
            try:
                fv = float(v)
            except (TypeError, ValueError):
                vals = []
                break
            if not np.isfinite(fv):
                vals = []
                break
            vals.append(fv)
        if len(vals) == 4:
            denom = sum(abs(v) for v in vals)
            if denom <= 0:
                return float("nan")
            return main / denom
        # 兼容旧调用：只有 main / retail 两参数
        try:
            retail = float(retail_flow)
        except (TypeError, ValueError):
            return float("nan")
        if not np.isfinite(retail):
            return float("nan")
        denom = abs(main) + abs(retail)
        if denom <= 0:
            return float("nan")
        return main / denom

    @staticmethod
    def _extract_candidate_metrics(
        candidate: Dict,
        stock_flow_recent: dict,
        stock_ohlcv: dict,
        assume_sorted: bool = False,
        trade_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """统一提取资金流 / 换手率指标（raw 与 filter 共用）。"""
        code = candidate.get("code", "?")
        injected_main = candidate.get("main_flow")
        injected_total = candidate.get("total_volume")
        day_docs: list = []
        from_inject = injected_main is not None and injected_total is not None
        ohlcv_df = None
        if code in stock_ohlcv:
            raw_df = (
                stock_ohlcv[code]
                if assume_sorted
                else ensure_ohlcv_sorted(stock_ohlcv[code])
            )
            ohlcv_df = (
                ohlcv_asof(raw_df, trade_date, require_exact=True)
                if trade_date
                else raw_df
            )

        if from_inject:
            main_flow = float(injected_main or 0.0)
            retail_flow = float(candidate.get("retail_flow", 0.0) or 0.0)
            total_volume = float(injected_total or 0.0)
            main_flow_days = float(candidate.get("main_flow_days", 0.0) or 0.0)
            inj_tiers = candidate.get("tier_flows")
            if isinstance(inj_tiers, dict) and all(
                inj_tiers.get(k) is not None for k in ("xl", "l", "m", "s")
            ):
                tier_flows = {k: float(inj_tiers[k]) for k in ("xl", "l", "m", "s")}
            else:
                tier_flows = None
        else:
            day_docs = flow_docs_asof(
                stock_flow_recent.get(code, []) or [],
                trade_date,
                require_exact=True,
            )
            if day_docs:
                today_doc = day_docs[-1]
                main_flow = float(today_doc.get("main_net", 0.0) or 0.0) * WAN_TO_YUAN
                retail_flow = (
                    float(today_doc.get("m_net", 0.0) or 0.0)
                    + float(today_doc.get("s_net", 0.0) or 0.0)
                ) * WAN_TO_YUAN
                total_volume = float(today_doc.get("turnover", 0.0) or 0.0)
                main_flow_days = ForceFactors.fcoop3_sustained_days(
                    day_docs, _DEFAULT_SUSTAINED_WINDOW
                )
                tier_flows = {}
                for key, field in (
                    ("xl", "xl_net"),
                    ("l", "l_net"),
                    ("m", "m_net"),
                    ("s", "s_net"),
                ):
                    v = today_doc.get(field)
                    tier_flows[key] = (
                        None if v is None else float(v or 0.0) * WAN_TO_YUAN
                    )
            else:
                # 2026-12-29 修复：当日无资金流记录时，原实现把 main_flow 置 0、
                # total_volume 用 OHLCV.amount 兜底，导致 fcoop1 = 0 / amount = 0.0
                # 以「真实零净流入」入库（全库 33 万行），在 minmax 打分里参与排序。
                # 无资金流 ⇒ 资金流类因子（fcoop1/fcoop2）本就无法计算，统一 NaN。
                main_flow = float("nan")
                retail_flow = float("nan")
                total_volume = float("nan")
                main_flow_days = 0.0
                tier_flows = None

            if total_volume == 0.0 and ohlcv_df is not None:
                if not ohlcv_df.empty and "amount" in ohlcv_df.columns:
                    total_volume = float(ohlcv_df["amount"].iloc[-1])
                    # 单位一致性守卫：上游 OHLCV.amount 契约为"元"。若数值明显偏小
                    # （中国 A 股正常个股当日成交额至少在千万级），说明上游数据源
                    # 单位不一致——此时**不做任何自动换算**（错误换算 3 个数量级
                    # 会直接污染 fcoop1 与 M4 门槛，比 total_volume=0 危害更大），
                    # 而是丢弃该值让下游走"无成交额"分支，并打 error 定位上游。
                    if 0.0 < total_volume < 1_000_000.0:
                        logger.error(
                            f"  M4单位异常 {code}: 成交额 {total_volume:.0f} 明显偏小，"
                            f"疑似上游 OHLCV.amount 单位不是元；已丢弃该值。"
                            f"请上游修复单位契约，禁止在此层做启发式换算。"
                        )
                        total_volume = 0.0
                    else:
                        logger.debug(
                            f"  M4数据警告 {code}: 资金流无成交额，fallback至"
                            f"OHLCV={total_volume:.0f}，可能跨日失真"
                        )

        injected_tr = candidate.get("turnover_rate")
        if injected_tr is not None:
            turnover_rate = float(injected_tr or 0.0)
        else:
            turnover_rate = 0.0
            if ohlcv_df is not None and not ohlcv_df.empty:
                last_row = ohlcv_df.iloc[-1]
                tr = last_row.get("turnover_rate")
                if tr is None:
                    tr = last_row.get("turnover", 0.0)
                turnover_rate = float(tr or 0.0)

        return {
            "main_flow": main_flow,
            "retail_flow": retail_flow,
            "total_volume": total_volume,
            "tier_flows": tier_flows,
            "main_flow_days": main_flow_days,
            "turnover_rate": turnover_rate,
            "day_docs": day_docs,
            "from_inject": from_inject,
            "ohlcv_df": ohlcv_df,
        }

    @staticmethod
    @factor(
        FactorSpec(
            field="fcoop3_sustained_days",
            name_en="sustained_days",
            name_cn="主力持续天数",
            definition="近 window 日主力净流入>0 的天数",
            inputs=("day_docs", "window"),
            outputs=("float",),
            layer="force",
            default_polarity="positive",
            regimes=("momentum",),
            windows=_SUSTAINED_WINDOWS,
            include_base=True,
        )
    )
    def fcoop3_sustained_days(day_docs: list, window: int) -> float:
        """近 window 日主力净流入 > 0 的天数（整数天数，非占比）。

        历史不足 window 日时返回 nan，避免把短窗口结果误标为 *_Nd。
        """
        if not day_docs or window <= 0 or len(day_docs) < window:
            return float("nan")
        tail = day_docs[-window:]
        return float(sum(1 for d in tail if float(d.get("main_net", 0.0) or 0.0) > 0))

    @staticmethod
    @factor(
        FactorSpec(
            field="fcoop5_main_flow_acceleration",
            name_en="main_flow_acceleration",
            name_cn="主力加速",
            definition="主力净流入加速度",
            inputs=("day_docs",),
            outputs=("float",),
            layer="force",
            default_polarity="positive",
            regimes=("momentum",),
        )
    )
    def fcoop5_main_flow_acceleration(day_docs: list) -> float:
        """【新因子】主力流入加速度：(今日净流 - 昨日净流) / 昨日成交额

        衡量主力资金进场的加速程度，二阶导数信号。
        返回值无单位，范围约 [-1, 1]（归一化）。
        """
        if not day_docs or len(day_docs) < 2:
            return float("nan")

        today_doc = day_docs[-1]
        yesterday_doc = day_docs[-2]

        today_main_net = float(today_doc.get("main_net", 0.0) or 0.0) * WAN_TO_YUAN
        yesterday_main_net = float(yesterday_doc.get("main_net", 0.0) or 0.0) * WAN_TO_YUAN
        yesterday_turnover = float(yesterday_doc.get("turnover", 0.0) or 0.0)

        if yesterday_turnover <= 1e-8:
            return float("nan")

        acceleration = (today_main_net - yesterday_main_net) / yesterday_turnover
        # 限制范围避免极端值
        acceleration = np.clip(acceleration, -1.0, 1.0)
        return float(acceleration)

    @staticmethod
    def limit_down_free_days(ohlcv_df, code: str = "") -> float:
        """【新因子】龙头持续性：近 5 日未跌停的天数

        衡量龙头的稳定性（避免高位砸盘）。
        跌停按涨跌停价四舍五入判定。需要 6 根收盘（5 个交易日 + 前收）。
        返回值为天数，范围 [0, 5]。
        """
        if ohlcv_df is None or ohlcv_df.empty or len(ohlcv_df) < 6:
            return float("nan")
        if "close" not in ohlcv_df.columns:
            return float("nan")

        closes = ohlcv_df["close"].to_numpy(dtype=float, copy=False)
        tail = closes[-6:]
        prev = tail[:-1]
        cur = tail[1:]
        _code = code or ""
        tdates = None
        if limit_ratio_needs_dates(_code) and "trade_date" in ohlcv_df.columns:
            tdates = ohlcv_df["trade_date"].tolist()[-5:]
        lim = limit_price_vec(_code, prev, tdates, up=False)
        valid = (prev > 0) & np.isfinite(cur)
        is_ld = valid & (cur > 0) & np.isfinite(lim) & (cur <= lim + 1e-6)
        free_days = int((valid & ~is_ld).sum())

        return float(free_days)

    @staticmethod
    @factor(
        FactorSpec(
            field="fcoop6_main_force_aggression",
            name_en="main_force_aggression",
            name_cn="主力进攻性",
            definition="主力进攻强度",
            inputs=("day_docs",),
            outputs=("float",),
            layer="force",
            default_polarity="positive",
            regimes=("momentum",),
        )
    )
    def fcoop6_main_force_aggression(day_docs: list) -> float:
        """【新因子 P0】fcoop6 主力进攻强度：(xl+L买单) / (xl+L卖单)

        核心逻辑: 主力不只是净流入，更要看买入行为是否强势。
        如果大单、超大单的买入金额远超卖出金额，说明主力进攻意愿强。

        Args:
            day_docs: 资金流文档列表（升序），取最后一个文档

        Returns:
            进攻强度比值，范围约 [0.01, 100.0]，典型值在 [0.5, 2.0]
            > 1.5 表示强进攻，< 0.67 表示主力撤退
        """
        if not day_docs:
            return float("nan")

        today_doc = day_docs[-1]

        try:
            xl_buy = float(today_doc.get("xl_buy_amount", 0.0) or 0.0)
            l_buy = float(today_doc.get("l_buy_amount", 0.0) or 0.0)
            xl_sell = float(today_doc.get("xl_sell_amount", 0.0) or 0.0)
            l_sell = float(today_doc.get("l_sell_amount", 0.0) or 0.0)

            # stockdb 只有主力合计（main_in/main_out），分档买卖额是旧来源的字段
            total_buy = float(today_doc.get("main_buy_amount", 0.0) or 0.0)
            total_sell = float(today_doc.get("main_sell_amount", 0.0) or 0.0)
            if not (total_buy > 0 or total_sell > 0):
                total_buy = xl_buy + l_buy
                total_sell = xl_sell + l_sell

            if total_buy <= 0 and total_sell <= 0:
                return float("nan")

            if total_sell <= 1:
                # 卖单量极小，说明主力基本只买不卖，进攻强度极高
                return min(total_buy / max(total_sell, 1.0), 100.0)

            ratio = total_buy / total_sell
            ratio = max(0.01, min(ratio, 100.0))
            return float(ratio)
        except Exception as e:
            logger.debug(f"fcoop6_main_force_aggression 计算失败: {e}")
            return float("nan")

    @staticmethod
    @factor(
        FactorSpec(
            field="fcoop7_super_large_net_ratio",
            name_en="super_large_net_ratio",
            name_cn="超大单净占比",
            definition="超大单净流入占比",
            inputs=("day_docs",),
            outputs=("float",),
            layer="force",
            default_polarity="positive",
            regimes=("momentum",),
        )
    )
    def fcoop7_super_large_net_ratio(day_docs: list) -> float:
        """【新因子 P0】fcoop7 超大单净占比：xl_net / total_volume

        核心逻辑: 超大单是机构/主力大资金的直接体现，提取最纯净的"聪明钱"信号。
        相比 fcoop1 用 main_net（含所有层级），fcoop7 只关注最大单笔资金。

        Args:
            day_docs: 资金流文档列表（升序），取最后一个文档

        Returns:
            超大单净占比，范围 [-1, 1]
        """
        if not day_docs:
            return float("nan")

        today_doc = day_docs[-1]

        try:
            xl_net = float(today_doc.get("xl_net", 0.0) or 0.0) * WAN_TO_YUAN
            turnover = float(today_doc.get("turnover", 0.0) or 0.0)

            if turnover <= 1e-8:
                return float("nan")

            ratio = xl_net / turnover
            ratio = max(-1.0, min(ratio, 1.0))
            return float(ratio)
        except Exception as e:
            logger.debug(f"fcoop7_super_large_net_ratio 计算失败: {e}")
            return float("nan")

    @staticmethod
    @factor(
        FactorSpec(
            field="fcoop8_main_flow_trend_5d",
            name_en="main_flow_trend_5d",
            name_cn="主力趋势(5日)",
            definition="近5日主力净流入占比线性斜率",
            inputs=("day_docs",),
            outputs=("float",),
            layer="force",
            default_polarity="positive",
            regimes=("momentum",),
        )
    )
    def fcoop8_main_flow_trend_5d(day_docs: list) -> float:
        """【新因子 P0】fcoop8 主力净流入5日趋势：每日 main_net_ratio 的线性回归斜率

        核心逻辑: 不是看主力今天进了多少，而是看主力进场的趋势是加速还是减速。
        正斜率 = 主力参与度在加速提升，负斜率 = 主力在逐步撤退。
        这是 fcoop1 的二阶导数信号。

        Args:
            day_docs: 资金流文档列表（升序），至少需要 3 天数据

        Returns:
            线性回归斜率，范围 [-1.0, 1.0]
        """
        if not day_docs or len(day_docs) < 3:
            return float("nan")

        try:
            window = min(5, len(day_docs))
            tail = day_docs[-window:]

            ratios = []
            for doc in tail:
                main_net = float(doc.get("main_net", 0.0) or 0.0) * WAN_TO_YUAN
                turnover = float(doc.get("turnover", 0.0) or 0.0)
                if turnover > 1e-8:
                    ratios.append(main_net / turnover)
                else:
                    ratios.append(float("nan"))

            valid_ratios = [(i, r) for i, r in enumerate(ratios) if np.isfinite(r)]
            if len(valid_ratios) < 3:
                return float("nan")

            x = np.array([i for i, _ in valid_ratios])
            y = np.array([r for _, r in valid_ratios])

            slope = np.polyfit(x, y, 1)[0]
            slope = float(np.clip(slope, -1.0, 1.0))
            return slope
        except Exception as e:
            logger.debug(f"fcoop8_main_flow_trend_5d 计算失败: {e}")
            return float("nan")

    @staticmethod
    def sigmoid(x: float, k: float = 1.0, x0: float = 0.0) -> float:
        """Sigmoid激活函数，将任意实数映射到[0,1]
        f(x) = 1 / (1 + exp(-k*(x-x0)))
        """
        try:
            result = 1.0 / (1.0 + np.exp(-k * (x - x0)))
            return float(result) if np.isfinite(result) else 0.5
        except (ValueError, OverflowError):
            return 0.5

    @staticmethod
    @factor(
        FactorSpec(
            field="f_power_divergence",
            name_en="power_divergence",
            name_cn="资金价格背离",
            definition="资金与价格走势背离度",
            inputs=("ohlcv_df",),
            outputs=("float",),
            layer="force",
            default_polarity="positive",
            regimes=("momentum",),
            catalog=False,
        )
    )
    def f_power_divergence(ohlcv_df: Optional[pd.DataFrame]) -> float:
        """
        【A级因子1】量价背离度：个股短期收盘价乖离率 / 成交量乖离率
        如果价格在涨，但成交量在缩，可能是“强控盘无分歧”信号；
        如果价格在涨，成交量爆量，可能是“筹码松动”即将反转信号。
        """
        if ohlcv_df is None or len(ohlcv_df) < 10:
            return float("nan")

        try:
            close_arr = ohlcv_df["close"].to_numpy(dtype=float, copy=False)
            vol_arr = ohlcv_df["volume"].to_numpy(dtype=float, copy=False)
            if close_arr.size >= 10 and vol_arr.size >= 10 and np.isfinite(close_arr).all() and np.isfinite(vol_arr).all():
                # 2026-12-29 性能优化：全部有限值时用 numpy 递推 ewm，等价于
                # pandas ewm(span, adjust=False).mean()；有缺失/非数值时走原 pandas 路径。
                ema5 = _ewm_adjust_false(close_arr, 2.0 / 6.0)
                vol_ema = _ewm_adjust_false(vol_arr, 2.0 / 21.0)
                with np.errstate(divide="ignore", invalid="ignore"):
                    divergence = ((close_arr - ema5) / ema5) * ((vol_arr - vol_ema) / vol_ema)
                last = float(divergence[-1])
                return last if np.isfinite(last) else float("nan")

            close = pd.to_numeric(ohlcv_df["close"], errors="coerce")
            vol = pd.to_numeric(ohlcv_df["volume"], errors="coerce")
            if int(close.notna().sum()) < 10 or int(vol.notna().sum()) < 10:
                return float("nan")
            ema5 = close.ewm(span=5, adjust=False).mean()
            vol_ema = vol.ewm(span=20, adjust=False).mean()
            close_divergence = (close - ema5) / ema5
            vol_divergence = (vol - vol_ema) / vol_ema
            divergence = close_divergence * vol_divergence
            last = divergence.iloc[-1]
            return float(last) if np.isfinite(last) else float("nan")
        except Exception as e:
            logger.debug(f"power_divergence计算失败: {e}")
            return float("nan")

    @staticmethod
    @factor(
        FactorSpec(
            field="f_main_force_persistence",
            name_en="main_force_persistence",
            name_cn="主力执着度",
            definition="主力持续买入执着度",
            inputs=("day_docs",),
            outputs=("float",),
            layer="force",
            default_polarity="positive",
            regimes=("momentum",),
            catalog=False,
        )
    )
    def f_main_force_persistence(day_docs: list) -> float:
        """【A级因子2】主力执着度 (Main Force Persistence)

        预期性能：Rank_IC ≥ 0.10, ICIR ≥ 2.0, p ≤ 0.01, Score ≥ 80分

        核心逻辑：
          连续多天主力净流入 > 0，说明主力有明确的目标和计划，
          高度执着且坚决，后续继续推升的概率大。

        公式：
          执着度 = min(连续净流入天数, 连续同向天数) / (窗口天数 + 1)

        只在连续净流入 ≥ 2 且这些天的主力净额 / 成交额 > 10% 时有效。
        """
        if not day_docs or len(day_docs) < 3:
            return float("nan")

        try:
            def _net(doc) -> float:
                return float(doc.get("main_net", 0.0) or 0.0)

            def _ratio(doc) -> float:
                # 2026-12-14 修复：main_net 单位是万元、turnover 是元，这里
                # 必须换算成同一单位再比（同文件 fcoop1/fcoop5/fcoop7/fcoop8
                # 都乘了 WAN_TO_YUAN）。之前漏乘导致比值恒在 1e-4 量级，
                # 永远不可能 > 0.10，本因子对几乎所有标的返回 NaN（静默失效）。
                net = _net(doc) * WAN_TO_YUAN
                turnover = float(doc.get("turnover", 0.0) or 0.0)
                if turnover <= 0:
                    return float("nan")
                return net / turnover

            consecutive_positive = 0
            for doc in reversed(day_docs):
                if _net(doc) > 0:
                    consecutive_positive += 1
                else:
                    break
            if consecutive_positive < 2:
                return float("nan")
            streak = list(reversed(day_docs))[:consecutive_positive]
            for doc in streak:
                ratio = _ratio(doc)
                if not np.isfinite(ratio) or ratio <= 0.10:
                    return float("nan")

            latest_sign = 1.0 if _net(day_docs[-1]) > 0 else -1.0
            same_direction = 0
            for doc in reversed(day_docs):
                net = _net(doc)
                if net == 0 or (net > 0) != (latest_sign > 0):
                    break
                same_direction += 1

            window = len(day_docs)
            persistence = min(consecutive_positive, same_direction) / float(window + 1)
            return float(persistence) if np.isfinite(persistence) else float("nan")
        except Exception as e:
            logger.debug(f"main_force_persistence计算失败: {e}")
            return float("nan")

    @staticmethod
    @factor(
        FactorSpec(
            field="f_mean_reversion_signal",
            name_en="mean_reversion_signal",
            name_cn="均值回归信号",
            definition="超涨后均值回归信号",
            inputs=("ohlcv_df",),
            outputs=("float",),
            layer="force",
            default_polarity="negative",
            regimes=("reversal",),
        )
    )
    def f_mean_reversion_signal(ohlcv_df) -> float:
        """【A级因子3】超涨反转信号 (Mean Reversion Signal)

        预期性能：Rank_IC ≥ 0.08, ICIR ≥ 1.8, p ≤ 0.05, Score ≥ 75分

        核心逻辑：
          股票价格相对MA20偏离过大（超涨）时，会在3-5日内回调至均值。
          这是市场的基本均值回复规律，在短期内极其稳定。

        公式：
          反转信号度 = (close - MA20) / ATR(20)
                    标准化映射到 [0, 1]

          其中：
            - 反转度 > 2.0 → 严重超涨 → 反转信号度接近1.0
            - 反转度 ≈ 0.0 → 完全贴合均线 → 反转信号度接近0.5
            - 反转度 < -2.0 → 严重超跌 → 反转信号度接近0.0

        过滤条件：
          1. 成交量 > MA(20) （排除低流动性）
          2. 有足够的历史数据（≥30天）

        返回值：[0, 1]，反转信号强度
        """
        if ohlcv_df is None or ohlcv_df.empty or len(ohlcv_df) < 30:
            return float("nan")

        try:
            # 2026-12-29 性能优化：原实现每次调用都建 4 个 Series、pd.concat + rolling，
            # 5,491 只票 × 一天要跑 2 万次小型 pandas 操作。这里只需求末尾窗口均值
            # （rolling(20, min_periods=1) 在最后一行 = 末 20 个值的算术平均），
            # 用 numpy 直接算；有非有限值时回退原 pandas 实现。
            _c = ohlcv_df["close"].to_numpy(dtype=float, copy=False)
            _v = ohlcv_df["volume"].to_numpy(dtype=float, copy=False)
            _h = ohlcv_df["high"].to_numpy(dtype=float, copy=False)
            _l = ohlcv_df["low"].to_numpy(dtype=float, copy=False)
            if (
                _c.size >= 30 and _v.size == _c.size and _h.size == _c.size and _l.size == _c.size
                and np.isfinite(_c).all() and np.isfinite(_v).all() and np.isfinite(_h).all() and np.isfinite(_l).all()
            ):
                n = _c.size
                w = 20
                win_h = _h[-w:]
                win_l = _l[-w:]
                prev_c = _c[n - w - 1:n - 1]
                tr_win = np.maximum(
                    win_h - win_l,
                    np.maximum(np.abs(win_h - prev_c), np.abs(win_l - prev_c)),
                )
                atr_last = float(tr_win.mean())
                ma20_last = float(_c[-w:].mean())
                vma20_last = float(_v[-w:].mean())
                if _v[-1] < vma20_last:
                    return float("nan")
                deviation = (_c[-1] - ma20_last) / (atr_last + 1e-8)
                reversion_signal = ForceFactors.sigmoid(deviation, k=0.5, x0=0.0)
                return float(reversion_signal) if np.isfinite(reversion_signal) else float("nan")

            close = ohlcv_df['close'].astype(float)
            volume = ohlcv_df['volume'].astype(float)
            high = ohlcv_df['high'].astype(float)
            low = ohlcv_df['low'].astype(float)

            # 计算ATR (Average True Range)
            hl_diff = high - low
            hc_diff = (high - close.shift(1)).abs()
            lc_diff = (low - close.shift(1)).abs()
            tr = pd.concat([hl_diff, hc_diff, lc_diff], axis=1).max(axis=1)
            atr = tr.rolling(window=20, min_periods=1).mean()

            # 计算价格偏离度
            price_ma20 = close.rolling(window=20, min_periods=1).mean()
            deviation = (close - price_ma20) / (atr + 1e-8)

            # 当前的偏离度（标准化）
            current_deviation = deviation.iloc[-1]

            # 用Sigmoid映射到[0,1]
            # 正偏离（超涨）→ 信号度接近1.0
            # 负偏离（超跌）→ 信号度接近0.0
            volume_ma20 = volume.rolling(window=20, min_periods=1).mean()
            if volume.iloc[-1] < volume_ma20.iloc[-1]:
                return float("nan")

            reversion_signal = ForceFactors.sigmoid(current_deviation, k=0.5, x0=0.0)
            return float(reversion_signal) if np.isfinite(reversion_signal) else float("nan")
        except Exception as e:
            logger.debug(f"mean_reversion_signal计算失败: {e}")
            return float("nan")

    @staticmethod
    @factor(
        FactorSpec(
            field="fcoop4_turnover_quality",
            name_en="turnover_quality",
            name_cn="换手质量",
            definition="换手率质量评分 0~1",
            inputs=("turnover_rate",),
            outputs=("float",),
            layer="force",
            default_polarity="negative",
            regimes=("reversal",),
        )
    )
    def fcoop4_turnover_quality(turnover_rate: float) -> float:
        """
        换手率质量评分（0~1）。

        turnover_rate 输入口径为百分数（如 2.0 = 2%），范围 [0.1%, 30%]。
        口径与 sync_ohlcv._enrich_turnover_rate 一致（成交量×10000/流通股本 → 百分数），
        不做小数/百分数自动换算（自动 ×100 会把 0.05%~0.2% 的冷盘误判为适中/过热）。

        评分规则：
        - [0.1%, 3%]：0.1（冷盘，成交不足）
        - [3%, 5%]：线性上升至 1.0（适度成交）
        - [5%, 20%]：1.0（最优区间）
        - [20%, 30%]：线性下降至 0.1（过热，可能风险）
        - >30%：0.1（严重过热）
        """
        t = float(turnover_rate or 0.0)

        if t <= 3.0:
            return 0.1
        if t <= 5.0:
            return 0.1 + 0.9 * (t - 3.0) / 2.0
        if t <= 20.0:
            return 1.0
        if t <= 30.0:
            return 1.0 - 0.9 * (t - 20.0) / 10.0
        return 0.1

    @staticmethod
    def lhb_bonus(
        code: str,
        stock_lhb_recent: Dict[str, List[Dict]],
        trade_date: Optional[str] = None,
        window_start: Optional[str] = None,
    ) -> float:
        """
        P1a 龙虎榜加分计算。

        返回值：基础加分 + 净买额占比加分，范围 [0, 20]（见上方 2026-12-09 的
        数据源切换说明：不再区分机构/游资来源，只看资金净流向是否足够压倒性）。

        2026-12-14 新增 trade_date 防御性截断：本函数原来完全不接收 trade_date，
        只按 stock_lhb_recent 里"日期最大的那条"当最新——当前两条真实调用路径
        （precompute_factors.py::slice_preloaded_data 的回测路径、
        query_service.py::batch_get_lhb_recent 的实盘路径）都已经在喂数据给
        apply_cooperative_force_raw 之前按 trade_date 做过截断，所以当前不会
        真的吃到截面日之后的龙虎榜记录；但这不代表函数本身是安全的——任何新
        调用方只要忘记在上游做这次截断，就会真的引入未来函数（用后面几天才
        上榜的记录给今天的分数加分）。这里不依赖"上游一定做对"，在函数内部
        自己也做一次截断，双重保险。trade_date=None 时保持原有行为完全不变
        （向后兼容，排序取最大日期的那条）。

        window_start 是有效窗口起始日（含）。传入后，早于该日的上榜记录不加分。
        预计算和实盘查询都应传入“含截面日在内最近 10 个交易日”的起始日；
        不传时只做未来截断，兼容旧的直接调用。
        """
        if not code or code not in stock_lhb_recent:
            return 0.0

        lhb_docs = stock_lhb_recent.get(code, [])
        if not lhb_docs:
            return 0.0

        if trade_date is not None:
            cutoff = str(trade_date)[:10]
            lhb_docs = [
                d for d in lhb_docs if str(d.get("trade_date", ""))[:10] <= cutoff
            ]
            if not lhb_docs:
                return 0.0

        if window_start is not None:
            start = str(window_start)[:10]
            lhb_docs = [
                d for d in lhb_docs if str(d.get("trade_date", ""))[:10] >= start
            ]
            if not lhb_docs:
                return 0.0

        # 按 trade_date 排序，取最新的龙虎榜记录
        lhb_docs_sorted = sorted(
            lhb_docs, key=lambda d: d.get("trade_date", ""), reverse=True
        )
        latest = lhb_docs_sorted[0]

        bonus = _LHB_BASE_BONUS  # 上榜基础 +5

        net_buy_ratio = float(latest.get("net_buy_ratio", 0.0) or 0.0)
        if net_buy_ratio > _LHB_NET_BUY_RATIO_THRESHOLD:
            bonus += _LHB_NET_BUY_BONUS

        return bonus


# 测评字段（批处理产出，无独立公开算子）
FactorRegistry.register(
    FactorSpec(
        field="dragon_consistency_5d",
        name_en="dragon_consistency_5d",
        name_cn="龙头持续性(5日)",
        definition="近5日未跌停天数",
        inputs=("ohlcv_df",),
        outputs=("float",),
        layer="force",
        default_polarity="positive",
        regimes=("momentum",),
        catalog=False,
        eval=True,
    )
)
FactorRegistry.register(
    FactorSpec(
        field="longhu_board_bonus",
        name_en="longhu_board_bonus",
        name_cn="龙虎榜加分",
        definition="龙虎榜机构/游资结构加分",
        inputs=("code", "stock_lhb_recent"),
        outputs=("float",),
        layer="force",
        default_polarity="positive",
        regimes=("momentum",),
        catalog=False,
        eval=True,
    )
)
