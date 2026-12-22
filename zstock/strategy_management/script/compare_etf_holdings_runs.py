"""对比两次 launch_acceptance 回测 holdings 里的行业 ETF（非理论推演）。

默认：1.37.1+风格（20261218_180222） vs 1.38.0（20261221_120344）。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zstock.common.book_codes import INDUSTRY_ETFS
from zstock.common.utils.common_utils import normalize_code

ETF = {normalize_code(c) for c in INDUSTRY_ETFS}


def load_holdings(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["code"] = df["code"].map(lambda x: normalize_code(str(x)))
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    return df


def daily_etf(df: pd.DataFrame, start: str, end: str):
    sub = df[
        (df["trade_date"] >= start)
        & (df["trade_date"] <= end)
        & (df["code"].isin(ETF))
        & (df["weight"] > 1e-4)
    ]
    codes, weights = {}, {}
    for d, g in sub.groupby("trade_date"):
        codes[d] = set(g["code"])
        weights[d] = dict(zip(g["code"], g["weight"]))
    return codes, weights


def compare(old_h: Path, new_h: Path, start: str, end: str) -> str:
    old = load_holdings(old_h)
    new = load_holdings(new_h)
    oS, oW = daily_etf(old, start, end)
    nS, nW = daily_etf(new, start, end)
    days = sorted(set(oS) | set(nS))
    lines = [f"区间 {start} ~ {end}，交易日 {len(days)}"]
    stats = dict(
        same_codes=0,
        same_codes_weight_gt2pp=0,
        diff_codes_both_on=0,
        old_empty_new_on=0,
        old_on_new_empty=0,
    )
    sum_o, sum_n = [], []
    for d in days:
        a, b = oS.get(d, set()), nS.get(d, set())
        if not a and b:
            stats["old_empty_new_on"] += 1
        elif a and not b:
            stats["old_on_new_empty"] += 1
        elif a == b and a:
            stats["same_codes"] += 1
            wo, wn = sum(oW[d].values()), sum(nW[d].values())
            sum_o.append(wo)
            sum_n.append(wn)
            if abs(wo - wn) > 0.02:
                stats["same_codes_weight_gt2pp"] += 1
        elif a and b:
            stats["diff_codes_both_on"] += 1
    lines.append(f"  标的相同: {stats['same_codes']} 天")
    lines.append(f"    其中总权重差>2pp: {stats['same_codes_weight_gt2pp']} 天")
    if sum_o:
        lines.append(
            f"    标的相同时 Σ行业ETF权重 均值 old={pd.Series(sum_o).mean():.3f} new={pd.Series(sum_n).mean():.3f}"
        )
    lines.append(f"  两边都有、标的不同: {stats['diff_codes_both_on']} 天")
    lines.append(f"  仅新版有行业ETF: {stats['old_empty_new_on']} 天")
    lines.append(f"  仅旧版有行业ETF: {stats['old_on_new_empty']} 天")
    return "\n".join(lines)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--old", required=True, help="backtest_holdings_*.csv 有风格 run")
    p.add_argument("--new", required=True, help="现网 run")
    p.add_argument("--start", default="2024-01-02")
    p.add_argument("--end", default="2026-11-13")
    args = p.parse_args()
    print(compare(Path(args.old), Path(args.new), args.start, args.end))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
