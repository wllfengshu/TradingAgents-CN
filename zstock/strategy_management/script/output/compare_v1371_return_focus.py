"""v1.37.1 收益导向 vs 改前基线 vs 全开风控版。"""
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent
BASE = ROOT / "yearly_independent" / "baseline_pre_etf_ma20_cluster_20261218.csv"
RISK = ROOT / "yearly_independent_post_etf_20261218" / "yearly_independent.csv"
NEW = ROOT / "yearly_independent_v1371_return_focus" / "yearly_independent.csv"

def _load(p: Path) -> pd.DataFrame:
    return pd.read_csv(p).set_index("year")

def main() -> None:
    if not NEW.exists():
        raise SystemExit(f"缺少: {NEW}")
    b, r, n = _load(BASE), _load(RISK), _load(NEW)
    rows = []
    for y in sorted(n.index):
        row = {"year": int(y)}
        if y in b.index:
            row["base_ret_%"] = round(b.loc[y, "total_return"] * 100, 2)
            row["base_mdd_%"] = round(b.loc[y, "max_drawdown"] * 100, 2)
        if y in r.index:
            row["risk_ret_%"] = round(r.loc[y, "total_return"] * 100, 2)
        row["v1371_ret_%"] = round(n.loc[y, "total_return"] * 100, 2)
        row["v1371_mdd_%"] = round(n.loc[y, "max_drawdown"] * 100, 2)
        if y in b.index:
            row["vs_base_pp"] = round((n.loc[y, "total_return"] - b.loc[y, "total_return"]) * 100, 2)
        if y in r.index:
            row["vs_risk_pp"] = round((n.loc[y, "total_return"] - r.loc[y, "total_return"]) * 100, 2)
        rows.append(row)
    df = pd.DataFrame(rows)
    out = NEW.parent / "compare_three_way.csv"
    df.to_csv(out, index=False)
    print(df.to_string(index=False))
    print(f"\nWrote {out}")

if __name__ == "__main__":
    main()
