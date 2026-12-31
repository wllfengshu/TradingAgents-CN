"""Out-of-sample check of frozen parameter variants. Does not change production config."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT.parent / "param_check_2024_2026"
REPO = ROOT.parents[3]
PYTHON = REPO / ".venv" / "Scripts" / "python.exe"
JOBS = [
    name
    for name in (SRC / "jobs.txt").read_text(encoding="utf-8").split()
    if name not in {"sectors3", "sectors6"}
]
WORKERS = 2


def done(name: str) -> bool:
    out = ROOT / f"out_{name}"
    return out.is_dir() and any(out.glob("backtest_curve_*.csv"))


def launch(name: str) -> subprocess.Popen:
    out = ROOT / f"out_{name}"
    out.mkdir(parents=True, exist_ok=True)
    log = open(ROOT / f"log_{name}.txt", "w", encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["ZSTOCK_OHLCV_CONCURRENCY"] = "3"
    cmd = [
        str(PYTHON),
        "-u",
        "-m",
        "zstock.strategy_management.script.backtester",
        "--start",
        "2020-01-02",
        "--end",
        "2023-12-29",
        "--precomputed",
        "--params",
        str(SRC / f"{name}.json"),
        "--output",
        f"param_check_2020_2023/out_{name}",
    ]
    print(f"START {name}", flush=True)
    proc = subprocess.Popen(cmd, cwd=str(REPO), env=env, stdout=log, stderr=subprocess.STDOUT)
    proc._log = log  # type: ignore[attr-defined]
    return proc


def main() -> int:
    pending = [name for name in JOBS if not done(name)]
    print(f"pending {len(pending)} / {len(JOBS)}", flush=True)
    running: dict[str, subprocess.Popen] = {}
    failed = []
    while pending or running:
        while pending and len(running) < WORKERS:
            name = pending.pop(0)
            running[name] = launch(name)
        time.sleep(5)
        finished = []
        for name, proc in running.items():
            code = proc.poll()
            if code is None:
                continue
            proc._log.close()  # type: ignore[attr-defined]
            ok = code == 0 and done(name)
            print(f"DONE {name} code={code} ok={ok}", flush=True)
            if not ok:
                failed.append(name)
            finished.append(name)
        for name in finished:
            running.pop(name)
    print("FAILED" if failed else "ALL_OK", ",".join(failed), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
