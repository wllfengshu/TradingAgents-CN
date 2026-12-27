"""08:00 盘前体检任务：每天定点跑市场体检，AI 判定风险后推企微。

数据：shadow_snapshots 表中当天影子账快照；系统日志读前一晚夜跑 logs/nightly_2000/{昨晚}.log
（按执行日期命名）。见 collectors.collect_target_positions(calendar_today) 与
collect_system_health(log_date=calendar_yesterday)。

执行体调用 premarket_review.run（收集 → AI → 阈值推送 → 本地报告）；
调度器单例行为与旧 premarket_scheduler.py 一致：从 strategy_params.json 读定点
时间，state 文件用原路径，日志走 premarket_review 专属文件。

独立运行：
    python -m web.backend.job_scripts.premarket_0800 --run-once
    python -m web.backend.job_scripts.premarket_0800 --time 08:00
    python -m web.backend.job_scripts.premarket_0800          # 常驻定点调度
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Dict, Tuple

from ._base import (
    PREMARKET_STATE_PATH,
    StepFailures,
    JobScheduler,
    _now,
    _parse_hhmm,
    apply_scheduled_result,
    run_standalone,
    write_task_report,
)

logger = logging.getLogger(__name__)

DEFAULT_HOUR, DEFAULT_MINUTE = 8, 0


def _default_hhmm() -> Tuple[int, int]:
    try:
        from zstock.common.config.strategy_config import load_strategy_params

        schedule_time = str(
            (load_strategy_params().get("premarket_review") or {}).get("schedule_time")
            or "08:00"
        )
        return _parse_hhmm(schedule_time, (DEFAULT_HOUR, DEFAULT_MINUTE))
    except Exception:
        return DEFAULT_HOUR, DEFAULT_MINUTE


def _sync_task_report() -> None:
    """与其余 6 个任务同一做法：把体检报告同步进 output/premarket/<交易日>.md。

    报告正文仍由 zstock 的 premarket_review 生成（业务链路依赖那份历史文件），
    这里只做一份同日落盘副本，让 4 个调度任务的「最近一份报告」读同一套目录。
    """
    try:
        from zstock.monitor_management.script import premarket_review

        day = _now().strftime("%Y-%m-%d")
        src = premarket_review.OUTPUT_DIR / f"{day}.md"
        if not src.is_file():
            return
        path = write_task_report(
            "premarket", day, src.read_text(encoding="utf-8", errors="replace")
        )
        if path:
            logger.info("盘前体检报告已同步至 %s", path)
    except Exception:
        logger.exception("盘前体检报告同步失败（不影响任务结果）")


def run() -> Dict[str, Any]:
    """盘前体检执行入口（同步，供调度器线程池调用）。"""
    from zstock.monitor_management.script.premarket_review import run as _review_run

    result = _review_run()
    _sync_task_report()
    return result


def _premarket_failures(result: Dict[str, Any]) -> StepFailures:
    """把盘前体检结果归一为统一失败明细。

    正常路径由 premarket_review._run_collected 直接给出 failed_steps；这里兼容
    直接注入的旧结构（rules / analysis / llm_skip_reason），保证无论哪条入口
    走都按同一套「哪一步、什么原因」收口。
    """
    failures = StepFailures()
    if not isinstance(result, dict):
        return failures
    items = result.get("failed_steps")
    if items:
        failures.extend(items)
        return failures

    from zstock.monitor_management.premarket_rules import failed_validation_checks

    for check in failed_validation_checks(result.get("rules")):
        check_name = str(check.get("name") or check.get("id") or "检查项")
        failures.add("第三步", "规则验证失败",
                     f"{check_name}: {check.get('detail') or '未通过'}", log=False)
    analysis = result.get("analysis") or {}
    skip_reason = str(result.get("llm_skip_reason") or "").strip()
    if not analysis and skip_reason != "--no-llm":
        failures.add("第四步", "AI 分析",
                     skip_reason or "AI 未返回分析结论", log=False)
    return failures


class PremarketScheduler(JobScheduler):
    """盘前体检调度器：通过公共 StepFailures 统一解释执行结果。"""

    def __init__(self) -> None:
        hour, minute = _default_hhmm()
        super().__init__(
            key="premarket",
            task_name="ZStockPremarketReview",
            cn_name="8:00盘前体检任务",
            hour=hour, minute=minute,
            log_name="premarket_0800",
            executor=run,
            state_path=PREMARKET_STATE_PATH,
        )

    async def _execute(self, *, claimed: bool = False) -> None:
        from zstock.common.logging_setup import (
            attach_file_log,
            reset_active_log_script,
            set_active_log_script,
        )

        if self._stopping and not claimed:
            return
        # claimed=True：路由已用 claim() 在 job_store 排队前占位。
        if not claimed:
            if self.running:
                return
            self.running = True
            self.last_run = _now().isoformat(sep=" ")
        self.last_status = "running"
        self.last_message = "premarket_review 执行中"
        self._save()
        # 与基类一致：标记本任务日志脚本名，避免与其他任务日志串台。
        script_token = set_active_log_script(self.log_name)
        try:
            log_path = attach_file_log(self.log_name)
            self.last_log_file = str(log_path)
            logger.info("盘前体检日志文件: %s", log_path)
            logger.info("盘前体检开始执行 at=%s", self.last_run)
            # 与基类一致：shield + _exec_done，让 stop() 能跨事件循环等执行体收口。
            self._exec_done.clear()
            fut = asyncio.ensure_future(asyncio.to_thread(self._executor))
            fut.add_done_callback(lambda _f: self._exec_done.set())
            self._exec_future = fut
            try:
                result = await asyncio.shield(fut)
            finally:
                self._exec_future = None
            failures = _premarket_failures(result)
            if failures.has_failures:
                # 执行体已有 failed_steps 时沿用，不重复拼接到 message；
                # 旧结构补出来的失败明细同样写回 result 并走统一收口。
                apply_scheduled_result(
                    self,
                    failures.finalize(dict(result)) if not result.get("failed_steps") else result,
                )
            else:
                analysis = result.get("analysis") or {}
                apply_scheduled_result(self, {
                    **result,
                    "status": "ok",
                    "message": f"完成 risk_level={analysis.get('risk_level')} "
                               f"pushed={result.get('pushed')}",
                })
        except asyncio.CancelledError:
            apply_scheduled_result(self, "任务被取消（调度关闭）")
            raise
        except Exception as e:
            apply_scheduled_result(self, e)
            logger.exception("盘前体检执行失败")
        finally:
            logger.info("盘前体检执行结束 status=%s message=%s",
                        self.last_status, self.last_message)
            reset_active_log_script(script_token)
            self.running = False
            self._recompute_next()
            self._save()


scheduler = PremarketScheduler()


def main(argv=None) -> int:
    return run_standalone(scheduler, description="ZStock 08:00 盘前体检任务", argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
