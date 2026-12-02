"""连续样本上寻找年化 >= 10% 且最大回撤不深于 20% 的结构方案。

一次只跑一个 2020-01-02 至 2026-11-13 的回测。达标就停。
不改 3% 灯带宽、5 日最短持有、排名缓冲和 10%→20% 刹车的数字。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT = Path(__file__).resolve().parent / "output" / "opt_search"
START = "2020-01-02"
END = "2026-11-13"
ANN_MIN = 0.10
DD_LIMIT = -0.20

OBJECTIVE = {
    "sample": f"{START} ~ {END}，一条连续净值，不是每年单独从头跑",
    "pass": "年化收益 >= 10%，且最大回撤不深于 -20%",
    "why": (
        "当前 120 日刹车的连续样本大约年化 10.5%、最大回撤 -35%。"
        "把峰值改成历史最高后，回撤接近 20%，年化掉到 0 附近。"
        "2025/2026 的盈亏都在绿灯股票仓：大跌当天止损卖不掉刚买的票，"
        "收盘又按排名补进下一批。这次只切断这种补票。"
    ),
    "not_tuned": ["trend_band", "green_min_hold_days", "green_rank_hold_buffer", "drawdown 10%到20%的阈值"],
}

SCHEMES = [
    {"id": "lock", "book_regime": {"stock_sleeve_lock": True}},
    {
        "id": "lock_flat",
        "book_regime": {"stock_sleeve_lock": True, "sleeve_lock_drops_industry": True},
    },
    {
        "id": "lock_sector",
        "book_regime": {"stock_sleeve_lock": True, "sector_name_cap": 2},
    },
    {
        "id": "lock_yellow",
        "book_regime": {"stock_sleeve_lock": True, "yellow_same_rank": True},
    },
    {
        "id": "lock_all",
        "book_regime": {
            "stock_sleeve_lock": True,
            "sector_name_cap": 2,
            "yellow_same_rank": True,
        },
    },
    {
        "id": "lock5",
        "book_regime": {"stock_sleeve_lock": True, "stock_sleeve_lock_pct": -0.05},
    },
    {
        "id": "lock_nobrake",
        "book_regime": {
            "stock_sleeve_lock": True,
            "drawdown_brake": {"enabled": False},
        },
    },
    {
        "id": "lock_flat_nobrake",
        "book_regime": {
            "stock_sleeve_lock": True,
            "sleeve_lock_drops_industry": True,
            "drawdown_brake": {"enabled": False},
        },
    },
]


def _results_path() -> Path:
    return OUT / "results.json"


def _load_results() -> dict:
    path = _results_path()
    if not path.exists():
        return {"objective": OBJECTIVE, "target_ann": ANN_MIN, "target_mdd": DD_LIMIT, "runs": []}
    return json.loads(path.read_text(encoding="utf-8"))


def _save_results(payload: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    _results_path().write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _hit(row: dict) -> bool:
    ann = row.get("annualized_return")
    mdd = row.get("max_drawdown")
    if ann is None or mdd is None:
        return False
    return float(ann) >= ANN_MIN and float(mdd) >= DD_LIMIT


async def _run_scheme(scheme: dict) -> dict:
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.strategy_management.script.backtester import Backtester

    started = datetime.now().isoformat(timespec="seconds")
    row = {
        "id": scheme["id"],
        "override": scheme,
        "started_at": started,
        "status": "running",
    }
    await init_zstock_database()
    try:
        bt = Backtester()
        result = await bt.run_real_data(
            START,
            END,
            use_precomputed_factors=True,
            output_dir=f"output/opt_search/{scheme['id']}",
            verbose=False,
            strategy_config=scheme,
        )
        metrics = result.metrics or {}
        yearly = _yearly(result.daily_returns, result.equity_curve)
        row.update(
            {
                "status": "ok",
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "annualized_return": metrics.get("annualized_return"),
                "total_return": metrics.get("total_return"),
                "max_drawdown": metrics.get("max_drawdown"),
                "sharpe": metrics.get("sharpe"),
                "total_cost": metrics.get("total_cost"),
                "yearly": yearly,
            }
        )
        row["hit"] = _hit(row)
    except Exception as exc:
        row.update(
            {
                "status": "failed",
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "error": f"{type(exc).__name__}: {exc}",
                "hit": False,
            }
        )
    finally:
        try:
            await close_zstock_database()
        except Exception:
            pass
    return row


def _yearly(daily_returns, equity_curve) -> list:
    import pandas as pd

    rets = daily_returns.copy()
    rets.index = pd.to_datetime(rets.index)
    equity = equity_curve.copy()
    equity.index = pd.to_datetime(equity.index)
    rows = []
    for year, part in rets.groupby(rets.index.year):
        total = float((1.0 + part).prod() - 1.0)
        curve = equity[equity.index.year == int(year)]
        peak = curve.cummax()
        mdd = float((curve / peak - 1.0).min()) if len(curve) else 0.0
        n = int(len(part))
        ann = (1.0 + total) ** (252.0 / n) - 1.0 if n else 0.0
        rows.append(
            {
                "year": int(year),
                "days": n,
                "total_return": total,
                "annualized_return": ann,
                "max_drawdown": mdd,
            }
        )
    return rows


def _orchestrate() -> int:
    payload = _load_results()
    payload["objective"] = OBJECTIVE
    done = {row.get("id") for row in payload.get("runs", []) if row.get("status") in ("ok", "failed")}
    if any(row.get("hit") for row in payload.get("runs", [])):
        print("already hit target")
        return 0
    _save_results(payload)
    for scheme in SCHEMES:
        if scheme["id"] in done:
            continue
        print(f"START {scheme['id']} {datetime.now().isoformat(timespec='seconds')}", flush=True)
        proc = subprocess.run(
            [sys.executable, "-u", str(Path(__file__).resolve()), "--scheme", scheme["id"]],
            cwd=str(ROOT),
            check=False,
        )
        payload = _load_results()
        print(f"END {scheme['id']} exit={proc.returncode}", flush=True)
        if any(row.get("hit") for row in payload.get("runs", [])):
            print("TARGET HIT", flush=True)
            return 0
        if proc.returncode != 0:
            print(f"scheme process failed: {scheme['id']}", flush=True)
    print("NO SCHEME HIT THE TARGET", flush=True)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scheme", default="")
    args = parser.parse_args()
    if not args.scheme:
        return _orchestrate()
    scheme = next(item for item in SCHEMES if item["id"] == args.scheme)
    row = asyncio.run(_run_scheme(scheme))
    payload = _load_results()
    payload["runs"] = [item for item in payload.get("runs", []) if item.get("id") != row["id"]]
    payload["runs"].append(row)
    _save_results(payload)
    print(json.dumps({k: row.get(k) for k in ("id", "status", "annualized_return", "max_drawdown", "hit", "error")}, ensure_ascii=False))
    return 0 if row.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
