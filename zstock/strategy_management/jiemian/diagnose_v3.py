"""V3 持仓诊断。不改规则。行业归属是当前申万名单，只用于解释，不用于选股。"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from zstock.data_management.db.connection import close_storage, fetch_all
from zstock.strategy_management.jiemian.backtest_cs import (  # noqa: E402
    add_features,
    eligible,
    load_prices,
    pick,
)

OUT = Path(__file__).resolve().parent / "out_2024_2026"


def main() -> int:
    px = add_features(load_prices("2023-06-01", "2026-12-31", drop_st=True))
    names = pd.DataFrame(fetch_all("select code, name from stock_info"))
    names["code"] = names["code"].astype(str)
    ind = pd.DataFrame(
        fetch_all(
            """
            select m.code, s.sector_name
            from sector_members m
            join sector s on s.sector_code = m.sector_code and s.source = m.source
            where m.source = 'stockdb' and s.sector_type = 'sw_1'
            """
        )
    )
    if not ind.empty:
        ind["code"] = ind["code"].astype(str)
        ind = ind.drop_duplicates("code")

    dates = sorted(pd.Timestamp(d) for d in px.trade_date.unique())
    month_ends = []
    for i, day in enumerate(dates):
        if day.strftime("%Y-%m-%d") < "2024-01-01":
            continue
        if i + 1 < len(dates) and dates[i + 1].month != day.month:
            month_ends.append(day)
    if dates[-1] not in month_ends:
        month_ends.append(dates[-1])

    rows = []
    for day in month_ends:
        snap = px[px.trade_date == day]
        codes = pick("V3", snap)
        for code in codes:
            rows.append({"signal_date": day.strftime("%Y-%m-%d"), "code": code})
    hold = pd.DataFrame(rows).merge(names, on="code", how="left")
    if not ind.empty:
        hold = hold.merge(ind, on="code", how="left")
    hold.to_csv(OUT / "v3_month_end_holdings.csv", index=False)

    print("months", hold.signal_date.nunique(), "rows", len(hold))
    if "sector_name" in hold.columns:
        share = hold.sector_name.fillna("未知").value_counts(normalize=True).head(8)
        print("industry share")
        print(share.to_string())
    top = hold.code.value_counts().head(15)
    print("most held")
    for code, n in top.items():
        name = names.loc[names.code == code, "name"]
        label = name.iloc[0] if len(name) else ""
        print(code, label, int(n))

    # 最近一个信号日的 30 只
    last = hold[hold.signal_date == hold.signal_date.max()]
    print("last", hold.signal_date.max())
    print(last[["code", "name"]].to_string(index=False))
    close_storage()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
