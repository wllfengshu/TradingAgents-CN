"""上线验收：单段连续复利回测 + 书面门槛 PASS/FAIL。

与 `run_yearly_independent`（每年净值重置）不同，本脚本用**一条净值曲线**计算
全区间年化收益与最大回撤，作为发版前验收口径。

用法（在项目根目录 E:/TradingAgents-CN）：
    python zstock/strategy_management/script/launch_acceptance.py
    python zstock/strategy_management/script/launch_acceptance.py --end 2026-11-13

退出码：0 = PASS，1 = FAIL 或未达标，2 = 运行错误。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_STRATEGY_PARAMS = PROJECT_ROOT / "zstock" / "common" / "config" / "strategy_params.json"
_DEFAULT_END = "2026-11-13"
_DEFAULT_START = "2020-01-02"

logger = logging.getLogger(__name__)


@dataclass
class AcceptanceThresholds:
    min_annualized_return: float = 0.10
    max_drawdown: float = -0.20  # 更深于 -20% 为 FAIL（更负）


@dataclass
class AcceptanceVerdict:
    pass_: bool
    checks: List[Dict[str, Any]]
    metrics: Dict[str, float]
    strategy_version: str
    start: str
    end: str


def _load_strategy_meta() -> Dict[str, Any]:
    with open(_STRATEGY_PARAMS, "r", encoding="utf-8") as f:
        return json.load(f)


def _evaluate(metrics: Dict[str, float], t: AcceptanceThresholds) -> AcceptanceVerdict:
    ann = float(metrics.get("annualized_return", 0.0))
    mdd = float(metrics.get("max_drawdown", 0.0))
    checks = [
        {
            "id": "annualized_return",
            "required": f">= {t.min_annualized_return:.0%}",
            "actual": ann,
            "pass": ann >= t.min_annualized_return - 1e-12,
        },
        {
            "id": "max_drawdown",
            "required": f">= {t.max_drawdown:.0%} (回撤不超过 {abs(t.max_drawdown):.0%})",
            "actual": mdd,
            "pass": mdd >= t.max_drawdown - 1e-12,
        },
    ]
    passed = all(c["pass"] for c in checks)
    cfg = _load_strategy_meta()
    return AcceptanceVerdict(
        pass_=passed,
        checks=checks,
        metrics={k: float(v) for k, v in metrics.items() if isinstance(v, (int, float))},
        strategy_version=str(cfg.get("version", "?")),
        start="",
        end="",
    )


def _write_reports(
    out_dir: Path,
    verdict: AcceptanceVerdict,
    *,
    summary_text: str,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    bt_cfg = (_load_strategy_meta().get("backtest") or {})
    payload = {
        "pass": verdict.pass_,
        "strategy_version": verdict.strategy_version,
        "start": verdict.start,
        "end": verdict.end,
        "slippage_buy_bps": float(bt_cfg.get("slippage_buy_bps", 0.0)),
        "slippage_low_vol_bps": float(bt_cfg.get("slippage_low_vol_bps", 0.0)),
        "checks": verdict.checks,
        "metrics": verdict.metrics,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }
    (out_dir / "acceptance_summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    lines = [
        "# 上线验收报告（连续复利）",
        "",
        f"- 结果: **{'PASS' if verdict.pass_ else 'FAIL'}**",
        f"- 策略版本: {verdict.strategy_version}",
        f"- 区间: {verdict.start} ~ {verdict.end}",
        f"- 生成时间: {payload['generated_at']}",
        "",
        "## 门槛",
        "",
    ]
    for c in verdict.checks:
        flag = "OK" if c["pass"] else "FAIL"
        if c["id"] == "annualized_return":
            lines.append(
                f"- [{flag}] 年化收益 {c['actual']:.2%} （要求 {c['required']}）"
            )
        else:
            lines.append(
                f"- [{flag}] 最大回撤 {c['actual']:.2%} （要求 {c['required']}）"
            )
    lines.extend(["", "## 回测摘要", "", "```", summary_text.strip(), "```", ""])
    (out_dir / "acceptance_report.md").write_text("\n".join(lines), encoding="utf-8")
    (out_dir / "acceptance_report.txt").write_text(
        f"{'PASS' if verdict.pass_ else 'FAIL'}  {verdict.start}~{verdict.end}  "
        f"ann={verdict.metrics.get('annualized_return', 0):.2%}  "
        f"mdd={verdict.metrics.get('max_drawdown', 0):.2%}\n",
        encoding="utf-8",
    )


async def run_acceptance(
    start: str,
    end: str,
    thresholds: AcceptanceThresholds,
    *,
    use_precomputed: bool,
    output_dir: Path,
    verbose: bool,
) -> int:
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.strategy_management.script.backtester import Backtester

    cfg = _load_strategy_meta()
    bt_section = cfg.get("backtest") or {}
    capital = float(bt_section.get("initial_capital", 10_000_000))

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = output_dir / f"launch_acceptance_{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(_STRATEGY_PARAMS, run_dir / "strategy_params_snapshot.json")

    await init_zstock_database()
    try:
        bt = Backtester(initial_capital=capital)
        result = await bt.run_real_data(
            start_date=start,
            end_date=end,
            use_precomputed_factors=use_precomputed,
            save_outputs=True,
            output_dir=str(run_dir / "backtest"),
            verbose=verbose,
        )
    except Exception:
        logger.exception("连续回测失败")
        return 2
    finally:
        await close_zstock_database()

    verdict = _evaluate(result.metrics, thresholds)
    verdict.start = start
    verdict.end = end
    summary = result.summary()
    _write_reports(run_dir, verdict, summary_text=summary)

    print(summary)
    print()
    print(f"验收: {'PASS' if verdict.pass_ else 'FAIL'}  →  {run_dir}")
    for c in verdict.checks:
        print(f"  - {c['id']}: {c['actual']:.4%}  ({'OK' if c['pass'] else 'FAIL'})")
    return 0 if verdict.pass_ else 1


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="上线验收：连续复利回测")
    parser.add_argument("--start", default=_DEFAULT_START)
    parser.add_argument("--end", default=_DEFAULT_END, help="数据截止日，默认 2026-11-13")
    parser.add_argument(
        "--min-annualized",
        type=float,
        default=0.10,
        help="最低年化收益（小数），默认 0.10",
    )
    parser.add_argument(
        "--max-drawdown",
        type=float,
        default=-0.20,
        help="最大回撤下限（负数），默认 -0.20 表示回撤不能超过 20%",
    )
    parser.add_argument(
        "--no-precomputed",
        action="store_true",
        help="不用预计算因子（更慢）",
    )
    parser.add_argument(
        "--output-dir",
        default=str(Path(__file__).resolve().parent / "output"),
        help="验收报告根目录",
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="减少回测日志")
    args = parser.parse_args()

    thresholds = AcceptanceThresholds(
        min_annualized_return=float(args.min_annualized),
        max_drawdown=float(args.max_drawdown),
    )
    return asyncio.run(
        run_acceptance(
            args.start,
            args.end,
            thresholds,
            use_precomputed=not args.no_precomputed,
            output_dir=Path(args.output_dir),
            verbose=not args.quiet,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
