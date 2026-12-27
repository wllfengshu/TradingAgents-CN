"""
日频截面策略回测器

定位：
- 配合 StrategyPipeline 把"每个交易日的目标持仓"按日次再平衡跑出净值曲线；
- 不依赖 Qlib，纯 pandas/numpy 实现；
- 输入既支持真实 OHLCV（从 query_service 拉），也支持离线注入。

回测假设：
- T 日收盘生成信号，买入和卖出都在 T+1 开盘成交；卖出的部分吃到隔夜涨跌，
  新买的部分只吃 T+1 开盘到收盘；
- T+1 停牌或开盘封跌停的卖不出，继续持有，相应缩减当天的买入；
- 后续持仓日的收益用每日 close→close；
- 成本：买入腿 fee_rate，卖出腿 fee_rate + stamp_tax（印花税）；
  债基/黄金按账务事实免佣（固定常量 FEE_FREE_CODES，不是策略配置参数）；
- 硬止损按当日 low 触发，成交价取 open（跳空）或止损价；收盘封跌停或停牌卖不出；
- 开盘封涨停买不进。当日买入的份额当天不能卖。加仓只吃开盘到收盘，不吃隔夜缺口；
- 滑点：backtest.slippage_bps_per_side（单边 bps），与佣金/印花税叠加；
  未设则为 0。仍未建模：整手、冲击成本（超出固定 bps 部分）。

入口：
- Backtester.run() — 注入 ohlcv_provider / signal_provider 的编程接口
- Backtester.run_real_data() — 从 PostgreSQL 拉 OHLCV + 可选预计算因子
- Backtester.run_cli() — CLI（python -m zstock.strategy_management.script.backtester）

返回：
- BacktestResult.equity_curve  累计净值
- BacktestResult.daily_returns 日收益率
- BacktestResult.holdings_log  每个再平衡日的持仓快照
- BacktestResult.metrics       综合指标
"""

from __future__ import annotations

import asyncio
import argparse
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from zstock.common.utils.common_utils import (
    is_equity_etf,
    is_limit_down,
    is_limit_up,
    normalize_code,
    normalize_date,
    raw_price,
)
from zstock.common.book_codes import BOOK_OHLCV_CODES, INDEX_CODE, is_t0
from zstock.strategy_management.market_book import (
    BOOK_LOOKBACK_CALENDAR_DAYS,
    book_should_rebalance,
    holdings_frame,
    needs_book_trade,
    park_treasury,
    weight_map,
)

import logging

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zstock.strategy_management.strategy_section.schema import extract_market_grade
from zstock.strategy_management.pipeline import StrategyPipeline, _state_for_grade
from zstock.strategy_management.sleeve_combine import is_stock, sleeve_of
from zstock.common.config.strategy_config import (
    load_strategy_params,
    resolve_runtime_config,
)


# ─────────────────────────────────────────────────────────────────
# 配置加载：唯一入口 resolve_runtime_config（strategy_config SSOT）
# ─────────────────────────────────────────────────────────────────


def load_runtime_config(
    override: Optional[Dict] = None,
    *,
    base_params: Optional[Dict] = None,
) -> Dict[str, Dict]:
    """回测脚本用的运行态配置，委托 strategy_config.resolve_runtime_config。"""
    return resolve_runtime_config(override, base_params=base_params)


@dataclass
class BacktestResult:
    equity_curve: pd.Series  # index: date(str), value: 净值
    daily_returns: pd.Series  # 日收益率
    drawdown_curve: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))
    turnover_series: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))
    cost_series: pd.Series = field(default_factory=lambda: pd.Series(dtype=float))
    holdings_log: List[Dict[str, Any]] = field(default_factory=list)
    trades: List[Dict[str, Any]] = field(default_factory=list)
    metrics: Dict[str, float] = field(default_factory=dict)
    config_snapshot: Dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        m = self.metrics
        cfg = self.config_snapshot
        lines = [
            "",
            "╔══════════════════════════════════════════════════════════════════╗",
            "║                          回测结果摘要                            ║",
            "╚══════════════════════════════════════════════════════════════════╝",
            "── 回测配置 ──",
            f"  时间区间        : {self.equity_curve.index.min()} ~ {self.equity_curve.index.max()}",
            f"  交易日数        : {len(self.equity_curve)}",
            f"  初始资金        : {cfg.get('initial_capital', 0):,.2f}",
            f"  最终净值        : {self.equity_curve.iloc[-1]:.4f}",
            f"  最终资金        : {cfg.get('initial_capital', 0) * float(self.equity_curve.iloc[-1]):,.2f}",
            f"  再平衡频率      : 每 {cfg.get('rebalance_freq', 1)} 个交易日",
            f"  股票单边佣金    : {cfg.get('fee_rate', 0.0):.4%}",
            f"  ETF单边佣金     : {cfg.get('etf_fee_rate', cfg.get('fee_rate', 0.0)):.4%}",
            f"  单边滑点        : {cfg.get('slippage_bps_per_side', 0.0):.1f} bp",
            # 2026-12-12 删除：原来这里还展示 min_holdings/max_holdings/
            # weighting——核实过这三个值从未真正驱动过持仓数量或权重分配
            # 方式（真正决定买几只的是 final_score.top_k，权重分配永远是
            # rank_stock_weights 的 min(cap, 1/n)，没有"分配方式"这个开关），
            # 展示它们只会让人误以为这是生效的参数。
            f"  单股权重上限    : {cfg.get('max_weight_per_stock', '?')}",
            f"  Buffer 阈值     : {cfg.get('buffer_threshold', '?')}",
            "── 收益指标 ──",
            f"  累计收益        : {m.get('total_return', 0.0):>10.4%}",
            f"  年化收益        : {m.get('annualized_return', 0.0):>10.4%}",
            f"  年化波动率      : {m.get('annualized_vol', 0.0):>10.4%}",
            f"  夏普 (Rf=0)     : {m.get('sharpe', 0.0):>10.4f}",
            f"  索提诺 (Rf=0)   : {m.get('sortino', 0.0):>10.4f}",
            f"  卡玛 (年化/MDD) : {m.get('calmar', 0.0):>10.4f}",
            "── 风险指标 ──",
            f"  最大回撤        : {m.get('max_drawdown', 0.0):>10.4%}",
            f"  最长回撤天数    : {m.get('max_drawdown_duration', 0):>10d} 天",
            f"  下行波动率      : {m.get('downside_vol', 0.0):>10.4%}",
            f"  胜率            : {m.get('win_rate', 0.0):>10.4%}",
            f"  盈亏比 (avg)    : {m.get('profit_loss_ratio', 0.0):>10.4f}",
            f"  最大单日盈利    : {m.get('best_day', 0.0):>10.4%}",
            f"  最大单日亏损    : {m.get('worst_day', 0.0):>10.4%}",
            "── 换手与成本 ──",
            f"  调仓次数        : {m.get('rebalance_count', 0):>10d}",
            f"  平均换手率      : {m.get('avg_turnover', 0.0):>10.4%}",
            f"  最大换手率      : {m.get('max_turnover', 0.0):>10.4%}",
            f"  累计成本        : {m.get('total_cost', 0.0):>10.4%}",
            f"  扣费前累计收益  : {m.get('total_return_gross', 0.0):>10.4%}",
            "",
        ]
        return "\n".join(lines)

    def plot(
        self,
        output_path: Optional[str] = None,
        title: str = "策略回测净值曲线",
        show: bool = False,
    ) -> Optional[str]:
        """绘制收益曲线 + 回撤 + 换手率 + 日收益分布。

        Args:
            output_path: 保存路径；None 则自动生成 `backtest_<timestamp>.png`。
            title: 图表主标题。
            show: True 时调用 plt.show()（本地交互场景）。

        Returns:
            实际保存的文件路径。
        """
        try:
            import matplotlib
            matplotlib.use('Agg')
            import matplotlib.pyplot as plt
            import matplotlib.dates as mdates
        except ImportError:
            logger.error("matplotlib 未安装，无法绘图。pip install matplotlib")
            return None

        # 中文字体
        for font in ('Microsoft YaHei', 'SimHei', 'PingFang SC', 'DejaVu Sans'):
            try:
                plt.rcParams['font.sans-serif'] = [font]
                plt.rcParams['axes.unicode_minus'] = False
                break
            except Exception:
                continue

        try:
            dates = pd.to_datetime(self.equity_curve.index)
        except Exception:
            dates = self.equity_curve.index

        fig, axes = plt.subplots(4, 1, figsize=(14, 14), sharex=True,
                                 gridspec_kw={'height_ratios': [3, 1.5, 1, 1.2]})

        # 1) 净值曲线
        ax = axes[0]
        ax.plot(dates, self.equity_curve.values, color='#2e7d32', linewidth=1.8, label='策略净值')
        ax.axhline(1.0, color='gray', linestyle='--', linewidth=0.8, label='初始净值')
        ax.set_ylabel('净值')
        ax.set_title(title, fontsize=14, fontweight='bold')
        ax.grid(True, alpha=0.3)
        ax.legend(loc='upper right')
        m = self.metrics
        annotation = (
            f"累计 {m.get('total_return', 0):.2%}   "
            f"年化 {m.get('annualized_return', 0):.2%}   "
            f"夏普 {m.get('sharpe', 0):.2f}   "
            f"MDD {m.get('max_drawdown', 0):.2%}   "
            f"胜率 {m.get('win_rate', 0):.2%}"
        )
        ax.text(0.5, -0.18, annotation, transform=ax.transAxes,
                fontsize=10, horizontalalignment='center', verticalalignment='top',
                bbox=dict(boxstyle='round,pad=0.4', facecolor='#fffde7', alpha=0.9, edgecolor='gray'))

        # 2) 回撤
        ax = axes[1]
        if len(self.drawdown_curve) > 0:
            ax.fill_between(dates, self.drawdown_curve.values, 0, color='#c62828', alpha=0.35)
            ax.plot(dates, self.drawdown_curve.values, color='#c62828', linewidth=1.0)
        ax.set_ylabel('回撤')
        ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"{x:.0%}"))
        ax.grid(True, alpha=0.3)

        # 3) 换手率（bar）
        ax = axes[2]
        if len(self.turnover_series) > 0:
            ax.bar(dates, self.turnover_series.values, width=1.0, color='#1565c0', alpha=0.6, label='换手率')
        ax.set_ylabel('换手率')
        ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"{x:.0%}"))
        ax.grid(True, alpha=0.3)
        ax.legend(loc='upper right')

        # 4) 日收益分布（柱状）
        ax = axes[3]
        colors = ['#43a047' if r >= 0 else '#e53935' for r in self.daily_returns.values]
        ax.bar(dates, self.daily_returns.values, width=1.0, color=colors, alpha=0.7)
        ax.axhline(0, color='gray', linewidth=0.5)
        ax.set_ylabel('日收益')
        ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f"{x:.1%}"))
        ax.grid(True, alpha=0.3)
        ax.set_xlabel('日期')

        # x 轴时间格式
        try:
            for a in axes:
                a.xaxis.set_major_locator(mdates.AutoDateLocator())
                a.xaxis.set_major_formatter(mdates.DateFormatter('%Y-%m-%d'))
            fig.autofmt_xdate(rotation=30)
        except Exception:
            pass

        plt.tight_layout()

        if output_path is None:
            ts = datetime.now().strftime('%Y%m%d_%H%M%S')
            output_path = f"backtest_{ts}.png"
        fig.savefig(output_path, dpi=120, bbox_inches='tight')
        if show:
            plt.show()
        plt.close(fig)
        logger.info(f"📊 回测图表已保存: {output_path}")
        return output_path

    def export_csv(self, output_dir: str = '.') -> Dict[str, str]:
        """把净值、日收益、换手、成本、持仓快照、交易记录写到 CSV 目录里。"""
        from pathlib import Path
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime('%Y%m%d_%H%M%S')
        paths = {}
        df_main = pd.DataFrame({
            'date': self.equity_curve.index,
            'equity': self.equity_curve.values,
            'daily_return': self.daily_returns.values,
            'drawdown': self.drawdown_curve.values if len(self.drawdown_curve) else np.nan,
            'turnover': self.turnover_series.values if len(self.turnover_series) else 0.0,
            'cost': self.cost_series.values if len(self.cost_series) else 0.0,
        })
        p = out / f'backtest_curve_{ts}.csv'
        df_main.to_csv(p, index=False, encoding='utf-8-sig')
        paths['curve'] = str(p)
        if self.trades:
            p = out / f'backtest_trades_{ts}.csv'
            pd.DataFrame(self.trades).to_csv(p, index=False, encoding='utf-8-sig')
            paths['trades'] = str(p)
        if self.holdings_log:
            flat = []
            for snap in self.holdings_log:
                for h in snap.get('holdings', []):
                    row = {'trade_date': snap.get('trade_date')}
                    row.update(h)
                    flat.append(row)
            if flat:
                p = out / f'backtest_holdings_{ts}.csv'
                pd.DataFrame(flat).to_csv(p, index=False, encoding='utf-8-sig')
                paths['holdings'] = str(p)
        return paths


class Backtester:
    """日频再平衡回测器。"""

    def __init__(
        self,
        strategy_pipeline: Optional[StrategyPipeline] = None,
        fee_rate: Optional[float] = None,
        initial_capital: Optional[float] = None,
        signal_pipeline=None,
        etf_fee_rate: Optional[float] = None,
    ):
        if strategy_pipeline is not None:
            self.strategy = strategy_pipeline
            # 允许打分用 duck replay、执行为完整 StrategyPipeline
            self.signal_pipeline = (
                signal_pipeline if signal_pipeline is not None else strategy_pipeline
            )
        elif signal_pipeline is not None and hasattr(signal_pipeline, "execute_full_pipeline"):
            self.strategy = signal_pipeline
            self.signal_pipeline = signal_pipeline
        elif signal_pipeline is not None:
            # test duck: only scoring
            self.signal_pipeline = signal_pipeline
            self.strategy = StrategyPipeline(signals=signal_pipeline)
        else:
            p = StrategyPipeline()
            self.strategy = p
            self.signal_pipeline = p
        bt_cfg = (load_strategy_params() or {}).get("backtest") or {}
        # 2026-12-12：区分"调用方显式传了 fee_rate"和"用的是默认值"——
        # grid_search_real.py 这类敏感性测试脚本会显式传一个统一的 fee_rate
        # 去测试费率本身的影响，这种情况下 etf_fee_rate 不传就该跟着这同一个
        # 值走（旧行为：两者统一），不能被这里悄悄换成配置里的真实 ETF 费率，
        # 否则测的就不是同一件事了。只有调用方完全没传 fee_rate（真的只是
        # 想要"生产环境真实费率"）时，etf_fee_rate 才去读配置里独立的真实值。
        fee_rate_explicit = fee_rate is not None
        if fee_rate is None or initial_capital is None:
            fee_rate = fee_rate if fee_rate is not None else float(bt_cfg.get("fee_rate", 0.000085))
            initial_capital = (
                initial_capital
                if initial_capital is not None
                else float(bt_cfg.get("initial_capital", 1e7))
            )
        if etf_fee_rate is None:
            etf_fee_rate = fee_rate if fee_rate_explicit else float(bt_cfg.get("etf_fee_rate", fee_rate))
        self.fee_rate = fee_rate
        self.etf_fee_rate = etf_fee_rate
        self.stamp_tax = float(bt_cfg.get("stamp_tax", 0.0005))
        self.slippage_bps_per_side = float(bt_cfg.get("slippage_bps_per_side", 0.0))
        self.initial_capital = initial_capital
        tc0 = self.strategy._turnover_controller
        tc0.fee_rate = fee_rate
        tc0.etf_fee_rate = etf_fee_rate
        tc0.stamp_tax = self.stamp_tax
        tc0.slippage_bps_per_side = self.slippage_bps_per_side
        tc0.slippage_rate = self.slippage_bps_per_side / 10000.0
        logger.info(
            f"✅ Backtester 初始化完成: fee={fee_rate} etf_fee={etf_fee_rate} "
            f"stamp={self.stamp_tax} slippage_bps={self.slippage_bps_per_side} "
            f"init_capital={initial_capital}"
        )

    # ============================== 真实数据 / CLI ==============================

    @staticmethod
    def _default_rebalance_freq() -> int:
        """CLI > strategy_params.json backtest.rebalance_freq > 5。"""
        try:
            params = load_strategy_params()
            return int(params.get("backtest", {}).get("rebalance_freq", 5))
        except Exception:
            return 5

    @staticmethod
    def _resolve_rebalance_freq(
        cfg: Optional[Dict[str, Any]],
        *,
        market_grade: str = "green",
        default_freq: int = 5,
    ) -> int:
        """根据灯号决定下一次再平衡间隔（交易日）。"""
        if not cfg or not cfg.get("enabled"):
            return max(1, int(default_freq))

        base = int(cfg.get("default_freq", default_freq))
        by_grade = cfg.get("by_market_grade") or {}
        g_freq = int(by_grade.get(market_grade, by_grade.get("green", base)))
        freq = g_freq
        lo = int(cfg.get("min_freq", 3))
        hi = int(cfg.get("max_freq", 8))
        return max(lo, min(hi, freq))

    # 2026-12-12 删除：_compute_drawdown_scale / _compute_vol_scale 两个
    # 静态方法。核实过它们从未被回测主循环（run()/run_real_data()）调用过，
    # 只在单测里被直接调用验证——是一段孤立的、从未真正接入生产流程的遗留
    # 脚手架（形状刚好对应已删除的 weak_regime_protection.drawdown_throttle
    # 配置，但那个配置段本身也从未被任何真正的仓位决策代码读取）。随同
    # weak_regime_protection 一起清理，不是"接入了但关闭"。

    @staticmethod
    def _configure_cli_logging() -> None:
        from zstock.common.logging_setup import setup_logging

        setup_logging("backtester", console_fmt="%(message)s")
        logging.getLogger("zstock.data_management").setLevel(logging.INFO)
        logging.getLogger("zstock.factor_management").setLevel(logging.INFO)
        logging.getLogger("zstock.strategy_management").setLevel(logging.INFO)
        logging.getLogger("app").setLevel(logging.ERROR)

    @classmethod
    def build_arg_parser(cls) -> argparse.ArgumentParser:
        bt_cfg = (load_strategy_params() or {}).get("backtest") or {}
        parser = argparse.ArgumentParser(description="真实数据回测")
        parser.add_argument("--start", required=True, help="开始日期 YYYY-MM-DD")
        parser.add_argument("--end", required=True, help="结束日期 YYYY-MM-DD")
        parser.add_argument("--lookback", type=int, default=60, help="OHLCV 回看天数（普通模式）")
        parser.add_argument(
            "--capital",
            type=float,
            default=float(bt_cfg.get("initial_capital", 1e7)),
            help="初始资金（默认读 strategy_params.json backtest.initial_capital）",
        )
        parser.add_argument(
            "--fee",
            type=float,
            default=None,  # 不传时股票/ETF 各用配置里的费率；给默认值会盖掉 ETF 费率
            help="股票单边佣金率（默认读 strategy_params.json backtest.fee_rate）",
        )
        parser.add_argument(
            "--etf-fee",
            type=float,
            default=None,
            help="ETF 单边佣金率（默认读 strategy_params.json backtest.etf_fee_rate，"
            "不传则回落到 --fee 的值）",
        )
        parser.add_argument(
            "--rebalance",
            type=int,
            default=None,
            help="再平衡频率（天）；默认读 strategy_params.json backtest.rebalance_freq",
        )
        parser.add_argument("--precomputed", action="store_true", help="使用预计算因子（极速回测）")
        parser.add_argument("--params", default=None, help="策略参数 JSON，缺省用生产配置")
        parser.add_argument("--output", default="output", help="输出目录（相对 script/）")
        return parser

    async def run_real_data(
        self,
        start_date: str,
        end_date: str,
        *,
        lookback_days: int = 60,
        use_precomputed_factors: bool = False,
        rebalance_freq: Optional[int] = None,
        output_dir: Optional[str] = None,
        verbose: bool = True,
        strategy_config: Optional[Dict] = None,
        sectors: Optional[List[str]] = None,
        max_stocks: Optional[int] = None,
        save_outputs: bool = True,
        ohlcv_query_concurrency: Optional[int] = None,
        ohlcv_batch_size: Optional[int] = None,
    ) -> BacktestResult:
        """
        真实数据回测：从 PostgreSQL 加载 OHLCV，可选预计算因子，运行回测并保存图表/CSV。

        调用方需已 init_zstock_database()；run_cli() 会自动管理数据库生命周期。
        """
        from zstock.common.utils.common_utils import normalize_date
        from zstock.data_management.query_service import get_data_query_service

        rebalance_freq = rebalance_freq if rebalance_freq is not None else self._default_rebalance_freq()
        mode_label = "预计算极速" if use_precomputed_factors else "普通（实时因子）"

        if verbose:
            logger.info("=" * 70)
            logger.info(f"🚀 真实数据回测 [{mode_label}]")
            logger.info(f"   区间: {start_date} → {end_date}")
            logger.info(
                f"   资金: ¥{self.initial_capital:,.0f}  "
                f"股票佣金: {self.fee_rate:.4%}  ETF佣金: {self.etf_fee_rate:.4%}  "
                f"再平衡: 每{rebalance_freq}天"
            )
            logger.info("=" * 70)

        if use_precomputed_factors and self.signal_pipeline is None:
            self.signal_pipeline = StrategyPipeline()

        qs = get_data_query_service()

        if verbose:
            logger.info("📦 加载 OHLCV 数据...")

        all_stocks_docs, _ = await qs.get_all_stocks()
        info_by_code = {
            normalize_code(d["code"]): d for d in all_stocks_docs if d.get("code")
        }
        # 区间内真实有行情的代码 ∩ 主板非 ST，减轻「用今日股票池回测历史」的幸存者偏差
        traded_in_range: List[str] = []
        getter = getattr(qs, "get_traded_codes_between", None)
        if callable(getter):
            traded_in_range = await getter(start_date, end_date)
        start_norm = normalize_date(start_date)
        end_norm = normalize_date(end_date)

        def _alive_in_window(info: Dict[str, Any]) -> bool:
            if not info.get("is_mainboard"):
                return False
            listed = info.get("list_date")
            delisted = info.get("delist_date")
            try:
                if listed and normalize_date(str(listed)) > end_norm:
                    return False
            except (TypeError, ValueError):
                pass
            try:
                if delisted and normalize_date(str(delisted)) < start_norm:
                    return False
            except (TypeError, ValueError):
                pass
            return True

        # 不用今天的 ST 标记删历史行情。后来被 ST 的票若从样本里消失，会抬高回测。
        if traded_in_range:
            mainboard_codes = [
                c for c in traded_in_range if _alive_in_window(info_by_code.get(c, {}))
            ]
        else:
            mainboard_codes = [
                normalize_code(str(d["code"]))
                for d in all_stocks_docs
                if d.get("code") and _alive_in_window(d)
            ]
        if verbose:
            logger.info(f"   主板(区间有行情，含后来 ST): {len(mainboard_codes)} 只")

        # universe_mode 只影响信号漏斗；OHLCV 始终全主板（测评宇宙收窄在 test 侧）。
        # Book 账户还需要指数 / 行业 ETF / 债基日线，一并加载。
        book_codes = [str(c) for c in BOOK_OHLCV_CODES]
        codes_to_load = list(dict.fromkeys([*mainboard_codes, *book_codes]))

        ohlcv_data: Dict[str, pd.DataFrame] = {}
        chunk_size = 500
        import os

        cpu = os.cpu_count() or 4
        if ohlcv_batch_size is None:
            ohlcv_batch_size = int(os.environ.get("ZSTOCK_OHLCV_BATCH", "80"))
        if ohlcv_query_concurrency is None:
            ohlcv_query_concurrency = int(
                os.environ.get("ZSTOCK_OHLCV_CONCURRENCY", str(min(12, max(6, cpu))))
            )
        ohlcv_batch_size = max(10, int(ohlcv_batch_size))
        ohlcv_query_concurrency = max(1, int(ohlcv_query_concurrency))
        total_chunks = max(1, (len(codes_to_load) + chunk_size - 1) // chunk_size)
        failed_chunks = 0

        for ci, i in enumerate(range(0, len(codes_to_load), chunk_size), 1):
            chunk = codes_to_load[i : i + chunk_size]
            if verbose:
                logger.info(f"   OHLCV [{ci}/{total_chunks}] {len(chunk)} 只...")
            try:
                warm_days = max(int(lookback_days or 0), 250)
                load_start = (
                    datetime.strptime(start_norm, "%Y-%m-%d") - timedelta(days=warm_days)
                ).strftime("%Y-%m-%d")
                batch = await qs.get_ohlcv_batch(
                    chunk,
                    load_start,
                    end_date,
                    batch_size=ohlcv_batch_size,
                    query_concurrency=ohlcv_query_concurrency,
                )
                if batch:
                    for code, df in batch.items():
                        code_s = normalize_code(str(code))
                        if "trade_date" in df.columns:
                            df = df.copy()
                            df["trade_date"] = df["trade_date"].map(normalize_date)
                        ohlcv_data[code_s] = _slim_ohlcv_frame(df)
            except Exception as e:
                logger.error(f"   ⚠️ 批次 {ci} 加载失败（跳过）: {e}")
                failed_chunks += 1

        # 指数 / ETF / 债金要更长的预热：波动率分位与档位确认与实盘用同一窗口
        book_start = (
            datetime.strptime(start_norm, "%Y-%m-%d")
            - timedelta(days=BOOK_LOOKBACK_CALENDAR_DAYS)
        ).strftime("%Y-%m-%d")
        book_batch = await qs.get_ohlcv_batch(
            book_codes,
            book_start,
            end_date,
            batch_size=ohlcv_batch_size,
            query_concurrency=ohlcv_query_concurrency,
        )
        if not book_batch:
            logger.error("指数/ETF 长历史加载为空，波动率刹车的预热不足")
        for code, df in (book_batch or {}).items():
            if df is None or df.empty:
                continue
            if "trade_date" in df.columns:
                df = df.copy()
                df["trade_date"] = df["trade_date"].map(normalize_date)
            ohlcv_data[normalize_code(str(code))] = _slim_ohlcv_frame(df)

        if verbose:
            logger.info(
                f"✅ OHLCV 加载完成: {len(ohlcv_data)} 只 "
                f"(失败批次: {failed_chunks}/{total_chunks})"
            )

        if not ohlcv_data:
            raise RuntimeError("无 OHLCV 数据，无法回测")

        self._ohlcv_full = ohlcv_data
        ohlcv_provider = make_ohlcv_provider_from_dict(ohlcv_data)

        if verbose:
            logger.info("🚀 回测开始...")

        try:
            result = await self.run(
                start_date=start_date,
                end_date=end_date,
                ohlcv_provider=ohlcv_provider,
                rebalance_freq=rebalance_freq,
                strategy_config=strategy_config,
                sectors=sectors,
                max_stocks=max_stocks,
                verbose=verbose,
                use_precomputed_factors=use_precomputed_factors,
            )
        finally:
            try:
                import gc

                gc.collect()
            except Exception:
                pass

        if save_outputs and output_dir is not None:
            out = Path(__file__).resolve().parent / output_dir
            out.mkdir(parents=True, exist_ok=True)
            mode_tag = "precomputed" if use_precomputed_factors else "realtime"
            chart_path = result.plot(
                output_path=str(out / f"backtest_{mode_tag}.png"),
                title=f"真实数据回测 [{mode_label}] {start_date}~{end_date}",
            )
            csv_paths = result.export_csv(str(out))
            if verbose:
                logger.info(f"📊 图表已保存: {chart_path}")
                logger.info(f"📁 CSV 已导出: {csv_paths}")

        return result

    @classmethod
    async def run_cli(cls, argv: Optional[List[str]] = None) -> int:
        """CLI 入口：解析参数、初始化数据库、运行真实数据回测。"""
        cls._configure_cli_logging()
        args = cls.build_arg_parser().parse_args(argv)

        rebalance_freq = args.rebalance if args.rebalance is not None else cls._default_rebalance_freq()

        try:
            from zstock.common.utils.db_utils import init_zstock_database, close_zstock_database

            await init_zstock_database()
        except Exception as e:
            logger.error(f"❌ 数据库初始化失败: {e}")
            return 1

        try:
            bt = cls(
                strategy_pipeline=StrategyPipeline(config_path=args.params) if args.params else None,
                fee_rate=args.fee,
                etf_fee_rate=getattr(args, "etf_fee", None),
                initial_capital=args.capital,
            )
            result = await bt.run_real_data(
                start_date=args.start,
                end_date=args.end,
                lookback_days=args.lookback,
                use_precomputed_factors=args.precomputed,
                rebalance_freq=rebalance_freq,
                output_dir=args.output,
                verbose=True,
            )
            print(result.summary())
            return 0
        except Exception as e:
            logger.error(f"❌ 回测失败: {e}")
            import traceback

            traceback.print_exc()
            return 1
        finally:
            try:
                from zstock.common.utils.db_utils import close_zstock_database

                await close_zstock_database()
            except Exception:
                pass

    async def run(
        self,
        start_date: str,
        end_date: str,
        ohlcv_provider: Callable[[str], Dict[str, pd.DataFrame]],
        signal_provider: Optional[Callable[[str], Dict[str, Any]]] = None,
        rebalance_freq: int = 1,
        strategy_config: Optional[Dict] = None,
        sectors: Optional[List[str]] = None,
        max_stocks: Optional[int] = None,
        verbose: bool = True,
        use_precomputed_factors: bool = False,
    ) -> BacktestResult:
        """
        Args:
            start_date / end_date: 'YYYY-MM-DD' 闭区间。
            ohlcv_provider: 同步函数，输入交易日 'YYYY-MM-DD'，返回
                {code: DataFrame(trade_date, open, close, ...)}。
                只需要覆盖 [start_date - lookback, end_date+1] 区间。
            signal_provider: 可选；同步函数，给定交易日返回 prebuilt_data
                直接喂进信号计算（离线/确定性回测用）。None 时走
                StrategyPipeline 默认的真实数据拉取。
            rebalance_freq: 每隔几个交易日再平衡一次（1=日频）。
            strategy_config: 透传给 StrategyPipeline 的 config。
            sectors / max_stocks: 透传。
            verbose: True 时每个交易日都打印日志。
            use_precomputed_factors: True 时用 signal_pipeline.score_signals 读预计算因子。

        Returns:
            BacktestResult
        """
        trade_dates = self._resolve_trade_dates(start_date, end_date)
        if not trade_dates:
            raise ValueError(f"start_date={start_date} ~ end_date={end_date} 无可用交易日")

        tc = getattr(self.strategy, "_turnover_controller", None)
        if tc is not None and hasattr(tc, "set_trading_calendar"):
            tc.set_trading_calendar(trade_dates)
        if tc is not None:
            tc.fee_rate = self.fee_rate
            tc.etf_fee_rate = float(getattr(self, "etf_fee_rate", self.fee_rate))
            tc.stamp_tax = float(getattr(self, "stamp_tax", getattr(tc, "stamp_tax", 0.0005)))
            slip_bps = float(getattr(self, "slippage_bps_per_side", getattr(tc, "slippage_bps_per_side", 0.0)))
            tc.slippage_bps_per_side = slip_bps
            tc.slippage_rate = slip_bps / 10000.0

        # 显式 strategy_config 时同步进 pipeline，避免信号读 A、执行读 B
        if strategy_config:
            seen: set[int] = set()
            for pipe in (self.signal_pipeline, self.strategy):
                if pipe is None or id(pipe) in seen:
                    continue
                seen.add(id(pipe))
                apply = getattr(pipe, "_apply_config_override", None)
                if callable(apply):
                    apply(strategy_config)
        # 与 strategy 实例同源：未显式传入时用 pipeline.config 派生
        pipe_params = getattr(self.strategy, "config", None) or None
        cfg_runtime = load_runtime_config(strategy_config, base_params=pipe_params)
        # 2026-12-12：单股权重上限直接读 portfolio 段（SSOT 本身），不再经过
        # 已删除的 portfolio_optimization 派生段——那个派生段唯一真实有效
        # 的键也是从这里抄过去的，派生两份容易让人以为可以从
        # portfolio_optimization 单独覆盖，实际上不能。
        portfolio_cfg = (cfg_runtime.get('portfolio') or {})
        tov_cfg = (cfg_runtime.get('turnover_control') or {})
        _adaptive_banner = bool((cfg_runtime.get("adaptive_rebalance") or {}).get("enabled"))
        if verbose:
            logger.info("=" * 70)
            logger.info("🚀 回测启动")
            logger.info("=" * 70)
            logger.info(f"  区间        : {start_date} ~ {end_date}   ({len(trade_dates)} 个交易日)")
            logger.info(f"  初始资金    : {self.initial_capital:,.2f}")
            logger.info(f"  再平衡频率  : 每 {rebalance_freq} 个交易日"
                        + (" (自适应)" if _adaptive_banner else ""))
            logger.info(f"  股票单边佣金: {self.fee_rate:.4%}")
            logger.info(f"  ETF单边佣金 : {self.etf_fee_rate:.4%}")
            logger.info(f"  单边滑点    : {self.slippage_bps_per_side:.1f} bp")
            logger.info(f"  单股权重上限: {portfolio_cfg.get('max_weight_per_stock', '?')}")
            logger.info(f"  Buffer 阈值 : {tov_cfg.get('buffer_threshold', 0.15)}")
            logger.info(f"  板块限定    : {sectors or '全市场'}")
            logger.info(f"  最大股票数  : {max_stocks or '不限'}")
            logger.info("=" * 70)

        equity = self.initial_capital
        last_holdings: Optional[pd.DataFrame] = None
        last_prices: Dict[str, float] = {}

        equity_records: List[float] = []
        return_records: List[float] = []
        gross_return_records: List[float] = []
        holdings_log: List[Dict[str, Any]] = []
        trades: List[Dict[str, Any]] = []
        turnover_records: List[float] = []
        cost_records: List[float] = []
        exit_cfg = cfg_runtime.get("exit_rules") or {}
        # 2026-12-12：risk_management 段已删除——它的 hard_stop_loss_pct
        # 只是 exit_rules 里同名键的重复拷贝，且 exit_rules 里那份
        # build_runtime_config 永远会填上默认值，这个兜底从未真正生效过。
        hard_stop_pct = float(exit_cfg.get("hard_stop_loss_pct", -0.08))
        hard_stops_enabled = bool(exit_cfg.get("hard_stop_enabled", True))

        adaptive_cfg = cfg_runtime.get("adaptive_rebalance") or {}
        use_adaptive = bool(adaptive_cfg.get("enabled"))
        target_freq = rebalance_freq
        days_since_rebalance = rebalance_freq  # 首个交易日触发再平衡
        refresh_satellites = True
        last_industry: Optional[Dict[str, float]] = None
        last_low_vol: Optional[Dict[str, float]] = None
        last_market_grade = "green"
        book_cfg = cfg_runtime.get("book_regime") or {}
        book_on = bool(book_cfg.get("enabled", False))
        book_band = float(book_cfg.get("rebalance_band", 0.03))
        book_min_util = float(book_cfg.get("min_utilization", 0.90))
        book_bond = str(book_cfg.get("bond_code") or "511260")
        # 2026-12-10：行业ETF + 黄金 + 银行统一用 etf_hard_stop_pct（固定 -6%，
        # 和股票的 -8% 分开）；国债/政金债不设止损。此前这里的 industry_stop_pct
        # 在 book_on=True（生产默认）时被强制清 0，导致行业ETF 反而落回股票的
        # -8%（_apply_hard_stops 的默认分支），不是"没有止损"；GOLD/BANK/债券
        # 当时压根不在 industry_codes 里，同样落回股票的 -8%——都是确认过的
        # bug，不是设计意图，这次一并修正。
        from zstock.common.book_codes import BANK, BOND, BOND_FALLBACK, BOND30, GOLD, POLICY

        etf_hard_stop_enabled = bool(book_cfg.get("etf_hard_stop_enabled", True))
        etf_stop_pct = (
            float(book_cfg.get("etf_hard_stop_pct", -0.06) or 0.0)
            if etf_hard_stop_enabled
            else 0.0
        )
        etf_codes = {
            normalize_code(str(c))
            for c in (book_cfg.get("industry_etfs") or [])
        } | {normalize_code(GOLD), normalize_code(BANK)}
        # 2026-12-26：黄金单独用 gold_hard_stop_pct，与 pipeline 的 _gold_hard_stop_pct
        # 对齐（历史上回测把 GOLD 并入 etf_codes、共用 etf_hard_stop_pct）。默认两值都是
        # -0.06，默认口径结果不变；只有把行业 ETF 阈值调得与黄金不同时才分道。
        gold_stop_pct = (
            float(book_cfg.get("gold_hard_stop_pct", etf_stop_pct) or 0.0)
            if etf_hard_stop_enabled
            else 0.0
        )
        gold_codes = {normalize_code(GOLD)}
        bond_codes = {
            normalize_code(c) for c in (BOND, BOND_FALLBACK, BOND30, POLICY)
        }
        index_rows: List[dict] = []
        asset_hist: Dict[str, List[float]] = {}
        prev_book_state: Optional[str] = None
        # 2026-12-12 删除：stock_sleeve_lock（单日跌幅版）/
        # stock_sleeve_drawdown_lock（多日回撤版）这两套"按股票 sleeve 自己
        # 的盈亏历史锁仓"的机制，连同 self.strategy._sleeve_locked 状态。
        # 两个配置键当前都不在 strategy_params.json 里，锁仓代码此前已经是
        # 死代码；backtester.py 自己的注释记录过验证结果更差（2026全年：不锁
        # 年化9.40%/回撤-10.91%，锁着年化4.34%/回撤-13.46%），且多日回撤版
        # 有已知设计缺陷（锁仓后权重清零，用来判断解锁的 sleeve 净值因此永远
        # 冻结，只能死等灯色变化才能解锁）。随账户净值回撤刹车 drawdown_brake
        # 一起删除，是同一类"看账户/sleeve自己盈亏历史做判断"的逻辑。

        self._warmup_book_history(index_rows, asset_hist, trade_dates[0])

        # 2026-12-11 新增：这是回测的核心逐日循环（单次"策略回测"任务、
        # overnight_backtest.py 里每一年/半年/季度的全量回测都走这里），之前
        # 一天都不检查 任务上下文的终止标记——跑一整年要穿过
        # 两三百个交易日，之前点"终止"只能等它自己跑完才会停。和
        # sync_ohlcv.py/precompute_factors.py 同一个模式：延迟 import，
        # 离线跑（没有 web 进程）时 ImportError 直接放行。
        def _abort_checkpoint() -> None:
            try:
                from zstock.common.job_context import check_job_aborted

                check_job_aborted()
            except ImportError:
                return

        for i, td in enumerate(trade_dates):
            _abort_checkpoint()
            self.strategy._hard_stop_block = set()
            day_ohlcv = ohlcv_provider(td) or {}
            nav_for_book = equity

            # === 第一步：用昨日持仓定价；新仓按开盘成交并写入 entry_price ===
            day_return = 0.0
            stocks_priced = 0
            day_cost = 0.0
            day_turnover = 0.0
            name_rets: Dict[str, float] = {}
            equity_at_open = equity
            # 三 sleeve 当日贡献，纯诊断字段（见 _apply_hard_stops 的 sleeve_returns），
            # 写进 trades_log 供回测后按 sleeve 归因，不参与任何仓位/交易决策。
            day_sleeve_returns: Dict[str, float] = {
                "stock": 0.0, "industry_etf": 0.0, "low_vol_or_bond_or_gold": 0.0,
            }
            # 2026-12-12 新增：同一套诊断，拆的是换手和成本（止损腿 +
            # 调仓腿两段相加），不是收益——供分腿记账算每个 sleeve 自己的
            # 成本占比，同样不参与任何仓位/交易决策。
            day_sleeve_turnover: Dict[str, float] = {
                "stock": 0.0, "industry_etf": 0.0, "low_vol_or_bond_or_gold": 0.0,
            }
            day_sleeve_cost: Dict[str, float] = {
                "stock": 0.0, "industry_etf": 0.0, "low_vol_or_bond_or_gold": 0.0,
            }
            if last_holdings is not None and not last_holdings.empty:
                last_holdings, name_rets, bases, last_prices, stocks_priced = (
                    self._mark_to_market_and_fill_entries(
                        last_holdings, last_prices, day_ohlcv, td
                    )
                )
                open_sell_returns = dict(
                    last_holdings.attrs.get("open_sell_returns") or {}
                )
                before_codes = {
                    normalize_code(str(code)) for code in last_holdings["code"].tolist()
                }
                (
                    last_holdings,
                    day_return,
                    stop_turnover,
                    stop_cost,
                    last_prices,
                    day_sleeve_returns,
                    day_stop_breakdown,
                ) = self._apply_hard_stops(
                    last_holdings,
                    last_prices,
                    name_rets,
                    bases,
                    day_ohlcv,
                    td,
                    hard_stop_pct,
                    etf_stop_pct=etf_stop_pct,
                    etf_codes=etf_codes,
                    gold_stop_pct=gold_stop_pct,
                    gold_codes=gold_codes,
                    bond_codes=bond_codes,
                    enabled=hard_stops_enabled,
                )
                # 开盘卖出的部分已经离开持仓，但隔夜涨跌仍属于当天收益
                for code, contrib in open_sell_returns.items():
                    day_return += contrib
                    day_sleeve_returns[sleeve_of(code)] += contrib
                after_codes = set()
                if last_holdings is not None and not last_holdings.empty and "code" in last_holdings.columns:
                    after_codes = {
                        normalize_code(str(code))
                        for code in last_holdings["code"].tolist()
                    }
                self.strategy.note_hard_stop_sells(
                    code for code in before_codes - after_codes if is_stock(code)
                )
                if stop_cost > 0:
                    day_cost += stop_cost
                    day_turnover += stop_turnover
                # 2026-12-12 新增：分腿记账——止损换手/成本按 sleeve 累加到当天
                # 的 sleeve_turnover/sleeve_cost（下面调仓阶段还会再累加一次
                # estimate_trading_costs 的 sleeve_breakdown），两段相加才是
                # 这一天每个 sleeve 真正承担的换手和成本。
                for sl in ("stock", "industry_etf", "low_vol_or_bond_or_gold"):
                    day_sleeve_turnover[sl] += day_stop_breakdown["turnover"][sl]
                    day_sleeve_cost[sl] += day_stop_breakdown["cost"][sl]

            equity = equity * (1.0 + day_return)
            if day_cost > 0:
                equity *= 1.0 - day_cost

            prev_td = trade_dates[i - 1] if i > 0 else None
            if last_holdings is not None and not last_holdings.empty:
                last_holdings = self._drift_weights(last_holdings, name_rets, day_return)

            # === 第二步：决定今天要不要再平衡 ===
            if use_adaptive:
                do_rebalance = days_since_rebalance >= target_freq
            else:
                do_rebalance = (i % rebalance_freq == 0)
            rebalance_status = '-'
            n_holdings_today = len(last_holdings) if last_holdings is not None else 0
            decision = None
            # 信号在 T 日收盘后生成：灯色和波动率刹车都用含 T 日收盘的历史，
            # 与 live_target.write_shadow_snapshot（include_trade_date=True）一致。
            _append_book_bars(index_rows, asset_hist, day_ohlcv)
            if book_on:
                index_closes = [float(row["close"]) for row in index_rows]
                held_codes: List[str] = []
                if last_holdings is not None and not last_holdings.empty and "code" in last_holdings.columns:
                    held_codes = [str(code) for code in last_holdings["code"].tolist()]
                decision = await self.strategy.note_market_day(
                    td,
                    index_closes=index_closes,
                    asset_closes=asset_hist,
                    held=held_codes,
                    nav=nav_for_book,
                )
                light_state = _state_for_grade(decision.grade)
                state_changed = light_state != prev_book_state
                prev_book_state = light_state
                every = int(book_cfg.get("rebalance_every_days") or 0)
                # 2026-12-14 修复：book_should_rebalance 在 every<=0 时恒返回
                # True（"没有固定周期就每天调"），这里无条件调用它会把上面
                # 按 adaptive_rebalance / rebalance_freq 算出来的 do_rebalance
                # 整个覆盖掉——配置里 rebalance_every_days=0，于是 book_on 时
                # 每天都全量调仓，adaptive 的 min_freq=10、网格里的换仓频率
                # 维度全部失效，不同取值跑出完全相同的曲线。
                # 正确语义：配了固定周期才用周期（灯变仍强制调）；没配就沿用
                # 上面的自适应/固定频率结论。
                if every > 0:
                    do_rebalance = book_should_rebalance(i, every, state_changed)
                else:
                    do_rebalance = bool(state_changed or do_rebalance)
                refresh_satellites = True

            if do_rebalance:
                precomputed_signals = None
                if use_precomputed_factors and self.signal_pipeline:
                    # ── 快速路径：从 PostgreSQL 读预计算信号 ──
                    # 缺日（节假日/未预计算）跳过再平衡，继续持有，不中断整段回测
                    try:
                        precomputed_signals = await self.signal_pipeline.score_signals(td)
                    except ValueError as e:
                        logger.error(f"⚠️ {td} 无预计算因子，跳过再平衡: {e}")
                        summary = {
                            "status": "skip_no_factors",
                            "error": str(e),
                        }
                    else:
                        extra = self._pipeline_market_kwargs(td, prev_td, last_holdings)
                        if book_on:
                            extra = {
                                **extra,
                                "index_bars": list(index_rows),
                                "index_closes": [
                                    float(r["close"]) for r in index_rows
                                ],
                                "asset_closes": dict(asset_hist),
                            }
                        if book_on and decision is not None:
                            extra = {**extra, "book_decision": decision}
                        if book_on:
                            extra["respect_book_rebalance_band"] = True
                            if (
                                not refresh_satellites
                                and last_industry is not None
                                and last_low_vol is not None
                            ):
                                extra["industry_weights"] = last_industry
                                extra["low_vol_weights"] = last_low_vol
                        summary = await self.strategy.execute_full_pipeline(
                            trade_date=td,
                            current_positions=last_holdings,
                            total_capital=equity,
                            config=cfg_runtime,
                            precomputed_signals=precomputed_signals,
                            **extra,
                        )
                else:
                    # ── 原有路径：实时计算 ──
                    prebuilt = signal_provider(td) if signal_provider else None
                    try:
                        extra = self._pipeline_market_kwargs(td, prev_td, last_holdings)
                        if book_on:
                            extra = {
                                **extra,
                                "index_bars": list(index_rows),
                                "index_closes": [
                                    float(r["close"]) for r in index_rows
                                ],
                                "asset_closes": dict(asset_hist),
                            }
                            if decision is not None:
                                extra["book_decision"] = decision
                            extra["respect_book_rebalance_band"] = True
                            if (
                                not refresh_satellites
                                and last_industry is not None
                                and last_low_vol is not None
                            ):
                                extra["industry_weights"] = last_industry
                                extra["low_vol_weights"] = last_low_vol
                        summary = await self.strategy.execute_full_pipeline(
                            trade_date=td,
                            current_positions=last_holdings,
                            total_capital=equity,
                            config=cfg_runtime,
                            sectors=sectors,
                            max_stocks=max_stocks,
                            prebuilt_data=prebuilt,
                            **extra,
                        )
                    except Exception as e:
                        logger.error(f"{td} strategy pipeline 失败: {e}")
                        summary = {'status': 'failed', 'error': str(e)}

                rebalance_status = summary.get('status', 'failed')
                market_grade = summary.get('market_grade') or (
                    extract_market_grade(precomputed_signals)
                    if precomputed_signals is not None
                    else "unknown"
                )
                last_market_grade = market_grade if market_grade != "unknown" else last_market_grade
                if use_adaptive:
                    target_freq = self._resolve_rebalance_freq(
                        adaptive_cfg,
                        market_grade=last_market_grade,
                        default_freq=rebalance_freq,
                    )
                if refresh_satellites and rebalance_status == "success":
                    cached = (summary.get("results") or {}) if isinstance(summary, dict) else {}
                    if cached.get("industry_weights") is not None:
                        last_industry = cached.get("industry_weights")
                    if cached.get("low_vol_weights") is not None:
                        last_low_vol = cached.get("low_vol_weights")
                    days_since_rebalance = 0
                elif book_on:
                    days_since_rebalance += 1

                # 2026-12-12 删除：这里原来有一个 `if rebalance_status ==
                # "no_signals":` 分支（bad_streak 计数 + flat_after_bad_days
                # 清仓），核实过"no_signals"这个状态值在整个代码库里从未被
                # 真正赋值过——book_result()（market_book.py）无条件返回
                # "status": "success"，不管股票候选是不是空的、是不是红灯，
                # 这个分支在数学上永远不可能触发。而且就算触发，传入
                # _handle_no_signal_exit 的 last_holdings 是合并后的完整
                # 账本（股票+ETF+低波都在一起），会把本不该动的防御仓位也
                # 一起清空，是真实的设计缺陷。两个问题加在一起，整套机制
                # （bad_streak/flat_after_bad_days/no_signal_action/
                # no_signal_reduce_scale，连同 exit_rules 里对应的三个 JSON
                # 键）已删除，不是"降低优先级"，是删掉死代码。
                if rebalance_status == 'success':
                    new_holdings = summary['results']['final_holdings'].copy() if 'final_holdings' in summary['results'] else pd.DataFrame()
                    # 卖出在 T+1 开盘成交，T 日买入的份额届时已可卖，不再锁仓
                    costs = self.strategy._turnover_controller.estimate_trading_costs(
                        current_holdings=last_holdings,
                        new_holdings=new_holdings,
                        total_capital=equity,
                    )
                    reb_turnover = float(costs.get('turnover', 0.0))
                    reb_cost = float(costs.get('cost_pct', 0.0))
                    day_turnover += reb_turnover
                    day_cost += reb_cost
                    # 调仓腿的 sleeve 拆分，和上面止损腿的拆分（day_stop_breakdown）
                    # 两段相加才是当天每个 sleeve 的完整换手/成本。
                    reb_breakdown = costs.get('sleeve_breakdown') or {}
                    for sl in ("stock", "industry_etf", "low_vol_or_bond_or_gold"):
                        part = reb_breakdown.get(sl) or {}
                        day_sleeve_turnover[sl] += float(part.get("turnover", 0.0) or 0.0)
                        day_sleeve_cost[sl] += float(part.get("cost_pct", 0.0) or 0.0)
                    equity *= (1.0 - reb_cost)

                    new_holdings = self._attach_entry_meta(
                        new_holdings, last_holdings, last_prices, day_ohlcv, td
                    )

                    risk_info = summary['results'].get('risk_check', {}) or {}
                    trades.append({
                        'trade_date': td,
                        'turnover': day_turnover,
                        'cost_pct': day_cost,
                        'cost_amount': costs.get('cost_amount', 0.0),
                        'n_holdings': len(new_holdings),
                        'top_holding': new_holdings.iloc[0]['code'] if not new_holdings.empty else None,
                        'top_weight': float(new_holdings.iloc[0]['weight']) if not new_holdings.empty else 0.0,
                        'risk_status': risk_info.get('status', '-'),
                        'risk_issues': '; '.join(risk_info.get('issues', [])) if risk_info.get('issues') else '',
                        'position_scale': summary.get('statistics', {}).get('position_scale', 1.0),
                        'book_state': summary.get('book_state') or (decision.state if decision is not None else ''),
                        'market_grade': summary.get('market_grade') or '',
                        'stock_day_ret': day_sleeve_returns["stock"],
                        'etf_day_ret': day_sleeve_returns["industry_etf"],
                        'lowvol_day_ret': day_sleeve_returns["low_vol_or_bond_or_gold"],
                        'stock_turnover': day_sleeve_turnover["stock"],
                        'etf_turnover': day_sleeve_turnover["industry_etf"],
                        'lowvol_turnover': day_sleeve_turnover["low_vol_or_bond_or_gold"],
                        'stock_cost_pct': day_sleeve_cost["stock"],
                        'etf_cost_pct': day_sleeve_cost["industry_etf"],
                        'lowvol_cost_pct': day_sleeve_cost["low_vol_or_bond_or_gold"],
                    })
                    holdings_log.append({
                        'trade_date': td,
                        'n_holdings': len(new_holdings),
                        'turnover': day_turnover,
                        'cost_pct': day_cost,
                        'holdings': new_holdings.to_dict(orient='records') if not new_holdings.empty else [],
                    })
                    # 成功路径：空仓也提交（主动清仓），不再保留旧仓
                    last_holdings, last_prices = self._commit_holdings(
                        new_holdings, last_prices, day_ohlcv, td,
                        previous=last_holdings,
                    )
                    n_holdings_today = len(new_holdings)
                elif rebalance_status == "skip_no_factors":
                    # 数据缺失不计入坏环境连击
                    if verbose:
                        logger.info(f"  ⚠️ {td} 跳过再平衡 (status={rebalance_status})")
                elif verbose:
                    logger.info(f"  ⚠️ {td} 再平衡未产出信号 (status={rebalance_status})")
            else:
                if use_adaptive:
                    days_since_rebalance += 1
                if book_on:
                    top_code = None
                    top_w = 0.0
                    held_rows: List[Dict[str, Any]] = []
                    if last_holdings is not None and not last_holdings.empty:
                        held_rows = last_holdings.to_dict(orient="records")
                        best = max(held_rows, key=lambda row: float(row.get("weight") or 0.0))
                        top_code = best.get("code")
                        top_w = float(best.get("weight") or 0.0)
                    grade_txt = str(decision.grade) if decision is not None else last_market_grade
                    trades.append({
                        "trade_date": td,
                        "turnover": day_turnover,
                        "cost_pct": day_cost,
                        "cost_amount": 0.0,
                        "n_holdings": n_holdings_today,
                        "top_holding": top_code,
                        "top_weight": top_w,
                        "risk_status": "hold",
                        "risk_issues": "",
                        "position_scale": 1.0,
                        "book_state": decision.state if decision is not None else "",
                        "market_grade": grade_txt,
                        "stock_day_ret": day_sleeve_returns["stock"],
                        "etf_day_ret": day_sleeve_returns["industry_etf"],
                        "lowvol_day_ret": day_sleeve_returns["low_vol_or_bond_or_gold"],
                        "stock_turnover": day_sleeve_turnover["stock"],
                        "etf_turnover": day_sleeve_turnover["industry_etf"],
                        "lowvol_turnover": day_sleeve_turnover["low_vol_or_bond_or_gold"],
                        "stock_cost_pct": day_sleeve_cost["stock"],
                        "etf_cost_pct": day_sleeve_cost["industry_etf"],
                        "lowvol_cost_pct": day_sleeve_cost["low_vol_or_bond_or_gold"],
                    })
                    holdings_log.append({
                        "trade_date": td,
                        "n_holdings": n_holdings_today,
                        "turnover": day_turnover,
                        "cost_pct": day_cost,
                        "holdings": held_rows,
                    })

            # 空仓也 park：主动清仓后补国债，避免现金闲置
            if book_on and last_holdings is not None:
                parked = park_treasury(last_holdings, book_bond)
                if abs(float(parked["weight"].sum()) - float(last_holdings["weight"].sum())) > 1e-8:
                    fill_costs = self.strategy._turnover_controller.estimate_trading_costs(
                        current_holdings=last_holdings,
                        new_holdings=parked,
                        total_capital=equity,
                    )
                    fill_cost = float(fill_costs.get("cost_pct", 0.0))
                    equity *= 1.0 - fill_cost
                    day_cost += fill_cost
                    day_turnover += float(fill_costs.get("turnover", 0.0))
                    last_holdings = parked

            equity_records.append(equity)
            net_return = (
                equity / equity_at_open - 1.0 if equity_at_open > 0 else day_return
            )
            return_records.append(net_return)
            gross_return_records.append(day_return)
            turnover_records.append(day_turnover)
            cost_records.append(day_cost)

            if verbose:
                tag = "🔁" if do_rebalance else "  "
                msg = (
                    f"{tag} {td} | 净值 {equity / self.initial_capital:8.4f} | "
                    f"日收益 {net_return:+7.3%} | 毛收益 {day_return:+7.3%} | "
                    f"持仓 {n_holdings_today:3d} | 换手 {day_turnover:6.2%} | "
                    f"成本 {day_cost:6.3%}"
                )
                if do_rebalance and rebalance_status == 'success':
                    msg += f" | 再平衡✓"
                elif do_rebalance:
                    msg += f" | 再平衡✗({rebalance_status})"
                logger.info(msg)

        equity_curve = pd.Series(equity_records, index=trade_dates, name='equity') / self.initial_capital
        daily_returns = pd.Series(return_records, index=trade_dates, name='daily_return')
        gross_returns = pd.Series(gross_return_records, index=trade_dates, name='gross_return')
        turnover_series = pd.Series(turnover_records, index=trade_dates, name='turnover')
        cost_series = pd.Series(cost_records, index=trade_dates, name='cost')
        drawdown_curve = equity_curve / equity_curve.cummax() - 1.0

        metrics = self._compute_metrics(
            equity_curve, daily_returns, gross_returns,
            turnover_records, cost_records,
            sum(1 for value in turnover_records if value > 1e-6), drawdown_curve,
        )
        config_snapshot = {
            'initial_capital': self.initial_capital,
            'fee_rate': self.fee_rate,
            'etf_fee_rate': self.etf_fee_rate,
            'rebalance_freq': rebalance_freq,
            'adaptive_rebalance': use_adaptive,
            'max_weight_per_stock': portfolio_cfg.get('max_weight_per_stock'),
            'buffer_threshold': tov_cfg.get('buffer_threshold', 0.15),
            'slippage_bps_per_side': self.slippage_bps_per_side,
            'sectors': sectors,
            'max_stocks': max_stocks,
            'start_date': start_date,
            'end_date': end_date,
        }
        result = BacktestResult(
            equity_curve=equity_curve,
            daily_returns=daily_returns,
            drawdown_curve=drawdown_curve,
            turnover_series=turnover_series,
            cost_series=cost_series,
            holdings_log=holdings_log,
            trades=trades,
            metrics=metrics,
            config_snapshot=config_snapshot,
        )
        if verbose:
            logger.info(result.summary())
        return result

    # ============================== 工具 ==============================

    @staticmethod
    def _buy_code_set(
        signals_df: Optional[pd.DataFrame], max_holdings: int
    ) -> set:
        if signals_df is None or signals_df.empty or "code" not in signals_df.columns:
            return set()
        df = signals_df
        if "signal_type" in df.columns:
            buy = df[df["signal_type"] == "buy"]
            if not buy.empty:
                return set(buy["code"].astype(str))
        if "rank" in df.columns:
            df = df.sort_values("rank", ascending=True)
        return set(df.head(max_holdings)["code"].astype(str))

    @staticmethod
    def _drop_out_of_candidates(
        holdings: Optional[pd.DataFrame],
        force_out: set,
        *,
        book_on: bool,
    ) -> pd.DataFrame:
        """截面回测才按股票候选名单剔除。三策略账户的目标仓不再改。"""
        if (
            book_on
            or not force_out
            or holdings is None
            or holdings.empty
            or "code" not in holdings.columns
        ):
            return holdings if holdings is not None else pd.DataFrame()
        return holdings[~holdings["code"].isin(force_out)].copy()

    @staticmethod
    def _update_out_of_list_days(
        state: Dict[str, int],
        holdings: Optional[pd.DataFrame],
        buy_codes: set,
    ) -> Dict[str, int]:
        if holdings is None or holdings.empty:
            return {}
        held = set(holdings["code"].astype(str))
        new_state: Dict[str, int] = {}
        for code in held:
            if code in buy_codes:
                new_state[code] = 0
            else:
                new_state[code] = int(state.get(code, 0)) + 1
        return new_state

    # 2026-12-12 删除：_handle_no_signal_exit（无信号日减仓/清仓处理）——
    # 调用它的唯一分支 `if rebalance_status == "no_signals":` 已经在 run()
    # 里删除（确认过"no_signals"这个状态值从未被真正产生过，是永远不可能
    # 触发的死代码，详见 run() 里对应位置的注释）。_clip_weights 仍保留，
    # 是通用的权重归一化工具，不是这套死代码专属的。

    @staticmethod
    def _clip_weights(df: pd.DataFrame) -> pd.DataFrame:
        """权重和>1 时向下归一，保留现金。"""
        if df is None or df.empty or "weight" not in df.columns:
            return df
        out = df.copy()
        total = float(out["weight"].sum())
        if total > 1.0 + 1e-9:
            out["weight"] = out["weight"] / total
        return out.reset_index(drop=True)

    def _enforce_t1(
        self,
        current: Optional[pd.DataFrame],
        target: pd.DataFrame,
        trade_date: str,
    ) -> pd.DataFrame:
        """股票和股票 ETF 当天买入的份额当天不能卖。国债和黄金不受这条限制。"""
        if current is None or current.empty:
            return target
        td = normalize_date(trade_date)
        floors: Dict[str, float] = {}
        meta: Dict[str, Dict[str, Any]] = {}
        for _, row in current.iterrows():
            code = normalize_code(str(row["code"]))
            weight = float(row.get("weight") or 0.0)
            meta[code] = row.to_dict()
            if is_t0(code) or weight <= 1e-8:
                continue
            entry = str(row.get("entry_date") or "")[:10]
            floor = weight if entry == td else 0.0
            if floor > 1e-8:
                floors[code] = floor
        if not floors:
            return target
        desired: Dict[str, float] = {}
        rows_by_code: Dict[str, Dict[str, Any]] = {}
        if target is not None and not target.empty:
            for _, row in target.iterrows():
                code = normalize_code(str(row["code"]))
                desired[code] = float(row.get("weight") or 0.0)
                rows_by_code[code] = row.to_dict()
        for code, floor in floors.items():
            desired[code] = max(desired.get(code, 0.0), floor)
            if code not in rows_by_code:
                rows_by_code[code] = meta[code]
        total = sum(desired.values())
        if total > 1.0 + 1e-8:
            flexible = {c: desired[c] - floors.get(c, 0.0) for c in desired}
            flex_sum = sum(max(0.0, v) for v in flexible.values())
            excess = total - 1.0
            if flex_sum > 1e-8:
                keep = max(0.0, flex_sum - excess) / flex_sum
                for code in desired:
                    desired[code] = floors.get(code, 0.0) + max(0.0, flexible[code]) * keep
        out_rows = []
        for code, weight in desired.items():
            if weight <= 1e-8:
                continue
            row = dict(rows_by_code.get(code) or {"code": code, "score": 0.0})
            row["code"] = code
            row["weight"] = weight
            out_rows.append(row)
        if not out_rows:
            return target
        return pd.DataFrame(out_rows).reset_index(drop=True)

    def _drift_weights(
        self,
        holdings: pd.DataFrame,
        name_rets: Dict[str, float],
        day_return: float,
    ) -> pd.DataFrame:
        """持仓权重随当日涨跌漂移。没有再平衡的日子不再按目标权重免费再平衡。"""
        if holdings is None or holdings.empty:
            return holdings
        denom = 1.0 + float(day_return)
        if denom <= 1e-8:
            return holdings
        out = holdings.copy()
        weights = []
        locked_out = []
        for _, row in out.iterrows():
            code = normalize_code(str(row["code"]))
            old_w = float(row["weight"])
            factor = (1.0 + float(name_rets.get(code, 0.0))) / denom
            weights.append(old_w * factor)
            locked = float(row.get("locked_weight") or 0.0)
            locked_out.append(locked * factor)
        out["weight"] = weights
        out["basis_weight"] = out["weight"]
        out["locked_weight"] = locked_out
        return out

    def _warmup_book_history(
        self,
        index_rows: List[dict],
        asset_hist: Dict[str, List[float]],
        first_trade_date: str,
    ) -> None:
        """回测起点之前的指数和 ETF 收盘先喂给账户，均线防守才有 120 日历史。"""
        full = getattr(self, "_ohlcv_full", None) or {}
        if not full:
            return
        first = normalize_date(first_trade_date)
        dates = set()
        frames: Dict[str, pd.DataFrame] = {}
        for code in BOOK_OHLCV_CODES:
            df = full.get(code)
            if df is None or getattr(df, "empty", True) or "trade_date" not in df.columns:
                continue
            frames[code] = df
            for raw in df["trade_date"].tolist():
                nd = normalize_date(str(raw))
                if nd < first:
                    dates.add(nd)
        for td in sorted(dates):
            day: Dict[str, pd.DataFrame] = {}
            for code, df in frames.items():
                mask = df["trade_date"].map(lambda x: normalize_date(str(x))) == td
                hit = df.loc[mask]
                if not hit.empty:
                    day[code] = hit
            if day:
                _append_book_bars(index_rows, asset_hist, day)

    def _commit_holdings(
        self,
        new_holdings: pd.DataFrame,
        last_prices: Dict[str, float],
        day_ohlcv: Dict[str, pd.DataFrame],
        trade_date: str,
        *,
        previous: Optional[pd.DataFrame] = None,
    ) -> tuple:
        """提交目标持仓（允许空仓）；同步 last_prices。

        previous 是调仓前的持仓：目标里已经没有的标的以 weight=0、
        basis_weight=现有权重 的「待卖」行保留，次日开盘再成交。

        修复 look-ahead bias：新买入的票不设置 close 作为基准价，
        让次日的「第一步」自动使用 open 作为买入价。
        只有延续持仓的票继续使用 close→close 收益。
        """
        if new_holdings is None or new_holdings.empty:
            holdings = pd.DataFrame(columns=["code", "weight", "score"])
        else:
            holdings = new_holdings.copy()
        holdings["code"] = holdings["code"].map(lambda c: normalize_code(str(c)))
        if previous is not None and not previous.empty:
            target_codes = set(holdings["code"])
            exits = []
            for _, row in previous.iterrows():
                code = normalize_code(str(row["code"]))
                held = float(row.get("weight") or 0.0)
                if code in target_codes or held <= 1e-8:
                    continue
                item = row.to_dict()
                item.update(code=code, weight=0.0, basis_weight=held, locked_weight=0.0)
                exits.append(item)
            if exits:
                frame = pd.DataFrame(exits)
                holdings = (
                    frame if holdings.empty
                    else pd.concat([holdings, frame], ignore_index=True)
                )
        if holdings.empty:
            return holdings, {}
        new_codes = set(holdings["code"].astype(str))
        # 只延续已有持仓的价格；新买入的票不加入 last_prices，
        # 次日「第一步」中 last_prices.get(code) 返回 None → 使用 open
        prices = {
            normalize_code(str(c)): p
            for c, p in last_prices.items()
            if normalize_code(str(c)) in new_codes
        }
        return holdings, prices

    def _mark_to_market_and_fill_entries(
        self,
        holdings: pd.DataFrame,
        last_prices: Dict[str, float],
        day_ohlcv: Dict[str, pd.DataFrame],
        trade_date: str,
    ) -> tuple:
        """按日定价；新开仓用开盘价成交并回填 entry_price。

        返回 (holdings, name_rets, bases, last_prices, priced_count)。
        bases[code] = 当日收益分母（新仓=open，旧仓=昨收）。
        """
        if holdings is None or holdings.empty:
            return holdings, {}, {}, last_prices, 0
        df = holdings.copy()
        df["code"] = df["code"].map(lambda c: normalize_code(str(c)))
        if "entry_price" not in df.columns:
            df["entry_price"] = np.nan
        name_rets: Dict[str, float] = {}
        bases: Dict[str, float] = {}
        prices = dict(last_prices)
        priced = 0
        entry_prices = []
        weights_out: List[float] = []
        basis_out: List[float] = []
        locked_out: List[float] = []
        entry_dates_out: List[Any] = []
        open_sell_returns: Dict[str, float] = {}
        sellable, buy_scale = self._plan_open_fills(df, prices, day_ohlcv, trade_date)

        def _keep_unfilled(row_w, basis_w, entry_d, entry_p) -> None:
            entry_prices.append(entry_p)
            weights_out.append(row_w)
            basis_out.append(basis_w)
            locked_out.append(0.0)
            entry_dates_out.append(entry_d)

        for _, row in df.iterrows():
            code = str(row["code"])
            today_df = _day_bar_frame(day_ohlcv, code)
            ep = row.get("entry_price")
            try:
                ep_f = float(ep)
            except (TypeError, ValueError):
                ep_f = float("nan")
            if today_df is None or today_df.empty:
                name_rets[code] = 0.0
                basis_w = _positive(row.get("basis_weight"))
                _keep_unfilled(
                    basis_w if basis_w is not None else float(row["weight"]),
                    basis_w if basis_w is not None else float(row["weight"]),
                    row.get("entry_date"),
                    ep_f,
                )
                continue
            today_row = self._row_for_date(today_df, trade_date)
            if today_row is None:
                name_rets[code] = 0.0
                basis_w = _positive(row.get("basis_weight"))
                _keep_unfilled(
                    basis_w if basis_w is not None else float(row["weight"]),
                    basis_w if basis_w is not None else float(row["weight"]),
                    row.get("entry_date"),
                    ep_f,
                )
                continue
            close_today = float(today_row.get("close", np.nan))
            open_today = float(today_row.get("open", close_today))
            raw_entry = row.get("entry_date")
            entry_text = "" if raw_entry is None else str(raw_entry)[:10]
            already_bought = (
                entry_text not in ("", "nan", "NaT", "None")
                and ep_f == ep_f
                and ep_f > 0
            )
            quote_bad = (
                np.isnan(close_today)
                or close_today <= 0
                or (is_stock(code) and open_today == open_today and open_today < 0)
            )
            below_min = (
                is_stock(code)
                and not already_bought
                and close_today == close_today
                and raw_price(close_today, today_row.get("adj_factor"))
                < self._min_stock_price()
            )
            if quote_bad or below_min:
                if already_bought and not quote_bad:
                    pass
                else:
                    name_rets[code] = 0.0
                    basis_w = _positive(row.get("basis_weight"))
                    if already_bought:
                        _keep_unfilled(
                            basis_w if basis_w is not None else float(row["weight"]),
                            basis_w if basis_w is not None else float(row["weight"]),
                            row.get("entry_date"),
                            ep_f,
                        )
                    else:
                        entry_prices.append(ep_f)
                        weights_out.append(0.0)
                        basis_out.append(0.0)
                        locked_out.append(0.0)
                        entry_dates_out.append(row.get("entry_date"))
                    continue
            prev_close = prices.get(code)
            # 不信任 OHLCV 文档里任何名为 pre_close/preClose 的字段作为"昨收"：
            # 2026-12-08 查实 zstock_ohlcv.pre_close（下划线，stockdb 原生字段，
            # sync_ohlcv.py 当天首次写入）和同一条文档里的 close/open/preClose
            # 不是同一复权基准（比如 000001 当天 preClose≈10.5、pre_close≈9.5，
            # 差了近 10%，不是正常复权漂移）。之前这里优先读 today_row["pre_close"]，
            # 因为这个字段在 sync_ohlcv.py 补写 float_share 之前从未被写入过
            # （.get() 一直返回 None），所以一直安全回退到下面的 prev_close；
            # 一旦这个字段有了值，就会用一个基准不一致的价格去除收益率分母，
            # 把持仓收益算出离谱的数字（实测 2025 年化从 18% 被污染到 238%）。
            # prev_close 是本回测自己逐日维护的收盘价，来自同一套自洽的 close
            # 链条，不依赖任何外部字段，是唯一可信的"昨收"来源。
            pre_close = float(prev_close) if prev_close and prev_close > 0 else None
            held_basis = _positive(row.get("basis_weight"))
            if held_basis is None:
                held_basis = float(row["weight"]) if prev_close and prev_close > 0 else 0.0
            target_w = float(row["weight"])
            sell_w = max(0.0, held_basis - target_w) if code in sellable else 0.0
            if sell_w > 1e-12 and pre_close and open_today > 0:
                open_sell_returns[code] = sell_w * (open_today / pre_close - 1.0)
            add_w = max(0.0, target_w - held_basis) * buy_scale
            held_basis -= sell_w
            if held_basis + add_w <= 1e-8:
                # 开盘已全部卖出
                name_rets[code] = 0.0
                prices.pop(code, None)
                entry_prices.append(ep_f)
                weights_out.append(0.0)
                basis_out.append(0.0)
                locked_out.append(0.0)
                entry_dates_out.append(row.get("entry_date"))
                continue
            buy_blocked = add_w > 1e-8 and _open_is_limit_up(
                code,
                raw_price(pre_close or open_today, today_row.get("adj_factor")),
                raw_price(open_today, today_row.get("adj_factor")),
                trade_date,
            )
            if buy_blocked:
                add_w = 0.0
                if held_basis <= 1e-8:
                    name_rets[code] = 0.0
                    entry_prices.append(ep_f)
                    weights_out.append(0.0)
                    basis_out.append(0.0)
                    locked_out.append(0.0)
                    entry_dates_out.append(row.get("entry_date"))
                    continue
            weight_today = held_basis + add_w
            if prev_close is None or prev_close <= 0:
                if open_today <= 0 or weight_today <= 1e-8:
                    name_rets[code] = 0.0
                    entry_prices.append(ep_f)
                    weights_out.append(0.0)
                    basis_out.append(0.0)
                    locked_out.append(0.0)
                    entry_dates_out.append(row.get("entry_date"))
                    continue
                ep_f = open_today
                bases[code] = open_today
                name_rets[code] = close_today / open_today - 1.0
                entry_dates_out.append(trade_date)
                locked_out.append(weight_today)
            else:
                denom = pre_close if pre_close and pre_close > 0 else float(prev_close)
                bases[code] = denom
                ret_held = close_today / denom - 1.0
                ret_add = close_today / open_today - 1.0 if open_today > 0 else ret_held
                if weight_today <= 1e-8:
                    name_rets[code] = 0.0
                else:
                    name_rets[code] = (
                        held_basis * ret_held + add_w * ret_add
                    ) / weight_today
                entry_dates_out.append(row.get("entry_date"))
                locked_out.append(add_w if add_w > 1e-8 else 0.0)
            prices[code] = close_today
            weights_out.append(weight_today)
            basis_out.append(weight_today)
            entry_prices.append(ep_f)
            priced += 1
        df["entry_price"] = entry_prices
        df["weight"] = weights_out
        df["basis_weight"] = basis_out
        df["locked_weight"] = locked_out
        df["entry_date"] = entry_dates_out
        df = df[df["weight"].astype(float) > 1e-8].reset_index(drop=True)
        df.attrs["open_sell_returns"] = open_sell_returns
        return df, name_rets, bases, prices, priced

    def _plan_open_fills(
        self,
        holdings: pd.DataFrame,
        last_prices: Dict[str, float],
        day_ohlcv: Dict[str, pd.DataFrame],
        trade_date: str,
    ) -> tuple:
        """开盘能卖出的代码，以及买入缩放比例。

        停牌、报价异常、开盘封跌停的卖不出；卖不出的仓位占着资金，
        当天的买入按比例缩小，使总权重不超过 1。
        """
        sellable: set = set()
        stuck = adds = target_sum = 0.0
        for _, row in holdings.iterrows():
            code = normalize_code(str(row["code"]))
            target = float(row.get("weight") or 0.0)
            held = _positive(row.get("basis_weight"))
            pre = _positive(last_prices.get(code))
            if held is None:
                held = target if pre else 0.0
            target_sum += target
            adds += max(0.0, target - held)
            if held - target <= 1e-12:
                continue
            bar = _day_bar_frame(day_ohlcv, code)
            today = (
                self._row_for_date(bar, trade_date)
                if bar is not None and not bar.empty
                else None
            )
            open_px = _positive(today.get("open")) if today else None
            close_px = _positive(today.get("close")) if today else None
            if (
                open_px is None
                or close_px is None
                or (
                    pre is not None
                    and is_limit_down(
                        code,
                        raw_price(pre, today.get("adj_factor")),
                        raw_price(open_px, today.get("adj_factor")),
                        trade_date,
                    )
                )
            ):
                stuck += held - target
            else:
                sellable.add(code)
        excess = target_sum + stuck - 1.0
        if stuck <= 1e-12 or excess <= 1e-12 or adds <= 1e-12:
            return sellable, 1.0
        return sellable, max(0.0, (adds - excess) / adds)

    def _apply_hard_stops(
        self,
        holdings: pd.DataFrame,
        last_prices: Dict[str, float],
        name_rets: Dict[str, float],
        bases: Dict[str, float],
        day_ohlcv: Dict[str, pd.DataFrame],
        trade_date: str,
        hard_stop_pct: float,
        *,
        etf_stop_pct: Optional[float] = None,
        etf_codes: Optional[set] = None,
        gold_stop_pct: Optional[float] = None,
        gold_codes: Optional[set] = None,
        bond_codes: Optional[set] = None,
        enabled: bool = True,
    ) -> tuple:
        """相对入场价止损（按当日 low 触发）。

        返回 (新持仓, day_return, 止损换手, 止损成本占比, last_prices, sleeve_returns,
        stop_breakdown)。
        sleeve_returns 是 {"stock"/"industry_etf"/"low_vol_or_bond_or_gold": 当日贡献}，
        纯诊断用（sleeve_combine.sleeve_of 分类，和止损触发后的实际成交价/止损价对齐，
        不是简单的收盘价近似），不参与任何交易决策，只用于回测报告里的归因分析。
        stop_breakdown 是 2026-12-12 新增的同类诊断字段：
        {"turnover": {sleeve: ...}, "cost": {sleeve: ...}}，把 stop_turnover/
        stop_cost 这两个总量按同一套 sleeve_of 分类再拆开，三类之和恒等于对应
        的总量，供分腿记账区分"止损触发的换手/成本"属于哪个 sleeve。
        跳空低开则按开盘价成交，否则按止损价。
        股票按 exit_rules.hard_stop_loss_pct；行业ETF/黄金/银行按 etf_stop_pct
        （2026-12-10 统一为 -6%，和股票的 -8% 分开）；国债/政金债（bond_codes）
        不设止损——此前这三类代码都没有正确分流，默认落到股票的 -8%（已修正，
        见 run 方法里 etf_stop_pct/etf_codes/bond_codes 的构造处注释）。
        止损在 exit_rules.hard_stop_enabled 为假时不触发。
        """
        from zstock.strategy_management.sleeve_combine import sleeve_of

        def _empty_breakdown() -> Dict[str, Dict[str, float]]:
            return {
                "turnover": {"stock": 0.0, "industry_etf": 0.0, "low_vol_or_bond_or_gold": 0.0},
                "cost": {"stock": 0.0, "industry_etf": 0.0, "low_vol_or_bond_or_gold": 0.0},
            }

        def _held_day_return(frame: Optional[pd.DataFrame]) -> tuple:
            sleeve = {"stock": 0.0, "industry_etf": 0.0, "low_vol_or_bond_or_gold": 0.0}
            if frame is None or frame.empty:
                return 0.0, sleeve
            total = 0.0
            for _, r in frame.iterrows():
                code = normalize_code(str(r["code"]))
                contrib = float(r["weight"]) * float(name_rets.get(code, 0.0))
                total += contrib
                sleeve[sleeve_of(code)] += contrib
            return total, sleeve

        etf_set = etf_codes or set()
        etf_stop = etf_stop_pct if etf_stop_pct is not None else 0.0
        gold_set = gold_codes or set()
        gold_stop = gold_stop_pct if gold_stop_pct is not None else etf_stop
        bond_set = bond_codes or set()
        # 股票止损和 ETF/黄金/银行止损各自独立开关：任一边有生效的止损就要往下走，
        # 不能因为股票止损关了（hard_stop_pct is None）就连 ETF 止损也一起跳过。
        if not enabled or holdings is None or holdings.empty or (
            hard_stop_pct is None and not (etf_stop < 0)
        ):
            ret, sleeve = _held_day_return(holdings)
            return holdings, ret, 0.0, 0.0, last_prices, sleeve, _empty_breakdown()
        if "entry_price" not in holdings.columns:
            ret, sleeve = _held_day_return(holdings)
            return holdings, ret, 0.0, 0.0, last_prices, sleeve, _empty_breakdown()

        stamp = float(getattr(self, "stamp_tax", 0.0005))

        keep_rows = []
        sold_w = 0.0
        stop_cost = 0.0
        day_return = 0.0
        sleeve_returns = {"stock": 0.0, "industry_etf": 0.0, "low_vol_or_bond_or_gold": 0.0}
        stop_breakdown = _empty_breakdown()
        prices = dict(last_prices)
        tc = getattr(self.strategy, "_turnover_controller", None)
        for _, row in holdings.iterrows():
            code = normalize_code(str(row["code"]))
            weight = float(row["weight"])
            ep = row.get("entry_price")
            try:
                ep_f = float(ep)
            except (TypeError, ValueError):
                ep_f = float("nan")
            close_ret = float(name_rets.get(code, 0.0))
            if code in bond_set:
                stop = None
            elif code in etf_set:
                if code in gold_set:
                    stop = gold_stop if gold_stop < 0 else None
                else:
                    stop = etf_stop if etf_stop < 0 else None
            else:
                stop = hard_stop_pct

            triggered = False
            stop_ret = close_ret
            today_row = None
            if ep_f == ep_f and ep_f > 0 and stop is not None:
                stop_px = ep_f * (1.0 + float(stop))
                today_df = _day_bar_frame(day_ohlcv, code)
                today_row = (
                    self._row_for_date(today_df, trade_date)
                    if today_df is not None and not today_df.empty
                    else None
                )
                if today_row is not None:
                    try:
                        low_today = float(
                            today_row.get("low", today_row.get("close", np.nan))
                        )
                        open_today = float(
                            today_row.get("open", today_row.get("close", np.nan))
                        )
                    except (TypeError, ValueError):
                        low_today = open_today = float("nan")
                    base = float(bases.get(code) or 0.0)
                    if (
                        low_today == low_today
                        and low_today > 0
                        and low_today <= stop_px + 1e-12
                        and base > 0
                    ):
                        fill = (
                            open_today
                            if open_today == open_today
                            and open_today > 0
                            and open_today <= stop_px + 1e-12
                            else stop_px
                        )
                        if fill > 0:
                            stop_ret = fill / base - 1.0
                            triggered = True

            same_day = str(row.get("entry_date") or "") == str(trade_date)
            sealed_down = False
            if today_row is not None:
                # 同上（见 _mark_to_market_and_fill_entries 的注释）：不信任
                # OHLCV 文档里的 pre_close 字段，bases[code] 是刚用本回测自己
                # 维护的 prev_close 算出来的可信"昨收"，直接用它判断跌停封死。
                pre = _positive(bases.get(code))
                close_px = _positive(today_row.get("close"))
                if pre and close_px and is_limit_down(
                    code,
                    raw_price(pre, today_row.get("adj_factor")),
                    raw_price(close_px, today_row.get("adj_factor")),
                    trade_date,
                ):
                    sealed_down = True
            if same_day or sealed_down:
                triggered = False
            free = bool(tc is not None and tc.is_fee_free(code))
            # 2026-12-12：ETF 止损卖出用 self.etf_fee_rate，不再和股票共用
            # self.fee_rate——和 TurnoverController.estimate_trading_costs
            # 保持同一套费率来源。
            etf_rate = float(getattr(self, "etf_fee_rate", self.fee_rate))
            sell_rate = 0.0 if free else (
                etf_rate if is_equity_etf(code) else self.fee_rate + stamp
            )

            if triggered:
                sold_w += weight
                day_return += weight * stop_ret
                sl = sleeve_of(code)
                sleeve_returns[sl] += weight * stop_ret
                prices.pop(code, None)
                slip_rate = float(
                    getattr(tc, "slippage_rate", 0.0)
                    if tc is not None
                    else getattr(self, "slippage_bps_per_side", 0.0) / 10000.0
                )
                code_stop_cost = weight * sell_rate + weight * slip_rate
                stop_cost += code_stop_cost
                # 止损卖出是单边（只卖不买），换手口径（0.5*Σ|Δw|）里这一笔只
                # 贡献卖出腿，和 estimate_trading_costs 的 0.5 系数保持一致。
                stop_breakdown["turnover"][sl] += 0.5 * weight
                stop_breakdown["cost"][sl] += code_stop_cost
                logger.info(
                    f"🛑 {trade_date} 硬止损 {code}: stop={stop:.2%} "
                    f"day_ret={stop_ret:.2%} (替代收盘 {close_ret:.2%})"
                )
                continue
            day_return += weight * close_ret
            sleeve_returns[sleeve_of(code)] += weight * close_ret
            keep_rows.append(row)

        if sold_w <= 0:
            return holdings, day_return, 0.0, 0.0, last_prices, sleeve_returns, _empty_breakdown()

        stop_turnover = 0.5 * sold_w
        if not keep_rows:
            return (
                pd.DataFrame(columns=list(holdings.columns)),
                day_return,
                stop_turnover,
                stop_cost,
                prices,
                sleeve_returns,
                stop_breakdown,
            )
        out = pd.DataFrame(keep_rows).reset_index(drop=True)
        return out, day_return, stop_turnover, stop_cost, prices, sleeve_returns, stop_breakdown

    def _min_stock_price(self) -> float:
        cfg = getattr(self.strategy, "config", None) or {}
        try:
            return float((cfg.get("exit_rules") or {}).get("min_stock_price") or 5)
        except (TypeError, ValueError):
            return 5.0

    def _pipeline_market_kwargs(
        self,
        trade_date: str,
        prev_trade_date: Optional[str],
        last_holdings: Optional[pd.DataFrame],
    ) -> Dict[str, Any]:
        """把日线 / 昨日 f35 交给现场管道，避免 require_both 时趋势退出空转。"""
        held: set = set()
        if last_holdings is not None and not last_holdings.empty and "code" in last_holdings.columns:
            held = set(last_holdings["code"].astype(str))
        full = getattr(self, "_ohlcv_full", None) or {}
        # 整段日线交给同一套均线判断。函数会切到当天，不会用到之后的收盘。
        ohlcv_by = dict(full) if full else {c: full[c] for c in held if c in full}
        prev_f35: Dict[str, float] = {}
        fp = self.signal_pipeline
        field_fn = getattr(fp, "dragon_field_by_code", None) if fp else None
        if field_fn is not None and prev_trade_date and held:
            prev_f35 = field_fn(prev_trade_date, "f35_bollinger_trend", held)
        return {
            "ohlcv_by_code": ohlcv_by,
            "prev_f35_by_code": prev_f35,
        }

    @staticmethod
    def _attach_entry_meta(
        new_holdings: pd.DataFrame,
        old_holdings: Optional[pd.DataFrame],
        last_prices: Dict[str, float],
        day_ohlcv: Dict[str, pd.DataFrame],
        trade_date: str,
    ) -> pd.DataFrame:
        """为持仓写入/继承 entry_date、entry_price。

        新开仓 entry_price 留 NaN，等次日开盘成交时由
        `_mark_to_market_and_fill_entries` 回填为实际 open。
        """
        if new_holdings is None or new_holdings.empty:
            return new_holdings

        old_map: Dict[str, Dict[str, Any]] = {}
        if old_holdings is not None and not old_holdings.empty:
            for _, r in old_holdings.iterrows():
                old_map[normalize_code(str(r["code"]))] = {
                    "entry_date": r.get("entry_date"),
                    "entry_price": r.get("entry_price"),
                    "weight": float(r.get("weight") or 0.0),
                }

        df = new_holdings.copy()
        entry_dates = []
        entry_prices = []
        basis_weights = []
        for _, r in df.iterrows():
            code = normalize_code(str(r["code"]))
            prev = old_map.get(code)
            inherited = False
            if prev and prev.get("entry_date") is not None:
                try:
                    prev_ep = float(prev.get("entry_price"))
                except (TypeError, ValueError):
                    prev_ep = float("nan")
                if prev_ep == prev_ep and prev_ep > 0:
                    entry_dates.append(prev["entry_date"])
                    entry_prices.append(prev_ep)
                    prev_w = float(prev.get("weight") or 0.0)
                    # 实际持有的份额。目标更高的部分次日开盘买入（不吃隔夜缺口），
                    # 目标更低的部分次日开盘卖出（要承担隔夜缺口）。
                    basis_weights.append(prev_w)
                    inherited = True
            if not inherited:
                entry_dates.append(None)
                entry_prices.append(np.nan)
                basis_weights.append(0.0)
        df["code"] = df["code"].map(lambda c: normalize_code(str(c)))
        df["entry_date"] = entry_dates
        df["entry_price"] = entry_prices
        df["basis_weight"] = basis_weights
        df["locked_weight"] = 0.0
        return df

    def _resolve_trade_dates(self, start_date: str, end_date: str) -> List[str]:
        """优先用指数/已加载 OHLCV 的真实交易日，否则退回工作日并告警。"""
        start = normalize_date(start_date)
        end = normalize_date(end_date)
        full = getattr(self, "_ohlcv_full", None) or {}
        for key in (INDEX_CODE, normalize_code(INDEX_CODE), "000300"):
            df = full.get(key)
            if df is None or getattr(df, "empty", True) or "trade_date" not in getattr(df, "columns", []):
                continue
            dates = sorted(
                {
                    normalize_date(str(d))
                    for d in df["trade_date"].tolist()
                    if start <= normalize_date(str(d)) <= end
                }
            )
            if dates:
                return dates
        # 任意一只股票的交易日并集（测试注入用）
        union: set = set()
        for df in full.values():
            if df is None or getattr(df, "empty", True):
                continue
            if "trade_date" not in getattr(df, "columns", []):
                continue
            for d in df["trade_date"].tolist():
                td = normalize_date(str(d))
                if start <= td <= end:
                    union.add(td)
        if union:
            return sorted(union)
        logger.error(
            "未找到指数/OHLCV 交易日历，回退周一~周五（含节假日偏差）"
        )
        return self._gen_trade_dates(start, end)

    @staticmethod
    def _gen_trade_dates(start_date: str, end_date: str) -> List[str]:
        """生成日期列表：工作日过滤（仅作无行情日历时的回退）。"""
        start = datetime.strptime(start_date, '%Y-%m-%d')
        end = datetime.strptime(end_date, '%Y-%m-%d')
        out: List[str] = []
        d = start
        while d <= end:
            if d.weekday() < 5:
                out.append(d.strftime('%Y-%m-%d'))
            d += timedelta(days=1)
        return out

    @staticmethod
    def _row_for_date(df: pd.DataFrame, td: str) -> Optional[Dict[str, Any]]:
        if 'trade_date' not in df.columns:
            return None
        match = df[df['trade_date'] == td]
        if match.empty:
            return None
        return match.iloc[-1].to_dict()

    @staticmethod
    def _compute_metrics(
        equity_curve: pd.Series,
        daily_returns: pd.Series,
        gross_returns: pd.Series,
        turnover: List[float],
        costs: List[float],
        rebalance_count: int,
        drawdown_curve: pd.Series,
    ) -> Dict[str, float]:
        n = len(daily_returns)
        if n == 0:
            return {}
        total_return = float(equity_curve.iloc[-1] - 1.0)
        years = max(n / 252.0, 1e-6)
        annualized_return = (1.0 + total_return) ** (1.0 / years) - 1.0 if total_return > -1 else -1.0
        std = float(daily_returns.std()) if daily_returns.std() > 0 else 0.0
        vol = std * float(np.sqrt(252))
        sharpe = float(daily_returns.mean() / std * np.sqrt(252)) if std > 0 else 0.0
        downside = daily_returns[daily_returns < 0]
        downside_std = float(downside.std()) if len(downside) > 1 and downside.std() > 0 else 0.0
        downside_vol = downside_std * float(np.sqrt(252))
        sortino = float(daily_returns.mean() / downside_std * np.sqrt(252)) if downside_std > 0 else 0.0
        max_dd = float(drawdown_curve.min()) if len(drawdown_curve) else 0.0
        calmar = float(annualized_return / abs(max_dd)) if max_dd < 0 else 0.0

        # 最长回撤天数
        underwater = drawdown_curve < 0
        max_dd_duration = 0
        cur = 0
        for v in underwater.values:
            if v:
                cur += 1
                max_dd_duration = max(max_dd_duration, cur)
            else:
                cur = 0

        win_rate = float((daily_returns > 0).mean()) if n else 0.0
        wins = daily_returns[daily_returns > 0]
        losses = daily_returns[daily_returns < 0]
        avg_win = float(wins.mean()) if len(wins) else 0.0
        avg_loss = float(losses.mean()) if len(losses) else 0.0
        profit_loss_ratio = float(avg_win / abs(avg_loss)) if avg_loss < 0 else 0.0

        return {
            'rebalance_count': rebalance_count,
            'total_return': total_return,
            'total_return_gross': float((1.0 + gross_returns).prod() - 1.0),
            'annualized_return': annualized_return,
            'annualized_vol': vol,
            'sharpe': sharpe,
            'sortino': sortino,
            'calmar': calmar,
            'max_drawdown': max_dd,
            'max_drawdown_duration': int(max_dd_duration),
            'downside_vol': downside_vol,
            'win_rate': win_rate,
            'profit_loss_ratio': profit_loss_ratio,
            'best_day': float(daily_returns.max()) if n else 0.0,
            'worst_day': float(daily_returns.min()) if n else 0.0,
            'avg_turnover': float(np.mean(turnover)) if turnover else 0.0,
            'max_turnover': float(np.max(turnover)) if turnover else 0.0,
            'total_cost': float(np.sum(costs)),
        }


# ============================== 便捷数据 provider ==============================

def _positive(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number > 0 and number == number:
        return number
    return None


def _open_is_limit_up(code: str, pre_close: Optional[float], open_px: float, trade_date: str) -> bool:
    pre = _positive(pre_close)
    opened = _positive(open_px)
    if pre is None or opened is None:
        return False
    return is_limit_up(code, pre, opened, trade_date)


def _unsellable_codes(holdings: Optional[pd.DataFrame], trade_date: str) -> set:
    """当日才成交、或当日买入份额占满仓位的代码，当天不能卖。"""
    blocked: set = set()
    if holdings is None or getattr(holdings, "empty", True):
        return blocked
    for _, row in holdings.iterrows():
        code = normalize_code(str(row["code"]))
        if str(row.get("entry_date") or "") == str(trade_date):
            blocked.add(code)
            continue
        locked = _positive(row.get("locked_weight")) or 0.0
        weight = float(row.get("weight") or 0.0)
        if locked > 0 and locked >= weight - 1e-8:
            blocked.add(code)
    return blocked


def _day_bar_frame(
    day_ohlcv: Dict[str, pd.DataFrame],
    code: str,
) -> Optional[pd.DataFrame]:
    """按 6 位代码取当日 bar；兼容未补零的旧键。"""
    code_s = normalize_code(str(code))
    frame = (day_ohlcv or {}).get(code_s)
    if frame is not None:
        return frame
    raw = str(code)
    if raw != code_s:
        return (day_ohlcv or {}).get(raw)
    return None


def _append_book_bars(
    index_rows: List[dict],
    asset_hist: Dict[str, List[float]],
    day_ohlcv: Dict[str, pd.DataFrame],
) -> None:
    """把当日收盘记入账户状态所用的历史。判定用的是调用前已经积累的部分。"""
    for code, frame in (day_ohlcv or {}).items():
        if frame is None or getattr(frame, "empty", True):
            continue
        row = frame.iloc[-1]
        try:
            close = float(row.get("close", float("nan")))
        except (TypeError, ValueError):
            continue
        if not close > 0:
            continue
        code_s = normalize_code(str(code))
        if code_s not in BOOK_OHLCV_CODES:
            continue
        asset_hist.setdefault(code_s, []).append(close)
        if code_s != INDEX_CODE:
            continue
        def _num(key: str, default: float) -> float:
            try:
                value = float(row.get(key, default))
            except (TypeError, ValueError):
                return default
            if value != value:
                return default
            return value
        bar_date = row.get("trade_date", "")
        index_rows.append({
            "trade_date": normalize_date(str(bar_date)) if bar_date else "",
            "close": close,
            "high": _num("high", close),
            "low": _num("low", close),
            "volume": _num("volume", 0.0),
        })


def _slim_ohlcv_frame(df: pd.DataFrame) -> pd.DataFrame:
    """回测只需价量列；去掉多余字段并压成 float32，降低驻留内存。"""
    keep = [
        c
        for c in (
            "trade_date",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "amount",
            "pre_close",
            "pct_chg",
            "adj_factor",
        )
        if c in df.columns
    ]
    out = df.loc[:, keep].copy()
    for c in keep:
        if c == "trade_date":
            out[c] = out[c].astype(str)
        else:
            out[c] = pd.to_numeric(out[c], errors="coerce").astype("float32")
    return out.reset_index(drop=True)


def make_ohlcv_provider_from_dict(
    ohlcv_by_code: Dict[str, pd.DataFrame],
) -> Callable[[str], Dict[str, pd.DataFrame]]:
    """
    把静态 OHLCV 封装成按日 provider。

    预建 td→code→row_dict 索引；按日返回时再包成 1 行 DataFrame。
    不再把「每个交易日的全市场切片」永久缓存——长区间下那会复制出海量小对象直接 OOM。
    """
    by_date: Dict[str, Dict[str, Dict[str, Any]]] = {}
    value_cols = (
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "pre_close",
        "pct_chg",
        "adj_factor",
    )
    for code, df in ohlcv_by_code.items():
        if df is None or getattr(df, "empty", True) or "trade_date" not in df.columns:
            continue
        cols = [c for c in value_cols if c in df.columns]
        dates = df["trade_date"].astype(str).to_numpy()
        if not cols:
            continue
        values = df[cols].to_numpy(copy=False)
        code_s = normalize_code(str(code))
        order = sorted(range(len(dates)), key=lambda i: str(dates[i]))
        prev_px = None
        for i in order:
            td = dates[i]
            rec = {cols[j]: values[i, j] for j in range(len(cols))}
            pre = rec.get("pre_close")
            try:
                pre_ok = float(pre) > 0
            except (TypeError, ValueError):
                pre_ok = False
            if not pre_ok and prev_px is not None:
                rec["pre_close"] = prev_px
            try:
                close_px = float(rec.get("close"))
            except (TypeError, ValueError):
                close_px = 0.0
            if close_px > 0:
                prev_px = close_px
            by_date.setdefault(str(td), {})[code_s] = rec

    def _provider(td: str) -> Dict[str, pd.DataFrame]:
        day = by_date.get(str(td)) or {}
        out: Dict[str, pd.DataFrame] = {}
        for code, rec in day.items():
            row = dict(rec)
            row["trade_date"] = str(td)
            out[code] = pd.DataFrame([row])
        return out

    return _provider


def make_signal_provider_from_pipeline_data(
    data_by_date: Dict[str, Dict[str, Any]],
) -> Callable[[str], Optional[Dict[str, Any]]]:
    """每个交易日返回一个预构造好的现场漏斗入参字典。"""
    def _provider(td: str) -> Optional[Dict[str, Any]]:
        return data_by_date.get(td)
    return _provider


if __name__ == "__main__":
    sys.exit(asyncio.run(Backtester.run_cli()))
