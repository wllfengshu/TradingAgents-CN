"""手动触发动作的统一日志落盘：每个脚本一个目录、每天一个文件。

沿用定时脚本与各 CLI（trading_intraday / premarket_review / sync_ohlcv /
factor_evaluation ...）的口径：``logs/<script_name>/<YYYY-MM-DD>.log``，
同一天内多次执行追加写。

- 进入上下文时设置 active log script（与可选 active log day），该动作期间
  产生的所有 logger 记录（含 zstock.order_management.broker / qmt_util
  的下单日志）只归到这个脚本文件，不会串进其它任务/脚本的专属文件；
- 同时给 root 追加文件 handler，不拆除 logs/web_backend/<日期>.log；
- 只保留该脚本当天的文件 handler，跨天后清掉旧日期 handler，避免把今天
  的日志同时写进历史文件；
- 日志路径写进任务日志（「日志文件: ...」）和结果 log_file，页面任务详情
  可直接显示。
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

logger = logging.getLogger(__name__)


@contextmanager
def action_log(
    script_name: str, title: str, *, day: Optional[str] = None
) -> Iterator[Path]:
    from zstock.common.logging_setup import (
        attach_file_log,
        default_log_path,
        reset_active_log_day,
        reset_active_log_script,
        set_active_log_day,
        set_active_log_script,
    )

    day_token = set_active_log_day(day) if day else None
    token = set_active_log_script(script_name)
    try:
        target = default_log_path(script_name)
        root = logging.getLogger()
        for h in list(root.handlers):
            if not isinstance(h, logging.FileHandler):
                continue
            if not any(getattr(f, "script_name", None) == script_name for f in h.filters):
                continue
            try:
                same = Path(getattr(h, "baseFilename", "")).resolve() == target.resolve()
            except Exception:
                same = False
            if same:
                continue
            try:
                h.close()
            except Exception as e:
                logger.warning("关闭旧日志文件 handler 失败（继续清理）: %s", e)
            root.removeHandler(h)
        path = attach_file_log(script_name)
        logger.info("%s开始执行（日志文件: %s）", title, path)
        try:
            yield path
        except Exception:
            logger.exception("%s执行失败", title)
            raise
        logger.info("%s执行结束", title)
    finally:
        reset_active_log_script(token)
        if day_token is not None:
            reset_active_log_day(day_token)
