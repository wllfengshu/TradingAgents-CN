"""20:00 夜间计算任务：每天定点跑全市场同步 / 因子预计算 / 影子账等六步流水线。

日志：logs/nightly_pipeline/<执行当晚日期>.log。影子账：MongoDB zstock_shadow_snapshots（trade_date 为下一工作日）
（按最新行情日算策略，见 nightly_pipeline._run_shadow）。

执行体调用 nightly_pipeline.run_nightly；调度器行为与旧 nightly_scheduler.py
完全一致：漏跑补偿（进程重启时若错过定点不会静默顺延，而是立即补跑一次）、
失败直接推企微告警、state 文件用原路径、run_now 支持 background 提交。

独立运行：
    python -m web.backend.job_scripts.nightly_2000 --run-once
    python -m web.backend.job_scripts.nightly_2000 --time 20:00
    python -m web.backend.job_scripts.nightly_2000          # 常驻定点调度
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from ._base import (
    NIGHTLY_STATE_PATH,
    StepFailures,
    _STOP_WAIT_SECONDS,
    JobScheduler,
    _now,
    _parse_hhmm,
    apply_scheduled_result,
    default_hhmm,
    run_async_with_isolated_db,
    run_standalone,
    write_task_report,
)

logger = logging.getLogger(__name__)

# 默认时间来自 strategy_params.json 的 trading_schedule（首次生成 state 时生效）
DEFAULT_HOUR, DEFAULT_MINUTE = default_hhmm("nightly", (20, 0))

# 告警是网络 I/O：收口（running=False/落盘/唤醒 stop）之后才发，且带严格超时，
# 避免企微卡住把调度状态长期粘在 running。
_ALERT_SEND_TIMEOUT_SECONDS = 10.0


def _parse_hhmm_nightly(value: str) -> Tuple[int, int]:
    """旧 nightly_scheduler._parse_hhmm 的签名（单参数），供 Web 路由复用。"""
    return _parse_hhmm(value, (DEFAULT_HOUR, DEFAULT_MINUTE))


class NightlyScheduler(JobScheduler):
    """夜跑调度器：漏跑补偿 + 退出码解释 + 失败告警 + background 提交。"""

    def __init__(self) -> None:
        # 另一进程持锁执行时，本进程只读跟随其状态（不永久设置 running=True，
        # 否则锁释放后本进程调度循环会被自己的 running 永久挡住）。
        self._live_elsewhere = False
        super().__init__(
            key="nightly",
            task_name="ZStockNightlyPipeline",
            cn_name="20:00夜间计算任务",
            hour=DEFAULT_HOUR, minute=DEFAULT_MINUTE,
            log_name="nightly_pipeline",
            executor=self._noop_executor,
            state_path=NIGHTLY_STATE_PATH,
        )
        # 跨事件循环/线程的收口信号：stop() 用它等待夜跑执行体结束。
        self._exec_done_event = threading.Event()
        self._exec_done_event.set()
        self._bg_task: Optional[asyncio.Task] = None

    @staticmethod
    def _noop_executor() -> Dict[str, Any]:
        # 夜跑走重写的 _execute，不用基类的 executor 通道。
        return {"status": "ok"}

    @staticmethod
    def _other_process_running() -> bool:
        """另一个存活进程是否正持有夜跑锁（即夜跑正在执行）。"""
        try:
            from zstock.data_management.script.nightly_pipeline_lock import (
                active_lock_holder,
            )

            holder = active_lock_holder()
        except Exception as e:
            logger.debug("检查夜跑锁持有者失败，按未持有处理: %s", e)
            return False
        return bool(holder and holder != os.getpid())

    def _load(self) -> None:
        # 与基类一致地读状态，但额外做漏跑补偿。
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if not self.state_path.is_file():
            self._recompute_next()
            self._save()
            return
        live_elsewhere = False
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.enabled = bool(data.get("enabled", True))
            self.hour = int(data.get("hour", self.hour))
            self.minute = int(data.get("minute", self.minute))
            self.last_run = data.get("last_run")
            self.last_status = data.get("last_status")
            self.last_message = str(data.get("last_message") or "")
            self.next_run = data.get("next_run")
            if self.last_status == "running":
                # 另一个进程正在跑（夜跑锁仍被存活进程持有）时，import 本模块
                # / CLI --help / 测试不能把它的状态改写成「进程重启」并落盘，
                # 否则会把正在执行中的任务状态直接覆盖坏。
                # 注意：不能把本进程的 self.running 永久置 True，否则等对方结束后
                # 本进程调度循环会被自己的 running 一直挡住、定时夜跑永不触发。
                if self._other_process_running():
                    live_elsewhere = True
                    self._live_elsewhere = True
                    logger.info(
                        "检测到夜跑正在另一进程执行（pipeline.lock 持有中），"
                        "本次仅读取状态、不改写调度文件",
                    )
                else:
                    self.last_status = "error"
                    self.last_message = "进程重启，上次夜跑已中断"
        except Exception as e:
            logger.error("读取夜跑调度状态失败，使用默认: %s", e)
        if live_elsewhere:
            return
        if not self._recover_missed_run():
            self._recompute_next()
        self._save()

    def _refresh_after_other_process(self) -> bool:
        """另一进程已释放夜跑锁：重读它落盘的最终状态并恢复正常调度。

        返回是否仍被另一进程占用（True=还在跑，状态保持 Running）。
        """
        if not self._live_elsewhere:
            return False
        if self._other_process_running():
            return True
        self._live_elsewhere = False
        self.running = False
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.enabled = bool(data.get("enabled", self.enabled))
            self.hour = int(data.get("hour", self.hour))
            self.minute = int(data.get("minute", self.minute))
            self.last_run = data.get("last_run", self.last_run)
            self.last_status = data.get("last_status")
            self.last_message = str(data.get("last_message") or "")
            self.next_run = data.get("next_run")
            if self.last_status == "running":
                # 锁已释放但状态仍是 running：对方异常退出未收口。
                self.last_status = "error"
                self.last_message = "另一进程夜跑未正常收口（pipeline.lock 已释放）"
        except Exception as e:
            logger.error("刷新夜跑调度状态失败: %s", e)
            self.last_status = "error"
            self.last_message = f"刷新夜跑调度状态失败: {e}"[:240]
        if not self._recover_missed_run():
            self._recompute_next()
        self._save()
        return False

    def status(self) -> Dict[str, Any]:
        still_elsewhere = self._refresh_after_other_process()
        info = super().status()
        if still_elsewhere or (not self.running and self._other_process_running()):
            info["status"] = "Running"
        return info

    def _recover_missed_run(self) -> bool:
        """进程重启时检测到错过定点且未成功跑过，把 next_run 拉到「现在」补跑。"""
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

    async def _execute_scheduled(self) -> None:
        """定时到点前先看夜跑锁：另一进程正在跑就不重复触发，等它结束后刷新状态。"""
        if self._live_elsewhere:
            # 锁刚释放：刷新状态后本轮不执行，下一轮按新的 next_run 判断。
            self._refresh_after_other_process()
            return
        if self._other_process_running():
            self._live_elsewhere = True
            return
        await super()._execute_scheduled()

    async def run_now(self, *, background: bool = False) -> Dict[str, Any]:
        """background=True：提交后台任务立刻返回（Web「立即跑夜跑」）。

        后台执行必须走隔离线程 + 独立事件循环 + 临时 Mongo 会话：夜跑收尾会
        调 ``db_manager.close_connections()``，只有处于隔离会话时才 no-op；
        若直接在 uvicorn 主循环里跑会把 Web 后端共用的全局 Mongo 连接关掉。
        """
        if self.running or self._other_process_running():
            return {**self.status(), "message": "夜跑已在执行中", "accepted": False}
        if background:
            self.running = True
            self.last_run = _now().isoformat(sep=" ")
            self.last_status = "running"
            self.last_message = "已提交，后台执行中"
            # 在提交任务前就清掉收口信号：stop() 在后台任务真正启动前调用时
            # 也必须等待它结束，而不是看到旧的 set 状态直接返回。
            self._exec_done_event.clear()
            self._save()

            async def _bg() -> None:
                try:
                    await asyncio.to_thread(
                        run_async_with_isolated_db,
                        lambda: self._execute(claimed=True),
                    )
                except Exception as e:
                    logger.exception("夜跑后台任务执行异常")
                    self.last_status = "error"
                    self.last_message = str(e)[:240]
                finally:
                    # _execute 正常收口时这里已是 False；只有它没来得及进 finally
                    # （提交/调度包装本身异常）才兜底清占位，防止 running 粘住。
                    if self.running:
                        self.running = False
                        self._recompute_next()
                        self._save()
                    self._exec_done_event.set()

            self._bg_task = asyncio.create_task(_bg(), name="zstock-nightly-run-now")
            await asyncio.sleep(0)
            return {**self.status(), "message": "已提交立即执行", "accepted": True}
        await self._execute()
        return {**self.status(), "accepted": True}

    async def stop(self) -> None:
        await super().stop()
        ev = getattr(self, "_exec_done_event", None)
        if ev is not None and not ev.is_set():
            logger.info("%s 等待夜跑执行体收口（最多 %ss）", self.cn_name, _STOP_WAIT_SECONDS)
            done = await asyncio.to_thread(ev.wait, _STOP_WAIT_SECONDS)
            if not done:
                logger.error(
                    "%s 夜跑执行体仍在线程中且无法中断，进程退出时会被强制结束",
                    self.cn_name,
                )

    def _write_report(self, failed_steps: Optional[List[Dict[str, Any]]] = None) -> None:
        """与其余 6 个任务同一做法：把本次夜跑流水线日志落成最近一份报告。

        夜跑没有独立 md 产物，历来靠 logs/nightly_pipeline/<日期>.log 摘要；
        这里在收口时把同一份摘要写进 output/nightly/<日期>.md，页面统一读它。
        """
        try:
            from pathlib import Path

            path = Path(self.last_log_file) if self.last_log_file else None
            if not path or not path.is_file():
                return
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) <= 160:
                body = lines
            else:
                tail_at = 0
                for i, ln in enumerate(lines):
                    if "每晚流水线结束" in ln or ln.endswith("摘要:") or "摘要:" in ln:
                        tail_at = i
                tail = lines[tail_at:] if tail_at else lines[-40:]
                body = [*lines[:12], "…", *tail]
            day = _now().strftime("%Y-%m-%d")
            text = "\n".join([
                f"# 20:00 夜间计算任务报告 · {day}",
                "",
                f"生成时间：{_now().strftime('%Y-%m-%d %H:%M:%S')}",
                f"执行状态：{self.last_status}",
                f"执行结果：{self.last_message}",
                "",
                f"── {path.name} ──",
                *body,
            ] + StepFailures.report_lines(failed_steps)) + "\n"
            out = write_task_report("nightly", day, text)
            if out:
                logger.info("夜跑任务报告已写入 %s", out)
        except Exception:
            logger.exception("夜跑任务报告生成失败（不影响任务结果）")

    async def _execute(self, *, claimed: bool = False) -> None:
        from zstock.common.logging_setup import (
            attach_file_log,
            reset_active_log_script,
            set_active_log_script,
        )
        from zstock.monitor_management.alerts import (
            alert_session,
            flush_current,
            send_alert_async,
        )

        if self._stopping and not claimed:
            return
        if not claimed:
            if self.running:
                return
            self.running = True
            self.last_run = _now().isoformat(sep=" ")
        self.last_status = "running"
        self.last_message = "nightly_pipeline 执行中"
        self._save()
        self._exec_done_event.clear()
        code = 1
        # 与基类一致：告警先缓冲，任务收口时合并成一条推送（一次任务最多一条企微）。
        async with alert_session(f"{self.cn_name} ({self.key})"):
            script_token = set_active_log_script(self.log_name)
            try:
                from zstock.data_management.script.nightly_pipeline import _parse_args, run_nightly

                log_path = attach_file_log("nightly_pipeline")
                self.last_log_file = str(log_path)
                logger.info("夜跑日志文件: %s", log_path)
                logger.info("夜跑开始执行 at=%s", self.last_run)
                args = _parse_args([])
                code = await run_nightly(args)
                # 统一口径：流水线把每步失败写进 args.failed_steps（兼容旧 args.errors），
                # 由 apply_scheduled_result 收口 status/状态栏文案，与另三个任务一致。
                failures = StepFailures()
                items = getattr(args, "failed_steps", None)
                if items:
                    failures.extend(items)
                elif code != 0:
                    legacy = getattr(args, "errors", None) or []
                    if legacy:
                        failures.from_strings("执行", legacy)
                    else:
                        failures.add("执行", "夜跑流水线", f"退出码 {code}", log=False)
                result = {
                    "status": "ok" if code == 0 else "error",
                    "message": "完成" if code == 0 else None,
                    "failed_steps": list(failures.items),
                }
                apply_scheduled_result(self, failures.finalize(result))
                failed_steps = list(failures.items)
            except asyncio.CancelledError:
                failures = StepFailures()
                failures.add("执行", self.cn_name, "任务被取消（调度关闭）", log=False)
                failed_steps = failures.items
                apply_scheduled_result(self, "任务被取消（调度关闭）")
                raise
            except Exception as e:
                failures = StepFailures()
                failures.add("执行", self.cn_name, e, log=False)
                failed_steps = failures.items
                apply_scheduled_result(self, e)
                logger.exception("夜跑执行失败")
            finally:
                # 先做本地收口（state 落盘 / running=False / 唤醒 stop），再做
                # 可能阻塞的企微网络 I/O，避免发送卡住把调度状态长期停在 running。
                try:
                    # 结束日志在 reset 前打，保证落进本任务文件。
                    logger.info("夜跑执行结束 status=%s exit=%s message=%s",
                                self.last_status, code, self.last_message)
                    self._write_report(failed_steps)
                finally:
                    reset_active_log_script(script_token)
                    self.running = False
                    self._recompute_next()
                    self._save()
                    self._exec_done_event.set()
                try:
                    if self.last_status == "error":
                        try:
                            await asyncio.wait_for(
                                send_alert_async(
                                    f"### 🚨 夜跑失败\n- 时间: {self.last_run}\n- 消息: {self.last_message}"
                                ),
                                timeout=_ALERT_SEND_TIMEOUT_SECONDS,
                            )
                        except Exception:
                            logger.exception("夜跑失败告警发送异常")
                    try:
                        await asyncio.wait_for(
                            flush_current(), timeout=_ALERT_SEND_TIMEOUT_SECONDS
                        )
                    except Exception:
                        logger.exception("企微告警汇总推送异常（不影响主流程）")
                except asyncio.CancelledError:
                    raise


scheduler = NightlyScheduler()


def main(argv=None) -> int:
    return run_standalone(scheduler, description="ZStock 20:00 夜间计算任务", argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
