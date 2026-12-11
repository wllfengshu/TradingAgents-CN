"""
Python 进程内盘前体检调度，和 nightly_scheduler.py 是同一个模式（抄过来改的，
这个包目前没有通用的多任务调度器可以复用，两个调度器各自是独立单例）。

随 Web API 启动；也可单独跑：
    python -m zstock.monitor_management.script.premarket_scheduler
    python -m zstock.monitor_management.script.premarket_scheduler --time 08:30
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

STATE_DIR = Path(__file__).resolve().parent / "output"
STATE_PATH = STATE_DIR / "scheduler_state.json"
DEFAULT_HOUR = 8
DEFAULT_MINUTE = 30


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _parse_hhmm(value: str) -> Tuple[int, int]:
    parts = (value or "08:30").strip().split(":")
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
            or "08:30"
        )
        return _parse_hhmm(schedule_time)
    except Exception:
        return DEFAULT_HOUR, DEFAULT_MINUTE


def _next_run_at(hour: int, minute: int, after: Optional[datetime] = None) -> datetime:
    """下一个交易日的定点。周六、周日没有开盘，顺延到周一。"""
    base = after or _now()
    candidate = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= base:
        candidate = candidate + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate = candidate + timedelta(days=1)
    return candidate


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
            logger.warning("读取调度状态失败，使用默认: %s", e)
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
            # 调度路径（定点 21:00/手动「立即跑盘前」）之前完全没有专属日志
            # 文件，Web 页面「调度日志预览」的完整路径只能指向旧的/不存在
            # 的文件。和 nightly_scheduler._execute() 同一个模式：Web 进程内
            # 不能 setup_logging（会拆掉 web_backend handler），用
            # attach_file_log 追加一份 logs/premarket_review/<日期>.log。
            log_path = attach_file_log("premarket_review")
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
    from zstock.common.logging_setup import setup_logging

    setup_logging(
        "premarket_scheduler",
        stamped=False,
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    p = argparse.ArgumentParser(description="ZStock 盘前体检调度")
    p.add_argument("--time", default=None, help="每日运行时间 HH:MM（默认读 strategy_params.json）")
    p.add_argument("--run-once", action="store_true", help="立即跑一次后退出")
    p.add_argument("--disable", action="store_true", help="禁用定时（仅写状态）")
    args = p.parse_args(argv)
    if args.time:
        hour, minute = _parse_hhmm(args.time)
        scheduler.set_time(hour, minute)
    if args.disable:
        scheduler.set_enabled(False)
        print(scheduler.status())
        return 0
    scheduler.set_enabled(True)
    if args.run_once:
        return 0 if asyncio.run(scheduler.run_now()).get("last_status") == "ok" else 1

    async def _serve():
        scheduler.start()
        while True:
            await asyncio.sleep(3600)

    asyncio.run(_serve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
