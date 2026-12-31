"""
旧盘前体检调度（已废弃，仅保留类供历史测试与状态机参考）。

2026-12-16 起 7 个定时任务统一由 Web API 进程内的
``web/backend/job_scripts/`` 调度；本模块的 CLI 与那个调度器共用同一份
``scheduler_state.json``，同时运行会双触发、互写状态。因此 main() 只打印
弃用提示，不再启动常驻循环。手工补跑/改时间请用：

    python -m web.backend.job_scripts.premarket_0800 --run-once
    python -m web.backend.job_scripts.premarket_0800 --time 08:00
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger(__name__)

from zstock.common.logging_setup import output_dir

STATE_DIR = output_dir("premarket")
STATE_PATH = STATE_DIR / "scheduler_state.json"
DEFAULT_HOUR = 8
DEFAULT_MINUTE = 0


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _parse_hhmm(value: str) -> Tuple[int, int]:
    parts = (value or "08:00").strip().split(":")
    hour = int(parts[0])
    minute = int(parts[1]) if len(parts) > 1 else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"非法时间: {value}")
    return hour, minute


def _default_hhmm() -> Tuple[int, int]:
    try:
        from zstock.common.config.strategy_config import load_strategy_params

        schedule_time = str(
            (load_strategy_params().get("premarket_review") or {}).get("schedule_time")
            or "08:00"
        )
        return _parse_hhmm(schedule_time)
    except Exception:
        return DEFAULT_HOUR, DEFAULT_MINUTE


def _next_run_at(hour: int, minute: int, after: Optional[datetime] = None) -> datetime:
    """下一个交易日的定点。是否开市只看 trade_calendar。"""
    from zstock.common.utils.common_utils import trading_day_status

    base = after or _now()
    candidate = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= base:
        candidate = candidate + timedelta(days=1)
    for _ in range(40):
        status = trading_day_status(candidate.date().isoformat())
        if status is True:
            return candidate
        if status is None:
            raise RuntimeError(f"交易日历未覆盖 {candidate.date().isoformat()}")
        candidate = candidate + timedelta(days=1)
    raise RuntimeError("40 天内没有交易日")


class PremarketScheduler:
    """单例：enable/disable + 每日定点跑盘前体检。"""

    def __init__(self) -> None:
        self.enabled = True
        self.hour, self.minute = _default_hhmm()
        self.last_run: Optional[str] = None
        self.last_status: Optional[str] = None
        self.last_message: str = ""
        self.next_run: Optional[str] = None
        self.running = False
        # 2026-12-11 新增：同 nightly_scheduler.py 的 last_log_file——给
        # web 层"立即跑盘前"/monitor:premarket_scheduler 试跑这两条触发
        # 路径的 job.result 补上日志文件路径，不落盘，进程重启清空。
        self.last_log_file: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        self._load()

    def _load(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if not STATE_PATH.is_file():
            self._recompute_next()
            self._save()
            return
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            self.enabled = bool(data.get("enabled", True))
            self.hour = int(data.get("hour", self.hour))
            self.minute = int(data.get("minute", self.minute))
            self.last_run = data.get("last_run")
            self.last_status = data.get("last_status")
            self.last_message = str(data.get("last_message") or "")
            self.next_run = data.get("next_run")
        except Exception as e:
            logger.error("读取调度状态失败，使用默认: %s", e)
        self._recompute_next()
        self._save()

    def _save(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            "enabled": self.enabled,
            "hour": self.hour,
            "minute": self.minute,
            "last_run": self.last_run,
            "last_status": self.last_status,
            "last_message": self.last_message,
            "next_run": self.next_run,
        }
        STATE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _recompute_next(self) -> None:
        if not self.enabled:
            self.next_run = None
            return
        nxt = _next_run_at(self.hour, self.minute)
        if self.next_run:
            try:
                saved = datetime.strptime(self.next_run, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                saved = None
            if saved and saved > _now() and saved >= nxt:
                return
        self.next_run = nxt.isoformat(sep=" ")

    def status(self) -> Dict[str, Any]:
        if self.running:
            st = "Running"
        elif not self.enabled:
            st = "Disabled"
        else:
            st = "Ready"
        return {
            "task_name": "ZStockPremarketReview",
            "exists": True,
            "backend": "python",
            "enabled": self.enabled,
            "status": st,
            "next_run": self.next_run,
            "last_run": self.last_run,
            "last_status": self.last_status,
            "last_message": self.last_message,
            "schedule": f"{self.hour:02d}:{self.minute:02d}",
        }

    def set_enabled(self, enabled: bool) -> Dict[str, Any]:
        self.enabled = bool(enabled)
        self._recompute_next()
        self._save()
        return self.status()

    def set_time(self, hour: int, minute: int) -> Dict[str, Any]:
        self.hour = int(hour)
        self.minute = int(minute)
        self._recompute_next()
        self._save()
        return self.status()

    async def run_now(self) -> Dict[str, Any]:
        if self.running:
            return {**self.status(), "message": "盘前体检已在执行中"}
        await self._execute()
        return self.status()

    async def _execute(self) -> None:
        self.running = True
        self.last_run = _now().isoformat(sep=" ")
        self.last_status = "running"
        self.last_message = "premarket_review 执行中"
        self._save()
        try:
            from zstock.common.logging_setup import attach_file_log
            from zstock.monitor_management.script.premarket_review import run

            # 2026-12-11 新增：premarket_review.run() 本身不落盘日志——只有
            # 脚本的 main()（CLI 直接跑）才调 _setup_logging()，走这条 Web
            # 调度路径（定点 08:00/手动「立即跑盘前」）之前完全没有专属日志
            # 文件，Web 页面「调度日志预览」的完整路径只能指向旧的/不存在
            # 的文件。和 nightly_scheduler._execute() 同一个模式：Web 进程内
            # 不能 setup_logging（会拆掉 web_backend handler），用
            # attach_file_log 追加一份 logs/premarket_scheduler/<日期>.log。
            log_path = attach_file_log("premarket_scheduler")
            self.last_log_file = str(log_path)
            logger.info("盘前体检日志文件: %s", log_path)
            result = await asyncio.to_thread(run)
            risk = (result.get("analysis") or {}).get("risk_level")
            self.last_status = "ok"
            self.last_message = f"完成 risk_level={risk} pushed={result.get('pushed')}"
        except Exception as e:
            self.last_status = "error"
            self.last_message = str(e)[:240]
            logger.exception("盘前体检执行失败")
        finally:
            self.running = False
            self._recompute_next()
            self._save()

    async def _loop(self) -> None:
        logger.info(
            "盘前体检调度已启动 enabled=%s time=%02d:%02d next=%s",
            self.enabled,
            self.hour,
            self.minute,
            self.next_run,
        )
        while True:
            try:
                if self.enabled and not self.running and self.next_run:
                    due = datetime.strptime(self.next_run, "%Y-%m-%d %H:%M:%S")
                    if _now() >= due:
                        await self._execute()
            except Exception:
                logger.exception("调度循环异常")
            await asyncio.sleep(20)

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="zstock-premarket-scheduler")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None


scheduler = PremarketScheduler()


def main(argv: Optional[List[str]] = None) -> int:
    """已废弃：拒绝启动，避免与 Web 进程内的调度器双触发、互写 state。"""
    print(
        "premarket_scheduler 已废弃：7 个定时任务由 Web API 进程内的 "
        "web/backend/job_scripts/ 统一调度。\n"
        "本 CLI 与新调度器共用同一份 scheduler_state.json，同时运行会重复体检、"
        "重复推企微、互相覆盖状态。\n"
        "手工补跑：python -m web.backend.job_scripts.premarket_0800 --run-once\n"
        "改时间/禁用：python -m web.backend.job_scripts.premarket_0800 "
        "--time 08:00 / --disable",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
