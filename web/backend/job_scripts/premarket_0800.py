"""08:00 盘前体检任务：每天定点跑市场体检，AI 判定风险后推企微。

数据：当天 shadow/{今天}.json；系统日志读前一晚夜跑 logs/nightly_pipeline/{昨晚}.log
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
from typing import Any, Dict, List, Optional, Tuple

from ._base import (
    PREMARKET_STATE_PATH,
    JobScheduler,
    _next_weekday,
    _now,
    _parse_hhmm,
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
    这里只做一份同日落盘副本，让 7 个任务的「最近一份报告」读同一套目录。
    """
    try:
        from zstock.monitor_management.script import premarket_review

        day = datetime.now().strftime("%Y-%m-%d")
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


class PremarketScheduler(JobScheduler):
    """盘前体检调度器：run() 返回体检报告而非 status 字段，单独解释执行结果。"""

    def __init__(self) -> None:
        hour, minute = _default_hhmm()
        super().__init__(
            key="premarket",
            task_name="ZStockPremarketReview",
            cn_name="8:00盘前体检任务",
            hour=hour, minute=minute,
            log_name="premarket_review",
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
            log_path = attach_file_log("premarket_review")
            self.last_log_file = str(log_path)
            logger.info("盘前体检日志文件: %s", log_path)
            logger.info("盘前体检开始执行 at=%s", self.last_run)
            # 与基类一致：shield + _exec_future，让 stop() 能等执行体收口。
            fut = asyncio.ensure_future(asyncio.to_thread(self._executor))
            self._exec_future = fut
            result = await asyncio.shield(fut)
            self._exec_future = None
            analysis = result.get("analysis") or {}
            rules = result.get("rules") or {}
            risk = analysis.get("risk_level")
            pushed = result.get("pushed")
            skip_reason = str(result.get("llm_skip_reason") or "").strip()
            from zstock.monitor_management.premarket_rules import failed_validation_checks

            failed_checks = failed_validation_checks(rules)
            if failed_checks:
                brief = "；".join(
                    f"{c.get('name')}: {c.get('detail')}" for c in failed_checks[:4]
                )[:220]
                self.last_status = "error"
                self.last_message = (
                    f"规则验证失败({len(failed_checks)}): {brief} "
                    f"risk_level={risk} pushed={pushed}"
                )
                logger.error(
                    "盘前体检规则验证未通过（含 QMT 等硬项），状态记 error: %s",
                    brief,
                )
            # premarket_review.run() 会把 AI 不可用（额度耗尽/超时/未配 key/
            # 返回空对象）catch 住，走降级告警后"正常返回"。若仍一律记 ok，
            # 就会出现日志里是 WARNING/降级、页面却显示 ok 的误导。
            # 显式 --no-llm（skip_reason == "--no-llm"）是主动跳过，不算失败；
            # 其余"AI 没给出结论"的情况都记为 error，并带上原因。
            elif not analysis and skip_reason != "--no-llm":
                reason = skip_reason or "AI 未返回分析结论"
                self.last_status = "error"
                self.last_message = f"AI分析不可用（降级）: {reason[:150]} pushed={pushed}"
                logger.warning("盘前体检 AI 分析不可用，状态记 error: %s", reason)
            else:
                self.last_status = "ok"
                self.last_message = f"完成 risk_level={risk} pushed={pushed}"
        except asyncio.CancelledError:
            self.last_status = "error"
            self.last_message = "任务被取消（调度关闭）"
            raise
        except Exception as e:
            self.last_status = "error"
            self.last_message = str(e)[:240]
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
