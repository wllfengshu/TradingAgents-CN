"""盘尾避险调试入口：核心逻辑在 tail_hedge.py，生产由 intraday_0930 的 14:55~14:59 避险窗口拍触发。

原 14:56 独立盘尾任务已并入 9:15~14:59 盘中任务；本模块仅保留供手工调试与
旧引用兼容（方式与 noon_1400.py 一致）：

    python -m web.backend.job_scripts.tail_1456 --run-once
    python -m web.backend.job_scripts.tail_1456 --time 14:55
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
from .tail_hedge import (
    run_tail_hedge_async,
    should_run_tail_hedge,
)

# 测试与旧引用：报告格式与触发窗口函数从 core 模块重导出
from .tail_hedge import (  # noqa: F401
    _format_tail_detail,
    _tail_report_text,
    _write_tail_report,
)

__all__ = [
    "run_tail_hedge_async",
    "should_run_tail_hedge",
    "_format_tail_detail",
    "_tail_report_text",
    "_write_tail_report",
]


async def _run_async(*, now: Optional[datetime] = None) -> Dict[str, Any]:
    """独立调试执行体：自建 executor 并轮询回报（生产路径由盘中任务传入 executor）。"""
    executor = _new_executor()
    return await run_tail_hedge_async(executor, now=now, poll_reports=True)


def run(*, now: Optional[datetime] = None) -> Dict[str, Any]:
    from zstock.monitor_management.event_log import event_source

    _load_env()
    with event_source("trading_tail"):
        return run_async_with_isolated_db(lambda: _run_async(now=now))


_CLI_HHMM = default_hhmm("tail", (14, 55))
scheduler = JobScheduler(
    key="tail",
    task_name="ZStockTailHedgeCLI",
    cn_name="盘尾避险(调试入口)",
    hour=_CLI_HHMM[0], minute=_CLI_HHMM[1],
    log_name="trading_tail",
    executor=run,
)


def main(argv=None) -> int:
    return run_standalone(
        scheduler,
        description="ZStock 盘尾避险（调试入口，生产由盘中任务 14:55 最后一拍触发）",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
