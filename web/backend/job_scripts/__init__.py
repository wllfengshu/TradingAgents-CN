"""ZStock 5 个定时调度 + 3 个调试 CLI 的入口（每个 job 一个独立可运行脚本）。

    job_scripts/premarket_0800.py    08:00 盘前体检
    job_scripts/intraday_0930.py     09:15~14:59 盘中（9:15 集合竞价报单 + 9:25/9:30 补发
                                     + 每分钟浮盈保护 + 14:00 撤挂 + 14:55~14:59 盘尾避险）
    job_scripts/postmarket_1800.py   18:00 盘后复盘（AI 分析 → 企微 → 报告）
    job_scripts/nightly_2000.py      20:00 夜间计算（六步流水线）
    job_scripts/morning_0927.py      早盘集合竞价调试 CLI（生产逻辑在 intraday + morning_auction）
    job_scripts/noon_1400.py         午盘撤挂调试 CLI（生产逻辑在 intraday + noon_resubmit）
    job_scripts/tail_1456.py         盘尾避险调试 CLI（生产逻辑在 intraday + tail_hedge）

Web API 启动时从本模块 start/stop 全部 4 个调度单例；routers/jobs.py 按 key 取对应
单例。每个脚本也可以独立 `python -m web.backend.job_scripts.<name> --run-once`。

早盘集合竞价（原 9:15）、午盘撤挂（14:00）、盘尾避险（原 14:56）均已并入盘中任务：
三者保留调试 CLI / 内核模块供手工与测试调用，但不再作为独立常驻调度注册
（不在 TRADING_KEYS / ALL_SCHEDULERS）。
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

from ._base import JobScheduler, _parse_hhmm

_schedulers: Dict[str, JobScheduler] = {}


def _ensure_all() -> Dict[str, JobScheduler]:
    if not _schedulers:
        from .premarket_0800 import scheduler as premarket_scheduler
        from .intraday_0930 import scheduler as intraday_scheduler
        from .postmarket_1800 import scheduler as postmarket_scheduler
        from .nightly_2000 import scheduler as nightly_scheduler

        _schedulers.update({
            "nightly": nightly_scheduler,
            "premarket": premarket_scheduler,
            "intraday": intraday_scheduler,
            "postmarket": postmarket_scheduler,
        })
    return _schedulers


# 交易时段有独立路由与常驻调度的任务。早盘集合竞价/午盘撤挂/盘尾避险已并入 intraday。
TRADING_KEYS = ("intraday", "postmarket")


def get_scheduler(key: str) -> JobScheduler:
    all_sched = _ensure_all()
    if key not in TRADING_KEYS:
        raise KeyError(f"未知交易任务: {key}")
    return all_sched[key]


def premarket_parse_hhmm(value: str) -> Tuple[int, int]:
    from .premarket_0800 import DEFAULT_HOUR, DEFAULT_MINUTE

    return _parse_hhmm(value, (DEFAULT_HOUR, DEFAULT_MINUTE))


def _parse_hhmm_nightly(value: str) -> Tuple[int, int]:
    from .nightly_2000 import _parse_hhmm_nightly as _parse

    return _parse(value)


def __getattr__(name: str) -> Any:
    if name in ("ALL_SCHEDULERS", "SCHEDULERS"):
        all_sched = _ensure_all()
        if name == "ALL_SCHEDULERS":
            return all_sched
        return {k: all_sched[k] for k in TRADING_KEYS}
    if name.endswith("_scheduler"):
        key = name[: -len("_scheduler")]
        all_sched = _ensure_all()
        if key in all_sched:
            return all_sched[key]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "JobScheduler", "_parse_hhmm", "_parse_hhmm_nightly",
    "premarket_scheduler", "intraday_scheduler",
    "postmarket_scheduler", "nightly_scheduler",
    "SCHEDULERS", "ALL_SCHEDULERS", "get_scheduler",
    "premarket_parse_hhmm",
]
