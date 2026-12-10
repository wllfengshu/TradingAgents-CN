"""统一告警入口：盘中下单失败 / 对账异常 / 夜跑失败等关键事件实时推送企微。

背景：此前这些事件只写日志，唯一的告警出口是次日 08:30 的"盘前 AI 体检"
（premarket_review.py），而且是否推送还取决于 LLM 对风险等级的主观判断——
意味着盘中/夜间出问题，当天不会有任何人被通知到。这里补一条不依赖 LLM、
不等到次日的直达通道，失败事件发生的当下就尝试推送。

发送本身失败（没配置 webhook、网络异常等）只记日志，绝不让告警失败反过来
打断业务主流程——调用方不应该，也不需要检查这里的返回值来决定要不要继续。
"""

from __future__ import annotations

import asyncio
import logging

logger = logging.getLogger(__name__)


async def send_alert_async(content: str) -> bool:
    """异步包一层 wecom_sender.send_markdown（同步 HTTP 调用丢进线程池，不卡事件循环）。

    返回是否真的推送成功，仅供日志/观测使用；调用方不应据此改变自己的主流程。
    """
    from zstock.monitor_management.event_log import event_source
    from zstock.monitor_management.wecom_sender import WeComUnavailable, send_markdown

    try:
        with event_source("alert"):
            await asyncio.to_thread(send_markdown, content)
        return True
    except WeComUnavailable as e:
        logger.warning("告警推送跳过: %s", e)
        return False
    except Exception:
        logger.exception("告警推送异常（不影响主流程）")
        return False
