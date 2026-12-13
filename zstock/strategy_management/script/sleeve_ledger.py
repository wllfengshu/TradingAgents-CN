"""分腿记账：同一次连续回测里，把股票 / 行业ETF / 低波三个 sleeve 的逐日贡献、
换手、成本拆开，各自按和整份回测报告完全相同的公式（直接复用
`Backtester._compute_metrics`）算一套年化/波动/夏普/回撤/换手/成本/胜率，再和
合成后的总曲线放在一张表里对比。

不是重新设计一套归因算法：三条 sleeve 曲线用的毛收益（`stock_day_ret` /
`etf_day_ret` / `lowvol_day_ret`）和换手/成本（`stock_turnover`/`etf_turnover`/
`lowvol_turnover`/`stock_cost_pct`/`etf_cost_pct`/`lowvol_cost_pct`）都是
`backtester.py` 2026-12-12 分腿记账改动里逐日累加出来的真实数字，不是本脚本
另算的近似值。本脚本只做两件事：① 把这些已经记好账的列，各自复利成一条净值
曲线；② 调用生产代码自己的 `_compute_metrics` 算指标，确保这里算出来的夏普/
回撤和"如果单独只跑这个 sleeve"用的是同一套口径，不是另一套可能不一致的公式。

四条曲线的"合成"不是另外复利出来的，直接取 `result.equity_curve`/`result.
metrics`——回测本身的总账本。股票/ETF/低波三条是"这个 sleeve 对总账本的贡献，
扣掉这个 sleeve 自己的成本"复利出来的曲线，不是"如果只投这个 sleeve 100%
仓位"的曲线——低波 sleeve 本身是被动填坑、权重完全不由自己决定，用绝对收益
横向比较三条曲线没有意义（低波某年"赚得少"可能只是因为那年股票仓位高、
留给它的钱少），这也是为什么本脚本同时输出每个 sleeve 的平均权重：解读
"年化收益"这一列时，必须同时看对应的"平均权重"这一列。

用法：
  python -m zstock.strategy_management.script.sleeve_ledger \
      --start 2023-01-02 --end 2026-11-13 --precomputed

输出：
  zstock/strategy_management/script/output/sleeve_ledger/<label>/
    sleeve_ledger.csv    四行（股票/行业ETF/低波/合成）× 指标列
    sleeve_ledger.md     同一份数据的可读报告
    trades_with_sleeves.csv  原始逐日分腿记录（供进一步分析）
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger(__name__)

SLEEVES = ("stock", "etf", "lowvol")
_SLEEVE_LABEL = {"stock": "股票", "etf": "行业ETF", "lowvol": "低波", "combined": "合成"}
_REQUIRED_COLUMNS = [
    f"{s}_{suffix}"
    for s in SLEEVES
    for suffix in ("day_ret", "turnover", "cost_pct")
]

OUT_ROOT = Path(__file__).resolve().parent / "output" / "sleeve_ledger"


def _sleeve_curve(trades: pd.DataFrame, sleeve: str) -> Dict[str, Any]:
    """某个 sleeve 的日收益/换手/成本序列，净值从 1.0 起复利。

    净收益 = 当天该 sleeve 的毛贡献 - 当天该 sleeve 自己的成本占比；两者单位
    一致（都是相对总账户净值的比例），backtester.py 逐日记账本来就是这么定义的，
    这里只是相减，不是另一套单位换算。
    """
    gross = trades[f"{sleeve}_day_ret"].astype(float).reset_index(drop=True)
    cost = trades[f"{sleeve}_cost_pct"].astype(float).reset_index(drop=True)
    turnover = trades[f"{sleeve}_turnover"].astype(float).reset_index(drop=True)
    net = gross - cost
    equity = (1.0 + net).cumprod()
    equity.index = trades["trade_date"].astype(str).reset_index(drop=True)
    drawdown = equity / equity.cummax() - 1.0
    return {
        "equity_curve": equity,
        "daily_returns": net,
        "gross_returns": gross,
        "turnover": turnover.tolist(),
        "costs": cost.tolist(),
        "drawdown_curve": drawdown,
        "rebalance_count": int((turnover > 1e-9).sum()),
    }


def _avg_sleeve_weights(holdings_log: List[Dict[str, Any]]) -> Dict[str, float]:
    """逐日持仓按 sleeve_of 汇总权重，取全区间平均——解读年化收益必须配合这个
    平均权重一起看（低波权重小的年份，低波自己的年化不能直接和股票比）。
    """
    from zstock.strategy_management.sleeve_combine import sleeve_of

    _KEY = {"stock": "stock", "industry_etf": "etf", "low_vol_or_bond_or_gold": "lowvol"}
    rows = []
    for day in holdings_log:
        bucket = {"stock": 0.0, "etf": 0.0, "lowvol": 0.0}
        for h in day.get("holdings") or []:
            key = _KEY[sleeve_of(str(h.get("code")))]
            bucket[key] += float(h.get("weight") or 0.0)
        rows.append(bucket)
    if not rows:
        return {s: 0.0 for s in SLEEVES}
    df = pd.DataFrame(rows)
    return {s: float(df[s].mean()) for s in SLEEVES}


async def run(
    start: str,
    end: str,
    *,
    precomputed: bool,
    fee_rate: Optional[float],
    etf_fee_rate: Optional[float],
    rebalance_freq: int,
    label: str,
) -> Path:
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.strategy_management.script.backtester import Backtester

    await init_zstock_database()
    try:
        # fee_rate/etf_fee_rate 都不传（None）时，Backtester 自己从
        # strategy_params.json 读真实费率（股票/ETF各自独立），不强行
        # 统一成同一个数。
        bt = Backtester(fee_rate=fee_rate, etf_fee_rate=etf_fee_rate, initial_capital=10_000_000)
        logger.info("跑分腿记账回测: %s ~ %s（precomputed=%s）", start, end, precomputed)
        result = await bt.run_real_data(
            start_date=start,
            end_date=end,
            use_precomputed_factors=precomputed,
            rebalance_freq=rebalance_freq,
            save_outputs=False,
            verbose=True,
        )
    finally:
        await close_zstock_database()

    trades = pd.DataFrame(result.trades)
    missing = [c for c in _REQUIRED_COLUMNS if c not in trades.columns]
    if missing:
        raise RuntimeError(
            f"trades 缺少分腿记账字段（确认 backtester.py 的分腿记账改动已生效）: {missing}"
        )

    avg_weight = _avg_sleeve_weights(result.holdings_log)

    rows: List[Dict[str, Any]] = []
    for sleeve in SLEEVES:
        curve = _sleeve_curve(trades, sleeve)
        m = Backtester._compute_metrics(
            curve["equity_curve"],
            curve["daily_returns"],
            curve["gross_returns"],
            curve["turnover"],
            curve["costs"],
            curve["rebalance_count"],
            curve["drawdown_curve"],
        )
        rows.append({"sleeve": _SLEEVE_LABEL[sleeve], "avg_weight": avg_weight[sleeve], **m})

    combined = dict(result.metrics)
    rows.append({"sleeve": _SLEEVE_LABEL["combined"], "avg_weight": 1.0, **combined})

    df = pd.DataFrame(rows)
    out_dir = OUT_ROOT / label
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "sleeve_ledger.csv"
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    trades.to_csv(out_dir / "trades_with_sleeves.csv", index=False, encoding="utf-8-sig")

    cols = [
        "sleeve", "avg_weight", "total_return", "annualized_return", "annualized_vol",
        "sharpe", "max_drawdown", "avg_turnover", "total_cost", "win_rate",
    ]
    real_fee = float(bt.fee_rate)
    real_etf_fee = float(bt.etf_fee_rate)
    lines = [
        f"# 分腿记账：{start} ~ {end}",
        "",
        f"初始资金 1000 万，股票单边佣金 {real_fee:.4%}，ETF单边佣金 {real_etf_fee:.4%}，"
        f"每 {rebalance_freq} 个交易日评估再平衡。",
        "",
        "股票/行业ETF/低波三行是“这个 sleeve 对总账本的贡献，扣掉这个 sleeve 自己的成本”",
        "复利出来的曲线，不是单独 100% 仓位这个 sleeve 的曲线——低波权重小的年份，",
        "它的年化看起来低不代表信号差，要配合 avg_weight 一起看。合成行直接是整份",
        "回测的总账本（和逐年回测报告上的数字是同一个计算，不是本脚本重新算的）。",
        "",
        "| " + " | ".join(cols) + " |",
        "|" + "---|" * len(cols),
    ]
    for _, row in df.iterrows():
        cells = []
        for c in cols:
            v = row.get(c, "")
            if c == "sleeve":
                cells.append(str(v))
            elif isinstance(v, (int, float, np.floating, np.integer)):
                cells.append(f"{float(v):.4%}" if c not in ("sharpe",) else f"{float(v):.3f}")
            else:
                cells.append(str(v))
        lines.append("| " + " | ".join(cells) + " |")
    (out_dir / "sleeve_ledger.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    logger.info("写好 %s", out_dir)
    return out_dir


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="分腿记账：四条曲线各自的完整绩效指标")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--precomputed", action="store_true", default=True)
    parser.add_argument("--no-precomputed", dest="precomputed", action="store_false")
    # 2026-12-12：不设默认值，留空（None）时 Backtester 自己从
    # strategy_params.json 读真实的股票/ETF独立费率，不再在这里硬编码一个
    # 和生产配置脱节的旧数字。显式传 --fee 时（比如想测费率敏感性），
    # 不传 --etf-fee 则两者统一用这个值（和 Backtester 的回落规则一致）。
    parser.add_argument("--fee", type=float, default=None, help="股票单边佣金率，缺省读配置")
    parser.add_argument("--etf-fee", type=float, default=None, help="ETF单边佣金率，缺省读配置")
    parser.add_argument("--rebalance-freq", type=int, default=10)
    parser.add_argument("--label", default=None, help="输出子目录名，默认用起止日期")
    args = parser.parse_args()
    label = args.label or f"{args.start}_{args.end}".replace("-", "")
    asyncio.run(
        run(
            args.start,
            args.end,
            precomputed=args.precomputed,
            fee_rate=args.fee,
            etf_fee_rate=args.etf_fee,
            rebalance_freq=args.rebalance_freq,
            label=label,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
