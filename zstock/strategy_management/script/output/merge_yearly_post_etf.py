"""合并 2020 与新跑的 2021-2026，并生成 vs 基线对比。"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
Y2020 = ROOT / "yearly_independent_post_etf_20261218" / "yearly_independent.csv"
YREST = ROOT / "yearly_independent_post_etf_2021_2026" / "yearly_independent.csv"
BASE = ROOT / "yearly_independent" / "baseline_pre_etf_ma20_cluster_20261218.csv"
OUT_DIR = ROOT / "yearly_independent_post_etf_20261218"
FULL = OUT_DIR / "yearly_independent_full.csv"


def main() -> None:
    parts = []
    if Y2020.exists():
        parts.append(pd.read_csv(Y2020))
    if YREST.exists():
        parts.append(pd.read_csv(YREST))
    if not parts:
        raise SystemExit("无结果 CSV")
    full = pd.concat(parts, ignore_index=True).drop_duplicates(subset=["year"]).sort_values("year")
    full.to_csv(FULL, index=False)
    full.to_csv(OUT_DIR / "yearly_independent.csv", index=False)
    old = pd.read_csv(BASE).set_index("year")
    new = full.set_index("year")
    rows = []
    for y in sorted(set(old.index) & set(new.index)):
        o, n = old.loc[y], new.loc[y]
        rows.append(
            {
                "year": int(y),
                "ret_old_%": round(float(o["total_return"]) * 100, 2),
                "ret_new_%": round(float(n["total_return"]) * 100, 2),
                "ret_diff_pp": round((float(n["total_return"]) - float(o["total_return"])) * 100, 2),
                "mdd_old_%": round(float(o["max_drawdown"]) * 100, 2),
                "mdd_new_%": round(float(n["max_drawdown"]) * 100, 2),
                "mdd_diff_pp": round((float(n["max_drawdown"]) - float(o["max_drawdown"])) * 100, 2),
                "sharpe_old": round(float(o["sharpe"]), 3),
                "sharpe_new": round(float(n["sharpe"]), 3),
            }
        )
    df = pd.DataFrame(rows)
    cmp = OUT_DIR / "vs_baseline_pre_etf.csv"
    df.to_csv(cmp, index=False)
    md = OUT_DIR / "vs_baseline_pre_etf.md"
    md.write_text(
        "# 逐年独立回测：改前 vs 改后\n\n"
        "改后含：低波黄金方案A + ETF持有侧MA20(2日) + 主题簇≤2\n\n"
        + df.to_markdown(index=False)
        + "\n",
        encoding="utf-8",
    )
    print(df.to_string(index=False))
    print(f"\nWrote {FULL}, {cmp}, {md}")


if __name__ == "__main__":
    main()
