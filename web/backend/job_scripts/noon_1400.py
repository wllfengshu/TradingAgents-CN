"""午盘撤挂 CLI：逻辑在 noon_resubmit.py，由 intraday_0930 在 14:00 一拍自动触发。

保留本模块供测试与手工调试：
    python -m web.backend.job_scripts.noon_1400 --run-once
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from ._base import (
    JobScheduler,
    _load_env,
    _new_executor,
    default_hhmm,
    run_async_with_isolated_db,
    run_standalone,
)
from .noon_resubmit import (
    _next_noon_seq,
    run_noon_resubmit_async,
)

# 测试与旧引用
from .noon_resubmit import (  # noqa: F401
    _NOON_DETAIL_LABELS,
    _format_noon_detail,
    _log_noon_details,
    _noon_limit_price,
    should_run_noon_resubmit,
)

__all__ = [
    "run_noon_resubmit_async",
    "_next_noon_seq",
    "_NOON_DETAIL_LABELS",
    "_format_noon_detail",
    "_log_noon_details",
    "_noon_limit_price",
    "should_run_noon_resubmit",
]


async def _run_async(*, now: Optional[datetime] = None) -> Dict[str, Any]:
    executor = _new_executor()
    return await run_noon_resubmit_async(executor, now=now, poll_reports=True)


def run(*, now: Optional[datetime] = None) -> Dict[str, Any]:
    from zstock.monitor_management.event_log import event_source

    _load_env()
    with event_source("trading_noon"):
        return run_async_with_isolated_db(lambda: _run_async(now=now))


_CLI_HHMM = default_hhmm("noon", (14, 0))
scheduler = JobScheduler(
    key="noon",
    task_name="ZStockNoonResubmitCLI",
    cn_name="14:00午盘撤挂(调试)",
    hour=_CLI_HHMM[0],
    minute=_CLI_HHMM[1],
    log_name="trading_noon",
    executor=run,
)


def main(argv=None) -> int:
    return run_standalone(
        scheduler,
        description="ZStock 午盘撤挂（调试入口，生产由盘中 14:00 一拍触发）",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
