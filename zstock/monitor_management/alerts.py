"""统一告警入口：盘中下单失败 / 对账异常 / 夜跑失败等关键事件推送企微。

背景：此前这些事件只写日志，唯一的告警出口是次日 08:30 的"盘前 AI 体检"
（premarket_review.py），而且是否推送还取决于 LLM 对风险等级的主观判断——
意味着盘中/夜间出问题，当天不会有任何人被通知到。这里补一条不依赖 LLM、
不等到次日的直达通道。

**一次任务只发一条**：定时任务执行期间（见 `_base.JobScheduler._execute`
里的 `alert_session`）`send_alert_async` 只把告警内容缓冲起来，任务收口时
`flush_current()` 把去重后的多条异常合并成一条消息再发。企微群机器人每分钟
最多 20 条，之前 pipeline 每次 failed 都直推，跑一次全量测试/重复触发任务
就能打出几十条（45009），持续超限还会让 webhook key 被判无效（93000）。
不在 `wecom_sender` 做全局限流，是为了不影响盘前/盘后复盘各自的一次推送
和长内容分片；发送侧只在 93000 时当日熔断。

发送本身失败（没配置 webhook、网络异常等）只记日志，绝不让告警失败反过来
打断业务主流程——调用方不应该，也不需要检查这里的返回值来决定要不要继续。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import AsyncIterator, List, Optional

logger = logging.getLogger(__name__)

# 合并后的单条消息控制在企微 markdown 上限内，避免 send_markdown 再分片
# （分片会变成多条 HTTP 请求，又踩回"一个任务一条"的反面）。
_MAX_MERGE_BYTES = 3600


class AlertBuffer:
    """一次任务运行的告警缓冲。跨线程共享同一对象，append 需要加锁。"""

    def __init__(self, title: str) -> None:
        self.title = title
        self._items: List[str] = []
        self._lock = threading.Lock()

    def add(self, content: str) -> int:
        with self._lock:
            self._items.append(str(content or "").strip())
            return len(self._items)

    def drain(self) -> List[str]:
        with self._lock:
            items = self._items
            self._items = []
        return items


_buffer: ContextVar[Optional[AlertBuffer]] = ContextVar(
    "zstock_alert_buffer", default=None
)


@asynccontextmanager
async def alert_session(title: str) -> AsyncIterator[AlertBuffer]:
    """标记一次任务运行：期间的所有告警先缓冲，退出时合并成一条推送。

    ContextVar 会随 asyncio.to_thread 复制进执行体线程，调度器线程池里的
    同步 executor 内部调用 send_alert_async 也能写进同一个 buffer。
    """
    buf = AlertBuffer(title)
    token = _buffer.set(buf)
    try:
        yield buf
    finally:
        _buffer.reset(token)
        # 兜底：调用方若忘了显式 flush_current()，这里仍能收口。
        await _flush(buf)


async def send_alert_async(content: str) -> bool:
    """告警入口。处于 alert_session 内则缓冲，否则立即发一条。

    返回是否"真的推送成功"，仅供日志/观测；缓冲时返回 False（还没发），
    调用方不应据此改变自己的主流程。
    """
    buf = _buffer.get()
    if buf is not None:
        count = buf.add(content)
        logger.info("告警已缓冲，任务结束时合并推送（当前缓冲区 %d 条）", count)
        return False
    return await _send(content)


async def flush_current() -> bool:
    """把当前任务缓冲的告警合并成一条发出（供调度器在任务收口时调用）。"""
    buf = _buffer.get()
    return await _flush(buf) if buf is not None else False


async def _flush(buf: AlertBuffer) -> bool:
    items = buf.drain()
    if not items:
        return False
    return await _send(_merge(buf.title, items))


def _merge(title: str, items: List[str]) -> str:
    """保序去重 + 编号合并；超长按条裁剪，严格控制在一条消息内。"""
    uniq = list(dict.fromkeys(x for x in items if x))
    header = f"### 🚨 任务异常汇总（{len(uniq)} 条）\n> 任务: {title}\n"
    lines: List[str] = []
    used = len(header.encode("utf-8"))
    omitted = 0
    clipped = False
    for i, item in enumerate(uniq, start=1):
        block = f"\n**{i}/{len(uniq)}**\n{item}\n"
        size = len(block.encode("utf-8"))
        if used + size > _MAX_MERGE_BYTES:
            # 单条过长时尽量塞进去一部分，剩下的（含后续条）统一省略。
            room = _MAX_MERGE_BYTES - used - 120
            kept_partial = room > 200 and not lines
            if kept_partial:
                lines.append(f"\n**{i}/{len(uniq)}**\n{_clip(item, room)}\n")
                used += len(lines[-1].encode("utf-8"))
                clipped = True
            omitted = len(uniq) - i + (0 if kept_partial else 1)
            break
        lines.append(block)
        used += size
    notes = []
    if omitted:
        notes.append(f"另有 {omitted} 条已省略，详见任务日志")
    if clipped:
        notes.append("单条内容过长已截断")
    tail = "\n- " + "；".join(notes) if notes else ""
    return header + "".join(lines) + tail


def _clip(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore") + "…"


async def _send(content: str) -> bool:
    # 跑 pytest 时 pipeline 的异常分支会批量触发 _alert_if_needed，
    # 之前会把几十条真实告警打到企微群（45009 → webhook 被封 93000）。
    if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
        logger.info("测试环境跳过企微告警推送")
        return False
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
