"""四个待验证对象里的两个：①边际贡献（某 sleeve 权重置零重跑，看合成曲线的
夏普变化）④灯控本身的基准对比（三态灯+风格 vs 恒定 70/30 配置 vs 单均线
二态择时）。相关性矩阵（②）和分灯态统计（③）这次不做。

和 verify_light_hypotheses.py 同一种做法：monkeypatch 生产代码里决定 sleeve
权重的几个纯函数/方法，不是另起一套重复实现。只加载一次 OHLCV（用一个专门的
实例跑一次 run_real_data 把行情查出来，后面几个变体通过 ohlcv_provider 复用
同一份数据，避免反复查库），但**每个变体各自用一个全新的 Backtester（=
全新的 StrategyPipeline，配置从磁盘干净加载）**——不是在同一个实例上反复调
`strategy_config=` 覆盖：`StrategyPipeline._apply_config_override` 是深合并
语义，同一个实例上连续跑多个变体会让前一个变体的覆盖残留到下一个变体里，
这正是 `docs/decisions.md` 里"两组实验配置其实没变、调了半天才查到是没清理
基线"那次教训的同一类坑，这里从根源上避免（每个变体都是全新实例），不是
靠"记得清理"。

六个变体：
  baseline          生产现状：三态灯（红/黄/绿）× 三态风格（动量/中性/反转），
                    不改任何配置（除了下面统一显式写出的 drawdown_brake/
                    volatility_brake，取值就是生产默认值，写出来是为了每个
                    变体的覆盖都是完整、自解释的，不依赖"没写等于默认"）。
  no_stock          股票 sleeve 权重强制为 0（cap_stock_budget 恒返回空），
                    其余（行业ETF/低波）和 baseline 的选择逻辑完全一样，
                    只是不再给股票分配任何预算——省下的预算通过
                    combine_by_light 自己的 residual 回补机制流向低波。
  no_etf            行业ETF sleeve 权重强制为 0（IndustryEtfStrategy.select
                    恒返回空），同理，省下的预算流向低波。
  no_lowvol         低波 sleeve 权重强制为 0（LowVolatilityStrategy.select
                    恒返回空）——这里不会有"流向别处"的回补，省下的预算就是
                    空仓（现金），这正是"没有低波这个安全网会怎样"的真实
                    对照，不是另选一个标的顶替。
  constant_70_30    不用灯、不用风格：股票+行业ETF 的组合不管选出多少、不管
                    当天灯是什么颜色，永远整体缩放到占总仓位 70%，剩下 30%
                    永远给低波。同时关掉波动率刹车（账户净值回撤刹车已经按
                    用户要求整段删除，不是这里才关）——这是文章里"恒定 70%
                    风险仓 + 30% 低波"这种傻瓜配置的字面实现，不是灯控的
                    简化版，是完全不择时的基准线。
  simple_ma_timing  用沪深300收盘 vs 200日简单均线这一条二态规则（高于=绿、
                    低于=红，没有黄灯、没有5日确认、没有风格乘数）替换生产
                    的三态灯+风格判定，其余（equity_scale 的灯×风格表、
                    波动率刹车）都保持和 baseline 完全一样的配置——只
                    换"怎么判定该不该进攻"这一步，看换成更简单的规则是否
                    明显更差（如果不明显更差，说明现在这套三态+5日确认+
                    风格区分的复杂度没有换来对应的收益）。

用法：
  python -m zstock.strategy_management.script.marginal_contribution \
      --start 2023-01-02 --end 2026-11-13
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger(__name__)

OUT_ROOT = Path(__file__).resolve().parent / "output" / "marginal_contribution"

# 每个变体的 strategy_config 覆盖都写成完整、自解释的字典（不是只写"这个
# 变体要改的那一项"），避免跨变体复用默认值时产生歧义。
#
# 2026-12-12：账户净值回撤刹车（book_regime.drawdown_brake）已经按用户要求
# 整段删除（不根据账户自己的盈亏历史做判断），strategy_params.json 里不再
# 有这个键，这里也不再传——传一个已经不存在的键只会被当成未知配置忽略，
# 不会报错，但会误导读者以为这个机制还在。volatility_brake 现在生产默认
# enabled=true（用户要求打开），_BASE_BRAKES 显式写出这个默认值；
# constant_70_30 这个"完全不择时"的傻瓜基准仍然需要单独关掉它，否则就不是
# "完全不择时"了。
_BASE_BRAKES: Dict[str, Any] = {
    "book_regime": {"volatility_brake": {"enabled": True}}
}
_NO_BRAKES: Dict[str, Any] = {
    "book_regime": {"volatility_brake": {"enabled": False}}
}


def _state_for_grade_safe(grade: str) -> str:
    from zstock.strategy_management.pipeline import _state_for_grade

    return _state_for_grade(grade)


def _simple_ma_grade(index_closes: Optional[List[float]], window: int = 200) -> Optional[str]:
    """沪深300 最新收盘 vs 过去 window 天简单均值。历史不够返回 None，调用方
    回落到生产灯色，不能悄悄当成某个固定颜色。"""
    if not index_closes or len(index_closes) < window:
        return None
    tail = index_closes[-window:]
    ma = sum(tail) / len(tail)
    if ma <= 0:
        return None
    return "green" if index_closes[-1] > ma else "red"


def _constant_combine(risk_target: float):
    """恒定风险仓合成：stocks+industry 不管原始合计多少，整体缩放到
    risk_target，低波补满剩下的部分。忽略 grade（不会因为红灯就清仓）。"""
    from zstock.strategy_management.sleeve_combine import (
        _INDUSTRY,
        _add,
        _clean,
        _fill,
        is_stock,
    )

    def combine(grade, stocks, industry, low_vol):
        stock_w = {c: w for c, w in _clean(stocks).items() if is_stock(c)}
        etf_w = {c: w for c, w in _clean(industry).items() if c in _INDUSTRY}
        combined = {**stock_w, **etf_w}
        total = sum(combined.values())
        if total > 1e-12:
            scale = float(risk_target) / total
            risk_part = {c: w * scale for c, w in combined.items()}
        else:
            risk_part = {}
        used = sum(risk_part.values())
        residual = 1.0 - used
        out = dict(risk_part)
        _add(out, _fill(_clean(low_vol), residual))
        return _clean(out)

    return combine


class _Patcher:
    """统一管理一批 (目标对象, 属性名, 新值) 的打上/还原，避免每个变体手写
    try/finally 容易漏还原。"""

    def __init__(self) -> None:
        self._saved: List[tuple] = []

    def patch(self, obj: Any, name: str, value: Any) -> None:
        self._saved.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def restore(self) -> None:
        for obj, name, old in reversed(self._saved):
            setattr(obj, name, old)
        self._saved.clear()


def _apply_variant(patcher: _Patcher, variant: str) -> Dict[str, Any]:
    """按变体名打补丁，返回这个变体要用的完整 strategy_config 覆盖。"""
    import zstock.strategy_management.sleeve_combine as sleeve_combine
    from zstock.strategy_management.pipeline import StrategyPipeline
    from zstock.strategy_management.strategy_etf import IndustryEtfStrategy
    from zstock.strategy_management.strategy_low import LowVolatilityStrategy

    if variant == "baseline":
        return _BASE_BRAKES

    if variant == "no_stock":
        patcher.patch(sleeve_combine, "cap_stock_budget", lambda stocks, budget: {})
        return _BASE_BRAKES

    if variant == "no_etf":
        # 2026-12-13：真实 IndustryEtfStrategy.select 现在多了一个 protected
        # 关键字参数（最短持有期保护），调用方（pipeline.py）总是按关键字传
        # protected=...——这个 stub 必须接住它，否则会在真实回测里因为"意外
        # 的关键字参数"直接报错，不是悄悄退化成别的行为。
        async def select_none(self, trade_date=None, held=None, *, params=None, exclude=None, protected=None):
            return {}

        patcher.patch(IndustryEtfStrategy, "select", select_none)
        return _BASE_BRAKES

    if variant == "no_lowvol":
        async def select_none_low(self, trade_date=None, *, params=None, allow_gold=True, exclude=None):
            return {}

        patcher.patch(LowVolatilityStrategy, "select", select_none_low)
        return _BASE_BRAKES

    if variant == "constant_70_30":
        orig_targets = StrategyPipeline._targets_by_light

        async def force_green(self, trade_date, *, grade, state, results, **kwargs):
            results["market_grade"] = "green"
            results["raw_grade"] = str(grade or "yellow").lower()
            return await orig_targets(
                self, trade_date, grade="green", state=_state_for_grade_safe("green"),
                results=results, **kwargs,
            )

        patcher.patch(StrategyPipeline, "_targets_by_light", force_green)
        patcher.patch(sleeve_combine, "equity_budget", lambda grade, regime, table=None: 1.0)
        patcher.patch(sleeve_combine, "combine_by_light", _constant_combine(0.70))
        return _NO_BRAKES

    if variant == "simple_ma_timing":
        orig_targets = StrategyPipeline._targets_by_light

        async def simple_ma(self, trade_date, *, grade, state, results, **kwargs):
            raw = str(grade or "yellow").lower()
            simple = _simple_ma_grade(kwargs.get("index_closes"))
            use = simple if simple is not None else raw
            results["market_grade"] = use
            results["raw_grade"] = raw
            return await orig_targets(
                self, trade_date, grade=use, state=_state_for_grade_safe(use),
                results=results, **kwargs,
            )

        patcher.patch(StrategyPipeline, "_targets_by_light", simple_ma)
        return _BASE_BRAKES

    raise ValueError(f"未知变体: {variant}")


def _sleeve_avg_weights(holdings_log: List[Dict[str, Any]]) -> Dict[str, float]:
    from zstock.strategy_management.sleeve_combine import sleeve_of

    key_map = {"stock": "stock", "industry_etf": "etf", "low_vol_or_bond_or_gold": "lowvol"}
    rows = []
    for day in holdings_log:
        bucket = {"stock": 0.0, "etf": 0.0, "lowvol": 0.0}
        for h in day.get("holdings") or []:
            bucket[key_map[sleeve_of(str(h.get("code")))]] += float(h.get("weight") or 0.0)
        rows.append(bucket)
    if not rows:
        return {"stock": 0.0, "etf": 0.0, "lowvol": 0.0}
    df = pd.DataFrame(rows)
    return {k: float(df[k].mean()) for k in ("stock", "etf", "lowvol")}


def _pack(name: str, result) -> Dict[str, Any]:
    m = result.metrics
    return {
        "variant": name,
        "days": len(result.daily_returns),
        "total_return": float(m.get("total_return", 0.0)),
        "annualized_return": float(m.get("annualized_return", 0.0)),
        "annualized_vol": float(m.get("annualized_vol", 0.0)),
        "sharpe": float(m.get("sharpe", 0.0)),
        "max_drawdown": float(m.get("max_drawdown", 0.0)),
        "avg_turnover": float(m.get("avg_turnover", 0.0)),
        "total_cost": float(m.get("total_cost", 0.0)),
        "win_rate": float(m.get("win_rate", 0.0)),
        "avg_weight": _sleeve_avg_weights(result.holdings_log),
    }


async def main_async(
    start: str,
    end: str,
    variants: List[str],
    fee_rate: Optional[float],
    etf_fee_rate: Optional[float] = None,
) -> Path:
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.strategy_management.script.backtester import (
        Backtester,
        make_ohlcv_provider_from_dict,
    )

    await init_zstock_database()
    try:
        # 专门用一个干净实例加载一次 OHLCV；后面每个变体各自的 Backtester
        # 只复用这份 provider，不复用这个实例本身（配置独立，见模块 docstring）。
        # fee_rate/etf_fee_rate 都不传时，Backtester 自己从 strategy_params.
        # json 读真实的股票/ETF独立费率。
        loader = Backtester(fee_rate=fee_rate, etf_fee_rate=etf_fee_rate, initial_capital=10_000_000)
        logger.info("加载 OHLCV（%s ~ %s）...", start, end)
        await loader.run_real_data(
            start_date=start,
            end_date=end,
            use_precomputed_factors=True,
            rebalance_freq=10,
            save_outputs=False,
            verbose=False,
        )
        provider = make_ohlcv_provider_from_dict(loader._ohlcv_full)

        rows: List[Dict[str, Any]] = []
        for name in variants:
            bt = Backtester(fee_rate=fee_rate, etf_fee_rate=etf_fee_rate, initial_capital=10_000_000)
            # 2026-12-14 修复：Backtester._resolve_trade_dates 只认 self._ohlcv_full，
            # 不认 run() 的 ohlcv_provider 参数——每个变体的 bt 是全新实例，从不调用
            # run_real_data()（那是唯一会设置 _ohlcv_full 的地方），所以之前这里
            # 每个变体都会在"找不到交易日历"时静默回退成"周一到周五"（不排除春节/
            # 国庆），把假的零收益交易日混进 equity_curve/daily_returns，稀释了
            # 波动率估计、拉高了 annualized_return 的年化分母——Sharpe/年化收益
            # 都被系统性污染了，不是边界情况。实测过：2026-02-16~02-23（春节假期）
            # 这类整周假期会被当成6个额外的"零收益交易日"算进指标。直接复用
            # loader 已经验证过的真实交易日历（_ohlcv_full 本身就是 run_real_data
            # 查出来的真实 OHLCV，只包含真实交易日），不需要重新跑一次
            # run_real_data。
            bt._ohlcv_full = loader._ohlcv_full
            patcher = _Patcher()
            try:
                override = _apply_variant(patcher, name)
                logger.info("=== 变体 %s ===", name)
                result = await bt.run(
                    start_date=start,
                    end_date=end,
                    ohlcv_provider=provider,
                    rebalance_freq=10,
                    verbose=False,
                    use_precomputed_factors=True,
                    strategy_config=override,
                )
            finally:
                patcher.restore()
            packed = _pack(name, result)
            rows.append(packed)
            logger.info(
                "%s: 年化 %.2f%% 回撤 %.2f%% 夏普 %.3f 平均权重 股%.0f%% ETF%.0f%% 低波%.0f%%",
                name, packed["annualized_return"] * 100, packed["max_drawdown"] * 100,
                packed["sharpe"], packed["avg_weight"]["stock"] * 100,
                packed["avg_weight"]["etf"] * 100, packed["avg_weight"]["lowvol"] * 100,
            )
    finally:
        await close_zstock_database()

    out_dir = OUT_ROOT / f"{start}_{end}".replace("-", "")
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    baseline = next((r for r in rows if r["variant"] == "baseline"), None)
    lines = [f"# 边际贡献 / 灯控基准对比：{start} ~ {end}", ""]
    if baseline:
        lines.append(
            f"baseline 夏普 {baseline['sharpe']:.3f}，年化 {baseline['annualized_return']:.2%}，"
            f"最大回撤 {baseline['max_drawdown']:.2%}。下表其余各行和它对比。"
        )
        lines.append("")
    cols = [
        "variant", "annualized_return", "annualized_vol", "sharpe", "max_drawdown",
        "avg_turnover", "total_cost", "win_rate",
    ]
    lines.append("| " + " | ".join(cols) + " | Δsharpe(vs baseline) |")
    lines.append("|" + "---|" * (len(cols) + 1))
    for row in rows:
        d_sharpe = (row["sharpe"] - baseline["sharpe"]) if baseline else float("nan")
        cells = []
        for c in cols:
            v = row[c]
            if c == "variant":
                cells.append(str(v))
            elif c == "sharpe":
                cells.append(f"{v:.3f}")
            else:
                cells.append(f"{v:.2%}")
        lines.append("| " + " | ".join(cells) + f" | {d_sharpe:+.3f} |")
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info("写好 %s", out_dir)
    return out_dir


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="边际贡献 + 灯控基准对比")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    # 2026-12-12：不设默认值，缺省时 Backtester 自己从 strategy_params.json
    # 读真实的股票/ETF独立费率。
    parser.add_argument("--fee", type=float, default=None, help="股票单边佣金率，缺省读配置")
    parser.add_argument("--etf-fee", type=float, default=None, help="ETF单边佣金率，缺省读配置")
    parser.add_argument(
        "--variants",
        default="baseline,no_stock,no_etf,no_lowvol,constant_70_30,simple_ma_timing",
        help="逗号分隔，baseline 建议排第一个（后面变体的 Δsharpe 都和它比）",
    )
    args = parser.parse_args()
    variants = [v.strip() for v in args.variants.split(",") if v.strip()]
    asyncio.run(main_async(args.start, args.end, variants, args.fee, args.etf_fee))
    return 0


if __name__ == "__main__":
    sys.exit(main())
