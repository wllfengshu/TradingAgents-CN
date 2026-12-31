"""
旧夜跑调度（已废弃，仅保留类供历史测试与状态机参考）。

2026-12-16 起 7 个定时任务统一由 Web API 进程内的
``web/backend/job_scripts/`` 调度；本模块的 CLI 与那个调度器共用同一份
``scheduler_state.json``，同时运行会双触发、互写状态。因此 main() 只打印
弃用提示，不再启动常驻循环。手工补跑/改时间请用：

    python -m web.backend.job_scripts.nightly_2000 --run-once
    python -m web.backend.job_scripts.nightly_2000 --time 20:00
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

STATE_DIR = output_dir("nightly")
STATE_PATH = STATE_DIR / "scheduler_state.json"
DEFAULT_HOUR = 20
DEFAULT_MINUTE = 0


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _parse_hhmm(value: str) -> Tuple[int, int]:
    parts = (value or "20:00").strip().split(":")
    hour = int(parts[0])
    minute = int(parts[1]) if len(parts) > 1 else 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"非法时间: {value}")
    return hour, minute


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
            logger.error("读取调度状态失败，使用默认: %s", e)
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
        logger.error(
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
            log_path = attach_file_log("nightly_scheduler")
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
    """已废弃：拒绝启动，避免与 Web 进程内的调度器双触发、互写 state。"""
    print(
        "nightly_scheduler 已废弃：7 个定时任务由 Web API 进程内的 "
        "web/backend/job_scripts/ 统一调度。\n"
        "本 CLI 与新调度器共用同一份 scheduler_state.json，同时运行会重复跑夜跑、"
        "互相覆盖状态。\n"
        "手工补跑：python -m web.backend.job_scripts.nightly_2000 --run-once\n"
        "改时间/禁用：python -m web.backend.job_scripts.nightly_2000 "
        "--time 20:00 / --disable",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
