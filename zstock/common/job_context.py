"""通用任务上下文：当前任务 id + 日志 hook + 终止检查。

web/backend/job_store.py 把进程内异步任务的通用部分放在这里，zstock 侧
（回测 / 同步 / 夜跑 / 执行管道）只需依赖本模块，不再反向 import web。

设计要点：
- 当前任务 id 用 ContextVar 存，隔离线程/异步任务各自独立；
- 日志 handler（``JobLogHandler``）与"是否已终止"都通过**注入回调**接 web 的
  JobStore 实现，默认回调为空——纯 CLI / 单测没有 web 进程时是空操作；
- web 侧在 import job_store 时调用 :func:`bind_job_hooks` 注册实现，行为与
  下沉前完全一致（见 web/backend/job_store.py）。
"""
from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import Any, Callable, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

_current_job_id: ContextVar[Optional[str]] = ContextVar(
    "zstock_current_job_id", default=None
)

# web 注入的回调：参数 (job_id, line) / () -> bool / () -> None
_log_sink: Optional[Callable[[str, str], None]] = None
_abort_checker: Optional[Callable[[], bool]] = None
_log_handler_installer: Optional[Callable[[], None]] = None


def get_current_job_id() -> Optional[str]:
    return _current_job_id.get()


def set_current_job_id(job_id: Optional[str]):
    """返回 token，调用方负责 reset（ContextVar 语义，与 web 侧一致）。"""
    return _current_job_id.set(job_id)


def reset_current_job_id(token) -> None:
    _current_job_id.reset(token)


# ---------------------------------------------------------------------------
# web 注入点
# ---------------------------------------------------------------------------
def bind_job_hooks(
    *,
    log_sink: Callable[[str, str], None],
    abort_checker: Callable[[], bool],
    log_handler_installer: Callable[[], None],
) -> None:
    """由 web/backend/job_store 在模块加载时注册，接上 JobStore 的真实实现。"""
    global _log_sink, _abort_checker, _log_handler_installer
    _log_sink = log_sink
    _abort_checker = abort_checker
    _log_handler_installer = log_handler_installer


class JobLogHandler(logging.Handler):
    """把 root logger 的 INFO+ 追加到当前任务的日志里。

    真正写日志的动作交给注入的 ``_log_sink``；无 web / 无当前任务时静默。
    """

    def emit(self, record: logging.LogRecord) -> None:
        jid = get_current_job_id()
        if not jid or _log_sink is None:
            return
        try:
            msg = self.format(record)
            if msg:
                _log_sink(jid, msg)
        except Exception:
            pass


def ensure_job_log_handler() -> None:
    """挂一次日志 handler；未注入 web 实现时为空操作。

    实际挂 handler 的动作也交给注入回调（web 侧要管理全局单例 + 锁），
    这里保留同名入口让 logging_setup.py 不必知道 web 的存在。
    """
    if _log_handler_installer is not None:
        _log_handler_installer()


def is_aborted() -> bool:
    """当前任务是否被请求终止；无 web / 无注入时恒为 False。"""
    if _abort_checker is not None:
        try:
            return bool(_abort_checker())
        except Exception:
            return False
    return False


def check_job_aborted() -> None:
    """供同步脚本在批次间隙调用；被终止时抛 RuntimeError，无任务时为空操作。"""
    if is_aborted():
        raise RuntimeError("已手动终止")


class JobStepError(RuntimeError):
    """带「哪一步 / 什么环节」信息的终止异常，供调度层统一记 failed_steps。"""

    def __init__(self, step: str, name: str, reason: Any) -> None:
        super().__init__(str(reason))
        self.step = str(step)
        self.name = str(name)


class StepFailures:
    """四个定时任务共用的「失败步骤记录 + 最终状态收口」。

    统一原则：
    - 某步失败不影响后续步骤时继续跑；影响后续步骤时终止依赖它的下游写库/步骤；
    - 只要任一步失败，最终结果必须记 error，并写清「哪一步 / 什么原因」。
    """

    def __init__(self) -> None:
        self.items: List[Dict[str, str]] = []

    @property
    def has_failures(self) -> bool:
        return bool(self.items)

    @staticmethod
    def _clean(reason: Any) -> str:
        return " ".join(str(reason or "未知原因").split())[:300]

    @staticmethod
    def _label(item: Dict[str, Any]) -> str:
        step = str(item.get("step") or "").strip()
        name = str(item.get("name") or "").strip()
        return " ".join(x for x in (step, name) if x)

    @classmethod
    def format_detail(cls, items: Optional[Iterable[Dict[str, Any]]]) -> str:
        """把失败明细渲染成统一文案：失败 N 步：第一步 名称：原因；..."""
        rows = [i for i in (items or []) if isinstance(i, dict)]
        if not rows:
            return ""
        parts = []
        for item in rows:
            label = cls._label(item)
            reason = cls._clean(item.get("reason"))
            parts.append(f"{label}：{reason}" if label else reason)
        return f"失败 {len(rows)} 步：" + "；".join(parts)

    @classmethod
    def report_lines(cls, items: Optional[Iterable[Dict[str, Any]]]) -> List[str]:
        """四个定时任务共用的 md 报告「失败步骤」章节。"""
        rows = [i for i in (items or []) if isinstance(i, dict)]
        if not rows:
            return []
        lines = ["", f"## 失败步骤（{len(rows)} 步）", ""]
        for item in rows:
            label = cls._label(item)
            reason = cls._clean(item.get("reason"))
            lines.append(f"- {label}：{reason}" if label else f"- {reason}")
        return lines

    def detail(self) -> str:
        return self.format_detail(self.items)

    def add(
        self,
        step: str,
        name: str,
        reason: Any,
        *,
        log: bool = True,
        logger_obj: Optional[logging.Logger] = None,
    ) -> None:
        text = self._clean(reason)
        self.items.append({"step": str(step), "name": str(name), "reason": text})
        if log:
            (logger_obj or logger).error("%s「%s」失败: %s", step, name, text)

    def extend(self, items: Optional[Iterable[Dict[str, Any]]]) -> None:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            self.items.append({
                "step": str(item.get("step") or ""),
                "name": str(item.get("name") or ""),
                "reason": self._clean(item.get("reason")),
            })

    def from_strings(self, step: str, errors: Optional[Iterable[str]]) -> None:
        """兼容旧版 errors 字符串列表（如 `data_update: 退出码 1`）。"""
        for raw in errors or []:
            text = str(raw).strip()
            if not text:
                continue
            name, sep, reason = text.partition(":")
            if sep and len(name) <= 40:
                self.add(step, name.strip(), reason.strip(), log=False)
            elif step:
                self.add("", step, text, log=False)
            else:
                self.add("", "执行失败", text, log=False)

    def summary(self) -> str:
        parts = []
        for item in self.items:
            label = self._label(item)
            reason = item["reason"]
            parts.append(f"{label}：{reason}" if label else reason)
        return "；".join(parts)

    def finalize(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """把失败明细写入执行结果并统一收口 status/error/message。"""
        result["failed_steps"] = [dict(item) for item in self.items]
        detail = self.detail()
        if detail:
            result["status"] = "error"
            result["error"] = detail
            msg = str(result.get("message") or "").strip()
            result["message"] = f"{msg}；{detail}" if msg else detail
        else:
            result.setdefault("status", "ok")
        return result


# ---------------------------------------------------------------------------
# 四个定时任务共用的步骤日志规范
#
# 统一格式：
#     ----- 第一步开始：<步骤名称>  2026-12-23 21:40:00 -----
#     <可选 payload 正文>
#     ----- 第一步结束：2026-12-23 21:40:01 -----
#
# 步骤号一律用中文「第一步、第二步、……」且严格按执行顺序连续编号；
# 不允许出现「第六步前」「步骤1.5」「[准备]」「[1/6]」这类混排写法。
# failed_steps 里的 step 字段必须与日志步号一致。
# ---------------------------------------------------------------------------
_CN_DIGITS = "零一二三四五六七八九"


def cn_step(index: Any) -> str:
    """1 -> 第一步，2 -> 第二步，……，10 -> 第十步，11 -> 第十一步。"""
    if isinstance(index, str) and index.startswith("第") and index.endswith("步"):
        return index
    try:
        n = int(index)
    except (TypeError, ValueError):
        return str(index)
    if n < 10:
        return f"第{_CN_DIGITS[n]}步" if n >= 0 else f"第{n}步"
    if n == 10:
        return "第十步"
    if n < 20:
        return f"第十{_CN_DIGITS[n % 10]}步"
    if n < 100:
        tens, ones = divmod(n, 10)
        return f"第{_CN_DIGITS[tens]}十{_CN_DIGITS[ones] if ones else ''}步"
    return f"第{n}步"


def payload_body(payload: Any) -> str:
    """把步骤 payload 序列化成日志正文（dict/list 缩进 JSON，字符串原样）。"""
    if isinstance(payload, str):
        return payload
    import json

    try:
        return json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    except Exception as e:  # pragma: no cover - 仅极端不可序列化对象
        return f"<序列化失败: {e}> {payload!r}"


def log_payload(title: str, payload: Any, log: Optional[logging.Logger] = None) -> None:
    """把某一步的完整输入/输出写进日志（----- 标题 ----- 分隔）。"""
    active = log or logger
    active.info("\n----- %s -----\n%s\n----- %s 结束 -----",
                title, payload_body(payload), title)


def step_start(step: Any, name: str, log: Optional[logging.Logger] = None) -> None:
    """打印步骤开始标记：----- 第一步开始：<步骤名称>  <时间> -----。"""
    from datetime import datetime

    active = log or logger
    active.info("----- %s开始：%s  %s -----",
                cn_step(step), name, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


def step_end(
    step: Any,
    log: Optional[logging.Logger] = None,
    payload: Any = None,
) -> None:
    """打印步骤结束标记；有 payload 时同时把结果正文落日志。"""
    from datetime import datetime

    active = log or logger
    if payload is not None:
        active.info("\n%s", payload_body(payload))
    active.info("----- %s结束：%s -----",
                cn_step(step), datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


def log_step(
    step: Any,
    name: str,
    payload: Any = None,
    log: Optional[logging.Logger] = None,
) -> None:
    """一步到位打印「开始 + 正文 + 结束」；step 可接受 int 或中文步号字符串。"""
    step_start(step, name, log=log)
    if payload is not None:
        (log or logger).info("\n%s", payload_body(payload))
    step_end(step, log=log)
