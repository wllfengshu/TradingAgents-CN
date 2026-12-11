"""
Python 进程内夜跑调度（替代 Windows schtasks）。

随 Web API 启动；也可单独跑：
    python -m zstock.data_management.script.nightly_scheduler
    python -m zstock.data_management.script.nightly_scheduler --time 21:00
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

STATE_DIR = PROJECT_ROOT / "zstock" / "data_management" / "script" / "output" / "nightly"
STATE_PATH = STATE_DIR / "scheduler_state.json"
DEFAULT_HOUR = 21
DEFAULT_MINUTE = 0


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _parse_hhmm(value: str) -> Tuple[int, int]:
    parts = (value or "21:00").strip().split(":")
    hour = int(parts[0])
    minute = int(parts[1]) if len(parts) > 1 else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"非法时间: {value}")
    return hour, minute


def _next_run_at(hour: int, minute: int, after: Optional[datetime] = None) -> datetime:
    """下一个交易日的定点。周六、周日没有收盘，顺延到周一。"""
    base = after or _now()
    candidate = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= base:
        candidate = candidate + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate = candidate + timedelta(days=1)
    return candidate


class NightlyScheduler:
    """单例：enable/disable + 每日定点跑 nightly_pipeline。"""

    def __init__(self) -> None:
        self.enabled = True
        self.hour = DEFAULT_HOUR
        self.minute = DEFAULT_MINUTE
        self.last_run: Optional[str] = None
        self.last_status: Optional[str] = None
        self.last_message: str = ""
        self.next_run: Optional[str] = None
        self.running = False
        # 2026-12-11 新增：上次 _execute() 落盘的日志文件完整路径，不落盘
        # （进程重启后清空，这只是给 web 层"立即跑夜跑"那次 Job 详情用的，
        # 不是持久状态）。/api/jobs/scheduler/nightly 本身已经有独立的
        # _pick_nightly_log_path() 扫盘逻辑，这里是给 job_store.run() 的
        # job.result 补上同一份路径，不用再去翻日志文件才知道路径在哪。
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
            self.hour = int(data.get("hour", DEFAULT_HOUR))
            self.minute = int(data.get("minute", DEFAULT_MINUTE))
            self.last_run = data.get("last_run")
            self.last_status = data.get("last_status")
            self.last_message = str(data.get("last_message") or "")
            self.next_run = data.get("next_run")
            # 进程内 running 不会落盘；若状态文件仍是 running，说明上次进程被杀
            if self.last_status == "running":
                self.last_status = "error"
                self.last_message = "进程重启，上次夜跑已中断"
        except Exception as e:
            logger.warning("读取调度状态失败，使用默认: %s", e)
        if not self._recover_missed_run():
            self._recompute_next()
        self._save()

    def _recover_missed_run(self) -> bool:
        """进程重启时检测：上次记下的 next_run 已经过去，但那之后没有成功跑过
        （last_run 早于那个 next_run，或当时失败了）——说明进程在定点前就挂了，
        这一晚被整夜漏跑，状态文件却还显示"上次 ok"。

        不处理的话，接下来 _recompute_next() 会直接把 next_run 顺延到下一个
        交易日，当晚的同步 / 因子预计算 / 影子账就被静默跳过一整夜，没有任何
        报错也没有人会发现。这里只负责把 next_run 拉回"现在"立即补跑一次；
        如果补跑又失败，_execute() 会把状态标成 error 并触发告警，交给人工
        用 run_now() 重试，不在这里做无限重试（避免反复撞一个短期内起不来
        的下游服务）。

        返回 True 表示已经把 next_run 拉到"现在"：调用方（_load）不能再紧接着
        调用 _recompute_next()，否则它会看到 next_run == 当前时刻，判断"没有
        严格晚于现在"而把刚设好的补跑时间重新顺延掉。
        """
        if not self.enabled or not self.next_run:
            return False
        try:
            due = datetime.strptime(self.next_run, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return False
        now = _now()
        if due > now:
            return False
        ran_since = (
            bool(self.last_run)
            and self.last_status == "ok"
            and self.last_run >= self.next_run
        )
        if ran_since:
            return False
        logger.warning(
            "检测到夜跑错过定点 %s（last_status=%s），立即补跑而不是顺延到下一个交易日",
            self.next_run, self.last_status,
        )
        self.next_run = now.isoformat(sep=" ")
        return True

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
            "task_name": "ZStockNightlyPipeline",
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

    async def run_now(self, *, background: bool = False) -> Dict[str, Any]:
        """立即执行夜跑。

        background=True：只提交后台任务并立刻返回（Web「立即跑夜跑」用，避免 HTTP 一直转圈）。
        background=False：等流水线跑完再返回（CLI --run 用）。
        """
        if self.running:
            return {**self.status(), "message": "夜跑已在执行中", "accepted": False}
        if background:
            self.running = True
            self.last_run = _now().isoformat(sep=" ")
            self.last_status = "running"
            self.last_message = "已提交，后台执行中"
            self._save()
            asyncio.create_task(self._execute(claimed=True), name="zstock-nightly-run-now")
            await asyncio.sleep(0)
            return {**self.status(), "message": "已提交立即执行", "accepted": True}
        await self._execute()
        return {**self.status(), "accepted": True}

    async def _execute(self, *, claimed: bool = False) -> None:
        if not claimed:
            if self.running:
                return
            self.running = True
            self.last_run = _now().isoformat(sep=" ")
        self.last_status = "running"
        self.last_message = "nightly_pipeline 执行中"
        self._save()
        code = 1
        try:
            from zstock.common.logging_setup import attach_file_log
            from zstock.data_management.script.nightly_pipeline import _parse_args, run_nightly

            # Web 进程内不能 setup_logging（会拆掉 web_backend handler）；追加专用文件
            log_path = attach_file_log("nightly_pipeline")
            self.last_log_file = str(log_path)
            logger.info("夜跑日志文件: %s", log_path)
            args = _parse_args([])
            code = await run_nightly(args)
            self.last_status = "ok" if code == 0 else "error"
            if code == 0:
                self.last_message = "完成"
            else:
                # 2026-12-11 新增：之前失败只留"退出码 1"，看不出六步里具体
                # 哪一步、为什么——必须去翻当天完整日志文件才知道。run_nightly
                # 现在把失败原因挂在 args.errors 上（见 nightly_pipeline.py），
                # 这里拼成一行人能看懂的话。errors 为空（比如异常发生在
                # run_nightly 返回之后的收尾代码）时才退回旧的"退出码 N"。
                detail = "；".join(getattr(args, "errors", None) or [])
                self.last_message = detail or f"退出码 {code}"
        except Exception as e:
            self.last_status = "error"
            self.last_message = str(e)[:240]
            logger.exception("夜跑执行失败")
        finally:
            self.running = False
            self._recompute_next()
            self._save()
        if self.last_status == "error":
            # 夜跑失败不能只靠次日盘前体检才被发现——那是等 LLM 判断风险等级
            # 才可能推送，而且要等到第二天。这里当晚就直接推一条，发送本身
            # 失败也不影响调度状态。
            try:
                from zstock.monitor_management.alerts import send_alert_async

                await send_alert_async(
                    f"### 🚨 夜跑失败\n- 时间: {self.last_run}\n- 消息: {self.last_message}"
                )
            except Exception:
                logger.exception("夜跑失败告警发送异常")

    async def _loop(self) -> None:
        logger.info(
            "夜跑调度已启动 enabled=%s time=%02d:%02d next=%s",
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
        self._task = asyncio.create_task(self._loop(), name="zstock-nightly-scheduler")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None


scheduler = NightlyScheduler()


def main(argv: Optional[List[str]] = None) -> int:
    from zstock.common.logging_setup import setup_logging

    setup_logging(
        "nightly_scheduler",
        stamped=False,
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    p = argparse.ArgumentParser(description="ZStock Python 夜跑调度")
    p.add_argument("--time", default="21:00", help="每日运行时间 HH:MM")
    p.add_argument("--run-once", action="store_true", help="立即跑一次后退出")
    p.add_argument("--disable", action="store_true", help="禁用定时（仅写状态）")
    args = p.parse_args(argv)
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
