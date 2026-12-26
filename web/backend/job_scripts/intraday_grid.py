"""日内浮盈保护阈值网格。行情只加载一次，每组阈值重跑 2025-01-02 ~ 2026-11-18。

2026-12-08 起日内规则只剩浮盈保护（删掉了"持仓回撤"/"日内回撤"两个无差别止损，
intraday_backtest.py 的 A/B 证明它们净拖累收益、不防回撤）。这里只扫两个参数：
股票/行业 ETF 的 profit_activate_pct（浮盈多少开始武装）和 profit_dd（武装后
从峰值回撤多少就卖）。国债、黄金固定用 web/backend/config/intraday_risk.json 里的值，不扫。

结果写到项目根 output/intraday_grid/。每组跑完就追加 results.csv。
这是样本内搜索，不能把夏普最高的一行直接当成参数。

    python -m web.backend.job_scripts.intraday_grid
"""

from __future__ import annotations

import asyncio
import csv
import itertools
import logging
from pathlib import Path

from zstock.common.book_codes import (
    BOND,
    BOND30,
    BOND_FALLBACK,
    GOLD,
    INDUSTRY_ETFS,
    POLICY,
)
from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
from .intraday_book import RiskRow, RiskTable
from .intraday_backtest import load_context, replay

OUT = Path(__file__).resolve().parents[3] / "output" / "intraday_grid"
START = "2025-01-02"
END = "2026-11-18"

_ETF_NAMES = {
    "159928": "消费",
    "512010": "医药",
    "512880": "证券",
    "512660": "军工",
    "512400": "有色",
    "512480": "半导体",
    "515220": "煤炭",
    "561170": "绿色电力",
    "561360": "石油",
    "512800": "银行",  # 2026-12-13 起取代标普500，见 book_codes.py 的改动说明
}
_BOND_NAMES = {
    BOND: "十年国债",
    BOND_FALLBACK: "五年国债",
    BOND30: "三十年国债",
    POLICY: "政金债",
}

# 国债、黄金固定用 web/backend/config/intraday_risk.json 里已经定下的值，不扫。
# 2026-12-26 起国债不参与浮盈保护（enabled=False），网格也按同样口径关掉。
_BOND_FIXED = {"profit_activate_pct": 0.015, "profit_dd": 0.02}
_GOLD_FIXED = {"profit_activate_pct": 0.03, "profit_dd": 0.03}

# 股票、行业 ETF 用同一组（activate, profit_dd）扫，3*4=12 组。
_ACTIVATE = (0.03, 0.05, 0.08)
_PROFIT_DD = (0.02, 0.03, 0.04, 0.05)

_FIELDS = [
    "tag",
    "activate_pct", "profit_dd",
    "total_return", "max_dd", "sharpe",
    "ret_2025", "mdd_2025", "ret_2026", "mdd_2026",
    "risk_sells", "rebalance_sells",
]


def _row(name: str, settle: str, activate: float, pdd: float, code: str = "", enabled: bool = True) -> RiskRow:
    return RiskRow(
        name=name,
        settle=settle,
        profit_activate_pct=float(activate),
        profit_dd=float(pdd),
        limit_pct=0.10,
        code=code,
        enabled=enabled,
    )


def make_table(activate: float, pdd: float) -> RiskTable:
    codes = {}
    for code in INDUSTRY_ETFS:
        codes[code] = _row(_ETF_NAMES.get(code, code), "T1", activate, pdd, code)
    for code, name in _BOND_NAMES.items():
        codes[code] = _row(name, "T0", _BOND_FIXED["profit_activate_pct"], _BOND_FIXED["profit_dd"], code, enabled=False)
    codes[GOLD] = _row("黄金", "T0", _GOLD_FIXED["profit_activate_pct"], _GOLD_FIXED["profit_dd"], GOLD)
    return RiskTable(default=_row("股票", "T1", activate, pdd), codes=codes)


def _cases():
    for activate, pdd in itertools.product(_ACTIVATE, _PROFIT_DD):
        yield activate, pdd


def _record(tag: str, activate, pdd, played: dict) -> dict:
    stats = played["stats"]
    yearly = {row["year"]: row for row in stats.get("yearly") or []}
    reasons = played["reasons"]
    risk_sells = sum(n for name, n in reasons.items() if name != "调仓")
    y25 = yearly.get("2025") or {}
    y26 = yearly.get("2026") or {}
    return {
        "tag": tag,
        "activate_pct": activate if activate is not None else "",
        "profit_dd": pdd if pdd is not None else "",
        "total_return": stats.get("return"),
        "max_dd": stats.get("mdd"),
        "sharpe": stats.get("sharpe"),
        "ret_2025": y25.get("return"),
        "mdd_2025": y25.get("mdd"),
        "ret_2026": y26.get("return"),
        "mdd_2026": y26.get("mdd"),
        "risk_sells": risk_sells,
        "rebalance_sells": reasons.get("调仓", 0),
    }


def _write_summary(rows: list) -> None:
    base = next((r for r in rows if r["tag"] == "no_risk"), None)
    lines = [
        "# 日内浮盈保护阈值网格 2025-01-02 ~ 2026-11-18",
        "",
        "同一套 09:30 调仓，只改浮盈保护的激活线/给回线。5 分钟不复权，收盘价立即成交。",
        "国债固定激活 1.5%/给回 2%，黄金固定激活 3%/给回 3%，不扫。涨跌停都按 10%。",
        "网格是在这段行情里扫的。夏普最高的一行不能直接当参数。",
        "",
    ]
    if base:
        lines.append(
            f"日内卖出关掉：收益 {float(base['total_return']):.2%}，回撤 {float(base['max_dd']):.2%}，"
            f"夏普 {float(base['sharpe']):.2f}，2025 {float(base['ret_2025']):.2%}，2026 {float(base['ret_2026']):.2%}。"
        )
        lines.append("")
    ranked = [r for r in rows if r["tag"] != "no_risk" and r.get("sharpe") not in ("", None)]
    ranked.sort(key=lambda r: float(r["sharpe"]), reverse=True)
    if base and ranked:
        better = [
            r for r in ranked
            if float(r["total_return"]) > float(base["total_return"])
            and float(r["max_dd"]) > float(base["max_dd"])
        ]
        lines.append(f"共 {len(ranked)} 组阈值。收益和回撤同时好于「关掉日内卖出」的有 {len(better)} 组。")
        lines.append("")
    lines.append("| 标记 | 激活线 | 给回线 | 收益 | 回撤 | 夏普 | 2025 | 2026 | 风控卖出 | 调仓卖出 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    show = [r for r in rows if r["tag"] == "no_risk"] + ranked
    for r in show:
        def pct(key):
            val = r.get(key)
            return "" if val in ("", None) else f"{float(val):.2%}"
        def num(key):
            val = r.get(key)
            return "" if val in ("", None) else f"{float(val):.2f}"
        lines.append(
            f"| {r['tag']} | {pct('activate_pct')} | {pct('profit_dd')} | {pct('total_return')} | "
            f"{pct('max_dd')} | {num('sharpe')} | {pct('ret_2025')} | {pct('ret_2026')} | "
            f"{r['risk_sells']} | {r['rebalance_sells']} |"
        )
    (OUT / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


async def _go() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    csv_path = OUT / "results.csv"
    await init_zstock_database()
    try:
        ctx = await load_context(START, END)
        original = ctx.strategy.score_signals
        cache = {}

        async def _cached(trade_date: str):
            if trade_date not in cache:
                cache[trade_date] = await original(trade_date)
            src = cache[trade_date]
            out = src.copy()
            out.attrs = dict(getattr(src, "attrs", {}) or {})
            return out

        ctx.strategy.score_signals = _cached
        logging.getLogger("zstock").setLevel(logging.ERROR)
        cases = list(_cases())
        rows = []
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=_FIELDS)
            writer.writeheader()
            handle.flush()
            played = await replay(ctx, risk=False, verbose=False)
            base = _record("no_risk", None, None, played)
            rows.append(base)
            writer.writerow(base)
            handle.flush()
            print(
                f"GRID 0/{len(cases)} no_risk ret={base['total_return']:.4f} sharpe={base['sharpe']:.3f}",
                flush=True,
            )
            for i, (activate, pdd) in enumerate(cases, start=1):
                table = make_table(activate, pdd)
                try:
                    played = await replay(ctx, risk=True, table=table, verbose=False)
                    rec = _record(f"g{i:03d}", activate, pdd, played)
                except Exception as exc:
                    print(f"GRID {i}/{len(cases)} FAIL {exc}", flush=True)
                    continue
                rows.append(rec)
                writer.writerow(rec)
                handle.flush()
                print(
                    f"GRID {i}/{len(cases)} activate={activate:.2%} pdd={pdd:.2%} "
                    f"ret={rec['total_return']:.4f} mdd={rec['max_dd']:.4f} sharpe={rec['sharpe']:.3f}",
                    flush=True,
                )
            _write_summary(rows)
        print(f"GRID_DONE {len(rows)} rows -> {OUT / 'summary.md'}", flush=True)
    finally:
        await close_zstock_database()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(_go())
