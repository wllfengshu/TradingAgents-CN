"""企业微信群机器人 webhook 发送：POST 一段 markdown 文本。

repo 里没有现成的企微/webhook 发送代码（全库搜过 企微/企业微信/wecom/
qyapi.weixin.qq.com/webhook，零命中），参考了 daily_stock_analysis 项目里
`src/notification_sender/wechat_sender.py` 的最小实现（群机器人 webhook，
不是企微智能机器人那套更复杂的长连接 AI Bot）。

发送侧只做一件事：遇到 93000（invalid webhook url）当日熔断，不再拿失效
的 key 反复重试。「一次任务只发一条」由调用方 `alerts.alert_session` 聚合
实现，这里不做全局限流，免得把正常的分片/复盘推送一并挡掉。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from datetime import date, timedelta
from pathlib import Path
from typing import List

logger = logging.getLogger(__name__)

# requests/urllib3 的异常文本经常把完整请求 URL（含 webhook 的 ?key=... 查询
# 参数，这个参数本身就是唯一凭证）原样拼进去，例如连接超时/DNS 失败时的
# ConnectionError。这些异常信息会被调用方（如 premarket_review.py）写进日志
# 文件和落盘的报告 JSON/MD，必须在抛出前把 key 脱敏，不能让密钥明文落地。
_KEY_PARAM_RE = re.compile(r"(key=)[^&\s)'\"]+", re.IGNORECASE)


def _redact(text: str) -> str:
    return _KEY_PARAM_RE.sub(r"\1***", str(text))

# 企微 markdown 消息单条上限 4096 字节，留点余量按 4000 分片。
_MAX_BYTES = 4000
# 分片页眉 "(i/total)\n\n" 的预留字节数：两位数页码足够（99 页论），超了会在
# send_markdown 里按真实页眉长度重新核验，这里只是切分时留的安全余量。
_HEADER_RESERVE_BYTES = 32

# invalid webhook url：key 失效/机器人被移除，重试没有意义，当日直接熔断。
# 熔断标记按 webhook URL 的 hash 命名，换 key 自动失效；按天分目录，次日恢复。
_INVALID_WEBHOOK_ERRCODE = 93000


def _day_dir() -> Path:
    override = os.environ.get("WECOM_STATE_DIR", "").strip()
    if override:
        root = Path(override)
    else:
        from zstock.common.logging_setup import output_dir

        root = output_dir("wecom_state")
    today = date.today()
    day = root / today.isoformat()
    day.mkdir(parents=True, exist_ok=True)
    # 只清理本机制自己生成的日期目录，保留最近 7 天，避免长期堆积。
    keep_after = (today - timedelta(days=7)).isoformat()
    try:
        old = [p for p in root.iterdir()
               if p.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name)
               and p.name < keep_after]
    except OSError:
        old = []
    for p in old:
        try:
            for f in p.iterdir():
                try:
                    f.unlink()
                except OSError:
                    pass
            p.rmdir()
        except OSError:
            pass
    return day


def _slug(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:20]


def _circuit_path(url: str) -> Path:
    return _day_dir() / f"invalid.{_slug(url)}"


def _circuit_open(url: str) -> bool:
    try:
        return _circuit_path(url).is_file()
    except OSError:
        return False


def _trip_circuit(url: str) -> None:
    try:
        _circuit_path(url).write_text(date.today().isoformat(), encoding="utf-8")
    except OSError:
        logger.debug("企微熔断标记写入失败", exc_info=True)


class WeComUnavailable(Exception):
    """没配置 webhook URL，或发送失败，调用方应当把这当成"跳过推送"处理。"""


def _webhook_url() -> str:
    return os.environ.get("WECOM_WEBHOOK_URL", "").strip()


def send_markdown(content: str) -> None:
    """发一条（或分片发多条）markdown 消息。没配置 URL 或发送失败都抛
    WeComUnavailable，调用方捕获后把"推送"这一步标记为跳过，不中断整个流程。
    每次尝试（含跳过/失败）写入监控事件。
    """
    url = _webhook_url()
    if not url:
        err = "未配置 WECOM_WEBHOOK_URL，跳过推送"
        _record_wecom(status="skipped", summary=err, content=content, error=err, chunks=0)
        raise WeComUnavailable(err)

    # 93000 之后当日不再重试，避免刷一堆必然失败的请求把日志打满。
    if _circuit_open(url):
        err = "企微 webhook 已失效（errcode 93000），当日熔断；请更新 WECOM_WEBHOOK_URL"
        _record_wecom(status="skipped", summary=err, content=content, error=err, chunks=0)
        raise WeComUnavailable(err)

    try:
        import requests
    except ImportError as e:
        err = f"requests 未安装: {e}"
        _record_wecom(status="error", summary=err, content=content, error=err, chunks=0)
        raise WeComUnavailable(err) from e

    # 预留页眉空间来切分：真正发送时 chunk 可能还要加 "(i/total)\n\n" 页眉，
    # 提前按更小的上限切，才能保证加了页眉之后仍不超过企微的真实上限。
    chunks = _split_by_bytes(content, _MAX_BYTES - _HEADER_RESERVE_BYTES)
    total = len(chunks)
    for i, chunk in enumerate(chunks, start=1):
        body = chunk if total == 1 else f"({i}/{total})\n\n{chunk}"
        payload = {"msgtype": "markdown", "markdown": {"content": body}}
        try:
            resp = requests.post(url, json=payload, timeout=10)
        except Exception as e:
            err = f"发送第 {i}/{total} 段失败: {_redact(e)}"
            _record_wecom(status="error", summary=err, content=content, error=err, chunks=total)
            raise WeComUnavailable(err) from e
        if resp.status_code != 200:
            err = f"企微返回 HTTP {resp.status_code}: {_redact(resp.text[:200])}"
            _record_wecom(status="error", summary=err, content=content, error=err, chunks=total)
            raise WeComUnavailable(err)
        try:
            result = resp.json()
        except Exception as e:
            err = f"企微响应不是 JSON: {_redact(e)}"
            _record_wecom(status="error", summary=err, content=content, error=err, chunks=total)
            raise WeComUnavailable(err) from e
        if result.get("errcode") != 0:
            if result.get("errcode") == _INVALID_WEBHOOK_ERRCODE:
                _trip_circuit(url)
            err = f"企微返回错误: {_redact(result)}"
            _record_wecom(status="error", summary=err, content=content, error=err, chunks=total)
            raise WeComUnavailable(err)
    first = (content or "").strip().splitlines()
    summary = first[0][:180] if first else "企微消息"
    _record_wecom(status="ok", summary=summary, content=content, error="", chunks=total)


def _record_wecom(
    *,
    status: str,
    summary: str,
    content: str,
    error: str,
    chunks: int,
) -> None:
    try:
        from zstock.monitor_management.event_log import record_event

        record_event(
            "wecom",
            status,
            summary,
            detail={
                "content": content or "",
                "error": error,
                "chunks": chunks,
            },
        )
    except Exception:
        logger.debug("企微事件记录失败", exc_info=True)


def _split_by_bytes(text: str, max_bytes: int) -> List[str]:
    """按 UTF-8 字节数切分，不切断单个字符（中文多字节，不能按字符数简单切）。

    先按行切；单行本身就超过 max_bytes（比如一条很长的新闻摘要或 JSON 事件）
    再在行内按字符累加字节数切，不能直接按字节 slice，否则会在多字节字符
    中间切断导致乱码/编码异常。
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return [text]
    chunks: List[str] = []
    buf = ""
    for line in text.split("\n"):
        pieces = (
            _wrap_long_line(line, max_bytes)
            if len(line.encode("utf-8")) > max_bytes
            else [line]
        )
        for piece in pieces:
            candidate = buf + ("\n" if buf else "") + piece
            if len(candidate.encode("utf-8")) > max_bytes and buf:
                chunks.append(buf)
                buf = piece
            else:
                buf = candidate
    if buf:
        chunks.append(buf)
    return chunks or [text]


def _wrap_long_line(line: str, max_bytes: int) -> List[str]:
    """单行超过上限时按字符累加字节数切，保证每片都在字符边界上。"""
    pieces: List[str] = []
    buf = ""
    buf_bytes = 0
    for ch in line:
        ch_bytes = len(ch.encode("utf-8"))
        if buf and buf_bytes + ch_bytes > max_bytes:
            pieces.append(buf)
            buf = ch
            buf_bytes = ch_bytes
        else:
            buf += ch
            buf_bytes += ch_bytes
    if buf:
        pieces.append(buf)
    return pieces
