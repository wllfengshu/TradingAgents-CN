"""对比两次逐年独立回测 CSV。"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
BASE = ROOT / "yearly_independent" / "baseline_pre_etf_ma20_cluster_20261218.csv"
NEW = ROOT / "yearly_independent_post_etf_20261218" / "yearly_independent.csv"
NIGHT = ROOT / "night_bt_baseline_20261213" / "summary.json"


def main() -> int:
    if not NEW.exists():
        print(f"缺少新结果: {NEW}")
        return 1
    old = pd.read_csv(BASE if BASE.exists() else ROOT / "yearly_independent" / "yearly_independent.csv")
    new = pd.read_csv(NEW)
    old = old.set_index("year")
    new = new.set_index("year")
    rows = []
    for y in sorted(set(old.index) & set(new.index)):
        o, n = old.loc[y], new.loc[y]
        rows.append(
            {
                "year": int(y),
                "ret_old": float(o["total_return"]),
                "ret_new": float(n["total_return"]),
                "ret_diff_pp": (float(n["total_return"]) - float(o["total_return"])) * 100,
                "ann_old": float(o["annualized_return"]),
                "ann_new": float(n["annualized_return"]),
                "mdd_old": float(o["max_drawdown"]),
                "mdd_new": float(n["max_drawdown"]),
                "mdd_diff_pp": (float(n["max_drawdown"]) - float(o["max_drawdown"])) * 100,
                "sharpe_old": float(o["sharpe"]),
                "sharpe_new": float(n["sharpe"]),
                "cost_old": float(o["total_cost"]),
                "cost_new": float(n["total_cost"]),
            }
        )
    df = pd.DataFrame(rows)
    out = NEW.parent / "vs_baseline_pre_etf.md"
    lines = [
        "# 逐年独立回测对比（改前 vs ETF MA20出场+主题簇）",
        "",
        "基线: `baseline_pre_etf_ma20_cluster_20261218.csv`（改 ETF 规则前的 yearly_independent）",
        "新跑: `yearly_independent_post_etf_20261218/`",
        "",
        "口径: 每年净值从 1.0 重置；2026 截止 2026-11-13。",
        "",
        df.round(4).to_string(index=False),
        "",
    ]
    out.write_text("\n".join(lines), encoding="utf-8")
    csv_out = NEW.parent / "vs_baseline_pre_etf.csv"
    df.to_csv(csv_out, index=False)
    print(df.to_string())
    print(f"\nWrote {out} and {csv_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
