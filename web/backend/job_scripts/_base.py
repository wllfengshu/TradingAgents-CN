"""job_scripts 共享底座：调度器基类 + 公共工具。

web/backend/job_scripts/ 下 6 个定时调度 + 午盘调试 CLI（盘前 / 早盘 /
盘中含 14:00 撤挂 / 盘尾 / 复盘 / 夜跑）共用这里的 ``JobScheduler``，行为与原来的
premarket_scheduler.py / nightly_scheduler.py / trading_scheduler.py 完全一致：
enable/disable + 定点触发 + state.json 持久化 + attach_file_log + main 入口。

关键点：state 文件路径、日志名都刻意沿用旧实现的路径，这样
- 前端「任务与夜跑」页的日志预览（routers/jobs.py::_tail_*_logs）照常可读；
- 18:00 盘后复盘（collect_task_states）依旧能读到各任务当天的执行状态。

各 job 脚本只需定义自己的执行函数并实例化一个 ``JobScheduler``。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zstock.common.logging_setup import output_dir
from zstock.common.job_context import (
    JobStepError,
    StepFailures,
    cn_step as cn_step,
    log_payload as _shared_log_payload,
    log_step as _shared_log_step,
    payload_body as _payload_body,
    step_end as step_end,
    step_start as step_start,
)

# 兼容各 job 脚本从 _base 统一导入公共步骤日志工具（实现在 zstock.common.job_context）
__all__ = ["cn_step", "_payload_body", "step_start", "step_end"]

logger = logging.getLogger(__name__)

# 所有定时任务脚本的公共产物根目录（任务报告 / 调度 state / 守卫 / 待补发清单）。
# 统一由 zstock.common.logging_setup.output_dir 派生到项目根 output/，
# web 与 zstock 两侧不再各写一份路径。
OUTPUT_ROOT = output_dir()
# 影子账快照 / 调仓回执已迁 MongoDB（zstock.data_management.shadow_store），
# 2026-12-19 起不再落 shadow/ 与 rebalance/ 下的 JSON 文件。
# 盘前体检 / 夜跑的 state 也统一进 output/（与旧 zstock 调度器、前端、复盘同源）。
PREMARKET_STATE_PATH = output_dir("premarket") / "scheduler_state.json"
NIGHTLY_STATE_PATH = output_dir("nightly") / "scheduler_state.json"

# 7 个调度器 + 独立 CLI 可能并发读写 state（_execute 在线程池、_loop 在主循环）。
# 进程内用同一把锁串行化读写；跨进程靠"临时文件 + os.replace 原子替换"保证
# 读到的永远是一份完整 JSON，不会读到写了一半的内容。
_STATE_LOCK = threading.RLock()
# 关闭时等待线程池里正在跑的执行体收口的上限（秒），超时只告警不无限阻塞。
_STOP_WAIT_SECONDS = 30
# 「立即跑」占位后一直没真正启动（排队被终止/放弃）的自愈超时（秒）。
_CLAIM_TIMEOUT_SECONDS = 600


# ---------------------------------------------------------------------------
# 公共工具（各 job 脚本 import 使用）
# ---------------------------------------------------------------------------
# 调度口径统一使用上海时间（Asia/Shanghai），避免依赖服务器本机时区
_SHANGHAI_TZ = timezone(timedelta(hours=8))


def _now() -> datetime:
    """上海时间的 naive datetime（调度与交易时段判断统一口径）。"""
    return datetime.now(_SHANGHAI_TZ).replace(tzinfo=None, microsecond=0)


# 交易日历预热：trading_day_status 缓存 1 小时，过期后会同步访问 akshare。
# 调度循环跑在主事件循环里，不能直接同步网络 IO：这里在独立守护线程里预热/续期，
# 之后的同步路径（_next_weekday / _next_intraday_minute）只读内存缓存。
_CALENDAR_WARM_SECONDS = 600.0
# 预热超时上限（秒）：akshare 的 requests 没设超时，网络挂起时不能把调度循环
# 一起卡死（_loop 每拍都会 await 这里）；超时后按缓存/退化为只跳周末处理。
_CALENDAR_WARM_TIMEOUT_SECONDS = 5.0
_calendar_warm_at = -1e18
# 预热专用线程：同一时刻最多只允许一个在跑。akshare 挂死时该线程不可取消，
# 但下一次续期只看还活着就直接放弃，不会叠加新线程；独立 daemon 线程也不占用
# asyncio 默认执行器，避免把全进程的 to_thread 一起拖死、也不拖住进程退出。
_calendar_warm_thread: Optional[threading.Thread] = None
_calendar_warm_thread_lock = threading.Lock()


async def warm_trading_calendar(force: bool = False) -> None:
    """在独立守护线程里刷新交易日历缓存，避免主事件循环同步访问 akshare。

    - ``force=True``：启动时首次预热（进程内缓存为空也去取一次）；
    - 默认：仅当缓存已存在且年龄超过 10 分钟时续期（小于内部 1 小时 TTL，
      保证缓存始终命中内存）；缓存缺失（日历不可用/单测环境）时不做任何
      网络访问，同步路径退化为只跳周末；
    - 无论哪种调用，等待线程的时间都有上限（``_CALENDAR_WARM_TIMEOUT_SECONDS``），
      超时视为预热失败，不阻塞调用方（调度循环/启动流程）；
    - 上一次预热线程还活着（akshare 永久挂起）时直接放弃本次续期，不叠加线程。
    """
    global _calendar_warm_at, _calendar_warm_thread
    from zstock.common.utils import common_utils as cu

    now = time.monotonic()
    if not force:
        age = cu.trade_calendar_cache_age()
        if age is None or age < _CALENDAR_WARM_SECONDS:
            return
        if now - _calendar_warm_at < _CALENDAR_WARM_SECONDS:
            return  # 上次续期尝试刚失败：退避，避免每拍都去触网
    _calendar_warm_at = now

    with _calendar_warm_thread_lock:
        if _calendar_warm_thread is not None and _calendar_warm_thread.is_alive():
            logger.debug("交易日历预热线程仍在运行（akshare 挂起？），放弃本次续期")
            return
        done = threading.Event()

        def _pull() -> None:
            try:
                cu.trading_day_status(_now().date().isoformat())
            except Exception as e:  # pragma: no cover - 防御：线程内异常不外溢
                logger.debug("交易日历预热线程失败: %s", e)
            finally:
                done.set()

        thread = threading.Thread(
            target=_pull, name="trading-calendar-warm", daemon=True
        )
        _calendar_warm_thread = thread
        thread.start()

    deadline = time.monotonic() + _CALENDAR_WARM_TIMEOUT_SECONDS
    while not done.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    if not done.is_set():
        logger.debug(
            "交易日历预热超时（%.1fs），线程仍在后台运行，本次按缓存/退化为只跳周末",
            _CALENDAR_WARM_TIMEOUT_SECONDS,
        )


def _parse_hhmm(value: str, default: Tuple[int, int]) -> Tuple[int, int]:
    parts = (value or "").strip().split(":")
    try:
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
    except (IndexError, ValueError):
        return default
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"非法时间: {value}")
    return hour, minute


def default_hhmm(key: str, default: Tuple[int, int]) -> Tuple[int, int]:
    """读 strategy_params.json 的 trading_schedule 作为调度器默认时间。

    只在首次生成 state 文件时起作用：已有 state 的 hour/minute 优先（见
    _load），与配置注释「实际时间以 scheduler_state.json 为准，CLI --time
    可覆盖」一致。这样 trading_schedule 不再是改了不生效的死配置。
    """
    try:
        from zstock.common.config.strategy_config import load_strategy_params

        value = (load_strategy_params().get("trading_schedule") or {}).get(key)
        if isinstance(value, str) and ":" in value:
            # intraday 配的是 "09:30-14:55" 区间，取起点作为展示用 hour/minute
            return _parse_hhmm(value.split("-")[0].strip(), default)
    except Exception as e:
        logger.error("读取 trading_schedule.%s 失败，用默认 %s: %s", key, default, e)
    return default


def _next_weekday(hour: int, minute: int, after: Optional[datetime] = None) -> datetime:
    """下一个定点（A 股交易日）；跳过周末与法定节假日，日历未预热时退化为只跳周末。

    只读交易日历内存缓存（trading_day_status_cached），不在事件循环里同步触网。
    """
    from zstock.common.utils.common_utils import trading_day_status_cached

    base = after or _now()
    candidate = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= base:
        candidate = candidate + timedelta(days=1)
    for _ in range(30):
        if trading_day_status_cached(candidate.date().isoformat()) is not False:
            return candidate
        candidate += timedelta(days=1)
    # 30 天全区休市（理论上不存在）：仍返回兜底日期，绝不返回 None 让
    # _recompute_next 的 nxt.isoformat() 抛 AttributeError。
    return candidate


def _load_env() -> None:
    """QMT / Mongo / AI / 企微的凭据都在 .env 里，这条链路不连库时不会自动加载。"""
    from zstock.common.utils.db_utils import _load_project_env

    _load_project_env()


def run_async_with_isolated_db(coro_factory: Callable[[], Awaitable[Any]]) -> Any:
    """在新建事件循环里跑 job 协程，并为这个循环单独开 Mongo 会话。

    JobScheduler 把同步 executor 放进线程池，job 脚本内部再 ``asyncio.run``
    开自己的循环。如果从 Web「立即跑」进来，外层 job_store 已经用 ContextVar
    注入了属于外层循环的 Mongo client，内层循环直接复用就会报
    ``attached to a different loop``（2026-12-16 早盘订单落库就是这个错）。
    这里先清空外层 override，再在内层循环里建自己的隔离会话。
    """
    from zstock.common.utils.db_utils import _db_override, isolated_mongo_session

    async def _runner() -> Any:
        outer = _db_override.set(None)
        try:
            async with isolated_mongo_session(max_pool=8, min_pool=1):
                return await coro_factory()
        finally:
            _db_override.reset(outer)

    return asyncio.run(_runner())


def task_report_path(key: str, day: str) -> Path:
    """最近一份任务报告路径：output/<key>/<YYYY-MM-DD>.md。

    与 state 文件同目录，按交易日命名、同日重跑覆盖，保证「最近一份报告」
    永远对应最近一次执行，不会像按天追加的日志那样混进旧运行的明细。
    """
    return OUTPUT_ROOT / key / f"{day}.md"


def write_task_report(key: str, day: str, text: str) -> Optional[Path]:
    """落一份任务报告；写失败只告警，绝不影响下单/撤单主流程。"""
    path = task_report_path(key, day)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path
    except Exception as e:  # pragma: no cover - 磁盘异常不该拖垮任务
        logger.error("任务报告写入失败 %s: %s", path, e)
        return None


def latest_task_report(key: str) -> str:
    """最近一份任务报告（文件名即交易日，升序取最后一份），供页面卡片展示。"""
    out_dir = OUTPUT_ROOT / key
    if not out_dir.is_dir():
        return ""
    files = sorted(out_dir.glob("*.md"), key=lambda p: p.name)
    if not files:
        return ""
    try:
        return files[-1].read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return f"读取 {files[-1].name} 失败: {e}"


def log_payload(title: str, payload: Any, log: Optional[logging.Logger] = None) -> None:
    """把某一步的完整输入/输出写进任务日志，便于事后还原现场。

    统一复用 zstock.common.job_context.log_payload，与 zstock 侧四个定时任务
    共用同一套「----- 标题 -----」分隔格式。
    """
    _shared_log_payload(title, payload, log=log or logger)


def log_step(step: Any, subtitle: str, payload: Any,
             log: Optional[logging.Logger] = None) -> None:
    """带时间戳的步骤开始/结束标记，正文复用公共序列化。

    输出形如：
        ----- 第一步开始：收集数据·定时任务状态  2026-12-22 18:50:01 -----
        {...}
        ----- 第一步结束：2026-12-22 18:50:01 -----
    """
    _shared_log_step(step, subtitle, payload, log=log or logger)


def _setup_logging(name: str) -> Path:
    """CLI 独立运行时落专属日志文件；Web 进程内不要调用（会拆掉 web handler）。"""
    from zstock.common.logging_setup import default_log_path, setup_logging

    path = default_log_path(name)
    return setup_logging(
        name,
        log_file=path,
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )


# 实盘提交：早盘 / 订单页 / 全天下单会话共用（不在管道内对账，批次间不等待）。
SHADOW_LIVE_SUBMIT_STRATEGY = "twap_buy"

# 早盘 9:15 集合竞价宽价报价：卖报跌停、买报涨停，统一按开盘价撮合。
# 仅早盘定时任务启用；订单页手动下单不传这个参数，保持按现价报单。
MORNING_AUCTION_WIDE_PRICE = True


def execution_strategy_for_shadow_live(
    *,
    open_auction_mode: bool = True,
    auction_wide_price: bool = False,
    buy_cap_at_open: bool = False,
    cash_shortage_deferred: bool = False,
):
    """小资金单笔提交：不拆 TWAP 批；早盘 9:15 用 open_auction_mode=True。

    auction_wide_price / buy_cap_at_open 默认关闭，只有早盘任务与补发路径显式开启。
    cash_shortage_deferred 同样只有推迟买单补发路径开启：补发批次只有买单腿，
    现金不足按 deferred 等下一拍，不判成 hard failure。
    """
    from zstock.order_management.timing import ExecutionStrategy

    return ExecutionStrategy(
        twap_slices=1,
        twap_interval_seconds=0,
        open_auction_mode=open_auction_mode,
        auction_wide_price=auction_wide_price,
        buy_cap_at_open=buy_cap_at_open,
        cash_shortage_deferred=cash_shortage_deferred,
    )


def pipeline_for_shadow_live_submit(
    *, auction_wide_price: bool = False, buy_cap_at_open: bool = False,
    xtquant_executor=None, submit_to_broker: bool = True,
):
    """OrderManagementPipeline 实盘口径：只判定委托提交；对账在 18:00 复盘 + 日结。

    auction_wide_price=True 时早盘按集合竞价宽价定价（仅定时任务传），默认 False 保持现价。
    xtquant_executor 可注入盘中任务已建好、已 poll 过回报的执行器，避免重复建连；
    不传则 pipeline 自建（独立 CLI / 订单页行为不变）。
    submit_to_broker=False 是补跑/回放专用：照常生成订单并以 created 落库，但在报单前
    收口，不向 QMT 报单。默认 True，定时/立即跑/订单页行为不变。
    """
    from zstock.order_management.pipeline import OrderManagementPipeline

    return OrderManagementPipeline(
        reconcile_after_execution=False,
        suppress_failure_alerts=True,
        xtquant_executor=xtquant_executor,
        execution_strategy=execution_strategy_for_shadow_live(
            open_auction_mode=True,
            auction_wide_price=auction_wide_price,
            buy_cap_at_open=buy_cap_at_open,
        ),
        submit_to_broker=submit_to_broker,
    )


def load_shadow_for_calendar_day(
    trade_date: str,
    *,
    require_non_empty_holdings: bool = False,
) -> Tuple[Dict[str, Any], Optional[str]]:
    """按自然日从 MongoDB 读影子账快照，校验 trade_date 字段与要求日期一致。

    与 09:15 早盘同一规则。成功返回 (snapshot, None)；失败返回 ({}, 错误说明)。
    require_non_empty_holdings=True 时，持仓列表为空也算失败（早盘下单用）。
    """
    from zstock.monitor_management.collectors import load_shadow_payload_for_date

    required_day = str(trade_date or "").strip()[:10]
    if not required_day:
        return {}, "缺少交易日"
    snapshot = load_shadow_payload_for_date(required_day)
    if not snapshot:
        return {}, (
            f"MongoDB 里缺少当天（{required_day}）的影子账快照"
        )
    snapshot_date = str(snapshot.get("trade_date") or "").strip()[:10]
    if not snapshot_date:
        return {}, f"当天（{required_day}）影子账缺少 trade_date 字段"
    if snapshot_date != required_day:
        return {}, (
            f"影子账 {required_day} 快照内 trade_date={snapshot_date}，"
            f"与要求的 {required_day} 不一致"
        )
    holdings = snapshot.get("holdings") or []
    if require_non_empty_holdings and not holdings:
        return {}, f"当天（{required_day}）影子账目标为空"
    return snapshot, None


def _latest_shadow_snapshot() -> Dict[str, Any]:
    """从 MongoDB 读最新一份影子账快照（历史兼容，新任务请用 load_shadow_for_calendar_day）。

    读不到返回空 dict。
    """
    from zstock.data_management import shadow_store

    payload = shadow_store.latest_snapshot()
    if not payload:
        logger.error("影子账（MongoDB）里没有快照")
        return {}
    # 早盘/盘中/午盘/盘尾都从这里取目标；成功读取必须显式落到日志，
    # 否则「影子账目标来自哪份快照、几个标的」在执行日志里完全看不到。
    holdings = payload.get("holdings") or []
    targets = ", ".join(
        f"{h.get('code')}:{h.get('weight')}" for h in holdings
    )
    label = f"trade_date={payload.get('trade_date')}"
    logger.info(
        "影子账快照 %s 灯色=%s 状态=%s 市场波动=%s 目标=%d 只 [%s]",
        label,
        payload.get("market_grade"),
        payload.get("book_state"),
        payload.get("volatility_regime"),
        len(holdings),
        targets,
    )
    # 概要之外再落一份完整快照：盘中/盘后复盘要能核对影子账户的全部字段
    # （交易日、灯色、状态、逐只目标权重），不能只看到一行拼接串。
    log_payload(f"影子账户快照 {label} 完整内容", payload)
    return payload


def _latest_shadow_holdings() -> List[Dict[str, Any]]:
    """读最新影子账快照的目标持仓（code + weight）。拿不到返回空列表。"""
    # 详细日志（来源文件 / trade_date / 灯色 / 目标明细）统一在
    # _latest_shadow_snapshot() 里打，这里不再重复，避免盘中任务刷两遍。
    return (_latest_shadow_snapshot().get("holdings") or [])


def _new_executor():
    """QMT 桥执行器。"""
    from zstock.order_management.broker import XtQuantExecutor

    return XtQuantExecutor()


# 撤单已发出、等券商回执 / 撤单调用失败但券商侧活委托可能仍在场。
# 这两种状态不是"可以再撤再挂的未成交委托"：重复撤只会刷 ERROR、把本地
# 账本和券商侧越拉越远，交给 broker 回报或收盘对账处理。
_CANCEL_FLOW_STATUSES = frozenset({"pending_cancel", "cancel_failed"})

# 撤单已确认/委托已不再活跃的终态：只有落到这些状态，重挂或动用现金才安全。
_CANCEL_SETTLED_STATUSES = frozenset({"cancelled", "filled", "rejected"})
# 撤单请求发出后等券商回报落地的确认轮询：次数与间隔（秒）。
_CANCEL_CONFIRM_ATTEMPTS = 5
_CANCEL_CONFIRM_INTERVAL_SECONDS = 0.5


async def confirm_order_cancels(
    executor: Any,
    order_ids: List[str],
    *,
    attempts: Optional[int] = None,
    interval_seconds: Optional[float] = None,
) -> Dict[str, str]:
    """撤单请求发出后，轮询回报/重新查询订单，返回每笔单最新状态。

    2026-12-21 修复：broker.cancel_order 返回 True 只代表撤单请求已发给桥、
    本地状态置 pending_cancel；真正撤掉要等券商回报。调用方（14:00 午盘撤挂、
    14:55 盘尾避险）不能拿 True 当"已撤"就立刻重挂/用现金买入，否则旧单未撤掉
    时新旧两笔同时在场，可能超买/超卖。

    每轮先 poll 券商回报（executor 支持时），再 query_all_orders 取最新状态；
    全部落到 _CANCEL_SETTLED_STATUSES 就提前返回。查不到/报错时保留已拿到的
    最后状态，由调用方把未确认的单当"仍可能有效"处理。
    """
    ids = [str(x) for x in (order_ids or []) if str(x or "").strip()]
    if not ids:
        return {}
    idset = set(ids)
    rounds = max(
        1, int(attempts if attempts is not None else _CANCEL_CONFIRM_ATTEMPTS)
    )
    gap = float(
        interval_seconds
        if interval_seconds is not None
        else _CANCEL_CONFIRM_INTERVAL_SECONDS
    )
    statuses: Dict[str, str] = {}
    for i in range(rounds):
        poll = getattr(executor, "poll_broker_reports", None)
        if callable(poll):
            try:
                await poll()
            except Exception:
                logger.error(
                    "撤单确认：轮询券商回报失败（用已有订单状态继续核对）",
                    exc_info=True,
                )
        try:
            docs = await executor.query_all_orders()
        except Exception:
            logger.error("撤单确认：重新查询订单失败", exc_info=True)
            docs = []
        for doc in docs or []:
            if not isinstance(doc, dict):
                continue
            oid = str(doc.get("order_id") or "")
            if oid in idset:
                statuses[oid] = str(doc.get("status") or "").strip().lower()
        if all(statuses.get(oid) in _CANCEL_SETTLED_STATUSES for oid in idset):
            break
        if i < rounds - 1 and gap > 0:
            await asyncio.sleep(gap)
    return statuses


def parse_available_cash(account: Any) -> Tuple[Optional[float], Optional[str]]:
    """解析账户可用现金；失败返回 (None, 错误说明)。空 dict / 缺 cash 视为查询无效。"""
    if not isinstance(account, dict) or not account:
        return None, "账户资金查询失败（未取得有效账户信息），无法判断可用现金"
    if "cash" not in account:
        return None, "账户资金查询失败（缺少 cash 字段），无法判断可用现金"
    try:
        return float(account.get("cash") or 0.0), None
    except (TypeError, ValueError):
        return None, f"账户可用现金字段异常（{account.get('cash')!r}）"


async def gate_cancels_before_next_action(
    executor: Any,
    *,
    cancel_sent_ids: List[str],
    cancel_failed_count: int,
    blocked_action_label: str,
) -> Tuple[Optional[str], List[str], Dict[str, str]]:
    """撤单请求发出后的统一闸门：失败或未确认则返回 error 文案，禁止后续重挂/动用现金。

    返回 (error_or_none, unconfirmed_ids, statuses_by_order_id)。
    """
    if cancel_failed_count > 0:
        return (
            f"撤单失败 {cancel_failed_count} 笔，旧委托仍可能在场，"
            f"取消本轮{blocked_action_label}避免并发委托",
            [],
            {},
        )
    ids = [str(x) for x in (cancel_sent_ids or []) if str(x or "").strip()]
    if not ids:
        return None, [], {}
    statuses = await confirm_order_cancels(executor, ids)
    unconfirmed = [
        oid for oid in ids if statuses.get(oid) not in _CANCEL_SETTLED_STATUSES
    ]
    if unconfirmed:
        return (
            f"撤单未确认 {len(unconfirmed)} 笔（仍可能有效），"
            f"暂停{blocked_action_label}避免新旧委托并存：{unconfirmed[:5]}",
            unconfirmed,
            statuses,
        )
    return None, [], statuses


def classify_submit(result: Any) -> str:
    """把 submit_order 的返回值归类为 submitted / reused / failed。

    broker 的幂等守卫命中"已有桥序号，跳过重发"时会返回那个（负数）队列
    序号，用 ``if result`` 判断会把它当成一次新的成功提交，重复触发任务就
    出现"提交 40 笔"这类虚报。这里按 broker 暴露的上下文标记把复用单独
    归类；注入的测试桩没有该标记时行为与原来一致。
    """
    try:
        from zstock.order_management.broker import last_submit_was_reused

        if last_submit_was_reused():
            return "reused"
    except ImportError as e:
        # 测试环境或独立进程中可能没有 broker 模块，按默认语义归类
        logger.debug("last_submit_was_reused 不可用，按默认规则归类: %s", e)
    return "submitted" if result else "failed"


def _rows_from_docs(
    docs: Optional[List[Dict[str, Any]]],
    *,
    today_only: bool = True,
    stats: Optional[Dict[str, int]] = None,
    skipped_rows: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """把 query_all_orders 的原始 doc 转成撤单字段，终态单跳过。

    ``pending_cancel`` / ``cancel_failed`` 属于"撤单在途/待回执"，不再作为
    待撤挂委托返回：数量通过 ``stats``、逐笔明细通过 ``skipped_rows`` 回传给
    调用方记日志，避免收口只报"跳过 42 笔"却不知道是哪 42 笔。
    """
    terminal = {"filled", "cancelled", "rejected"}
    rows: List[Dict[str, Any]] = []
    from zstock.common.utils.common_utils import shanghai_now_iso

    # submitted_at / created_at 现在是上海时间 ISO，前 10 位就是上海自然日；
    # 今日过滤必须用同一口径，不能混用本机 datetime.now()。
    today = shanghai_now_iso()[:10]
    skipped: Dict[str, int] = {"pending_cancel": 0, "cancel_failed": 0}
    unsubmitted = 0

    def _row(doc: Dict[str, Any], status: str, ref: str) -> Dict[str, Any]:
        return {
            "code": doc.get("code") or doc.get("stock_code"),
            "order_id": doc.get("order_id"),
            "side": doc.get("side") or doc.get("direction"),
            "volume": doc.get("volume") or 0,
            "filled_volume": doc.get("filled_volume") or 0,
            "status": status,
            "xt_order_id": doc.get("xt_order_id"),
            "price": doc.get("price"),
            "submitted_at": ref,
        }

    for doc in docs or []:
        status = str(doc.get("status") or "")
        if status in terminal:
            continue
        ref = str(doc.get("submitted_at") or doc.get("trade_date")
                  or doc.get("created_at") or "")
        if today_only and ref[:10] and ref[:10] != today:
            continue
        # created/failed/error 且没有 xt_order_id：从未提交到券商（例如现金不足
        # 被推迟、最后标记失败的买单），券商侧根本没有这笔委托，午盘/盘尾撤挂
        # 不能对它发撤单请求（发了只会返回失败并把状态误写成 cancel_failed）。
        if (
            doc.get("xt_order_id") in (None, "", 0)
            and status.strip().lower() in {"created", "failed", "error"}
        ):
            unsubmitted += 1
            continue
        if status in _CANCEL_FLOW_STATUSES:
            skipped[status] += 1
            if skipped_rows is not None:
                skipped_rows.append(_row(doc, status, ref))
            continue
        rows.append(_row(doc, status, ref))
    if unsubmitted:
        logger.info(
            "跳过 %d 笔未提交到券商的委托（created/failed/error 且无 xt_order_id），无需撤单",
            unsubmitted,
        )
    if stats is not None:
        stats.update(skipped)
    return rows


# ---------------------------------------------------------------------------
# 通用调度器
# ---------------------------------------------------------------------------
class JobScheduler:
    """单例调度器：每日定点，或盘中交易时段每分钟跑一个任务。

    行为与原来的 TradingScheduler / PremarketScheduler / NightlyScheduler 一致。
    执行体 ``executor`` 是同步函数（内部自己 asyncio.run），在线程池里调用，
    避免阻塞 Web 的事件循环。
    """

    def __init__(
        self,
        *,
        key: str,
        task_name: str,
        cn_name: str,
        hour: int,
        minute: int,
        log_name: str,
        executor: Callable[[], Dict[str, Any]],
        state_path: Optional[Path] = None,
        interval_minutes: bool = False,
        poll_seconds: int = 20,
    ) -> None:
        self.key = key
        # 「异步任务」列表（zstock_jobs）的 kind，与 routers/jobs.py 的「立即跑」
        # 及前端 JOB_LABEL 保持一致，定时触发与手动触发才能在同一个列表里对上。
        self.job_kind = (
            f"scheduler:{key}" if key in ("premarket", "nightly")
            else f"scheduler:trading/{key}"
        )
        self.task_name = task_name
        self.cn_name = cn_name
        self.hour = hour
        self.minute = minute
        self.log_name = log_name
        self._executor = executor
        self.interval_minutes = interval_minutes
        self.poll_seconds = poll_seconds

        # state 文件：交易任务默认 OUTPUT_ROOT/<key>/scheduler_state.json；
        # 盘前体检 / 夜跑沿用各自固定的单文件路径（前端与复盘都读它们）。
        self.state_path = state_path if state_path is not None else OUTPUT_ROOT / key / "scheduler_state.json"
        self.state_dir = self.state_path.parent

        self.enabled = True
        self.last_run: Optional[str] = None
        self.last_status: Optional[str] = None
        self.last_message: str = ""
        self.next_run: Optional[str] = None
        self.running = False
        self.last_log_file: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        # 线程池里执行体的 Future（仅保留引用，跨事件循环等待必须用 threading.Event）
        self._exec_future: Optional[asyncio.Future] = None
        # 跨事件循环/线程的收口信号：生产路径的 _execute 跑在隔离线程的新事件循环里，
        # 主循环不能对它的 Future 调 asyncio.wait（会抛 attached to a different loop）。
        self._exec_done = threading.Event()
        self._exec_done.set()
        # 「立即跑」占位后是否仍未真正启动（供 _loop 超时自愈）。
        self._claim_pending = False
        self._claim_at = 0.0
        self._load()

    # ---- 状态持久化 ----
    def _load(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if not self.state_path.is_file():
            self._recompute_next()
            self._save()
            return
        needs_save = False
        try:
            with _STATE_LOCK:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.enabled = bool(data.get("enabled", True))
            # state 文件里的 hour/minute 优先，和原调度器一致（改名/改时间时改的是这个文件）。
            self.hour = int(data.get("hour", self.hour))
            self.minute = int(data.get("minute", self.minute))
            self.last_run = data.get("last_run")
            self.last_status = data.get("last_status")
            self.last_message = str(data.get("last_message") or "")
            self.next_run = data.get("next_run")
            if self.last_status == "running":
                self.last_status = "error"
                self.last_message = "进程重启，上次任务已中断"
                needs_save = True
        except Exception as e:
            logger.error("读取 %s 调度状态失败，使用默认: %s", self.cn_name, e)
            needs_save = True
        self._recompute_next()
        # 多进程下不能无条件 _save()：后启动的进程会用读到的旧快照覆盖另一进程
        # 刚写入的 last_run / last_status / next_run。仅文件缺失、损坏或需要修正
        # 「进程重启中断态」时回写；正常启动直接复用磁盘状态。
        if needs_save:
            self._save()

    def _save(self) -> None:
        payload = {
            "enabled": self.enabled,
            "task_name": self.task_name,
            "hour": self.hour,
            "minute": self.minute,
            "last_run": self.last_run,
            "last_status": self.last_status,
            "last_message": self.last_message,
            "next_run": self.next_run,
        }
        with _STATE_LOCK:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            # 原子替换：并发写/跨进程读都不会看到写了一半的 JSON。
            tmp = self.state_path.with_name(
                f"{self.state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            try:
                tmp.write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                os.replace(tmp, self.state_path)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError as e:
                    logger.debug("清理临时状态文件失败（可忽略）: %s", e)

    def _recompute_next(self) -> None:
        if not self.enabled:
            self.next_run = None
            return
        nxt = self._next_intraday_minute() if self.interval_minutes else _next_weekday(self.hour, self.minute)
        # 只有"已存的 next_run 恰好等于按当前规则算出的下一拍"才保留。
        # 旧实现是 `saved > now and saved >= nxt` 就 return（只会推远不会拉近）：
        # set_time 把时间改早、盘中任务在交易时段重启、state 里存着收盘后写入的
        # "下一交易日 9:30" 时，都会保留一个过远的 next_run 导致整天漏跑。
        if self.next_run:
            try:
                saved = datetime.strptime(self.next_run, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                saved = None
            if saved == nxt:
                return
        self.next_run = nxt.isoformat(sep=" ")

    def _next_intraday_minute(self, after: Optional[datetime] = None) -> datetime:
        """盘中任务下一个触发点：交易时段内每分钟 + 15:01 收盘回报核对拍；否则下一交易时段起点。

        起点 9:15：早盘 9:15 集合竞价报单已并入本任务首拍（原独立早盘任务已撤销），
        9:25 补发第一批、9:30 进柜台核对 + 补发第二批；9:30 前只做这几件定时事，
        浮盈保护从 9:30 连续竞价开始才跑。9:15~9:25 集合竞价、9:25~9:30 静默期
        都按分钟轮询，保证三个时点都能踩到。14:55~14:59 盘尾避险窗口同样按分钟
        轮询（守卫幂等，成功即收口），避免 14:55 单点一拍被占名额时当天丢失避险。
        """
        from zstock.common.utils.common_utils import trading_day_status_cached

        base = after or _now()
        if trading_day_status_cached(base.date().isoformat()) is False:
            return _next_weekday(9, 15, base)
        morning_open = base.replace(hour=9, minute=15, second=0, microsecond=0)
        morning_close = base.replace(hour=11, minute=30, second=0, microsecond=0)
        afternoon_open = base.replace(hour=13, minute=0, second=0, microsecond=0)
        # 14:55~14:59 是盘尾避险窗口：盘尾避险（撤单 + 全现金买 511090）并入这一窗口，
        # 不再单列 14:56 任务。窗口内按分钟重试，不能只在 14:55 单点触发——那一拍若
        # 被手动交易占住名额（或手动「立即跑」跨过 14:55）错过，当天就再没机会。
        afternoon_close = base.replace(hour=14, minute=55, second=0, microsecond=0)
        tail_last_minute = base.replace(hour=14, minute=59, second=0, microsecond=0)
        # 15:01 是收盘回报核对拍：15:00 收盘集合竞价撮合的委托（手动报价、
        # 盘尾避险买入）在 14:55 之后才成交，留这一拍只扫券商回报、不下单，
        # 把成交状态收敛进本地账本，避免隔天才看到 filled。
        closing_reconcile = base.replace(hour=15, minute=1, second=0, microsecond=0)
        if morning_open <= base < morning_close:
            return (base + timedelta(minutes=1)).replace(second=0, microsecond=0)
        if afternoon_open <= base < afternoon_close:
            return (base + timedelta(minutes=1)).replace(second=0, microsecond=0)
        # 盘尾避险窗口 14:55~14:58 → 下一分钟（最后=14:59 拍）；14:59 起 → 15:01 核对拍。
        if afternoon_close <= base < tail_last_minute:
            return (base + timedelta(minutes=1)).replace(second=0, microsecond=0)
        if base < morning_open:
            return morning_open
        if morning_close <= base < afternoon_open:
            return afternoon_open
        if afternoon_close <= base < closing_reconcile:
            return closing_reconcile
        return _next_weekday(9, 15, base)

    # ---- 对外接口 ----
    def status(self) -> Dict[str, Any]:
        if self.running:
            st = "Running"
        elif not self.enabled:
            st = "Disabled"
        else:
            st = "Ready"
        schedule = (
            "09:15-14:59 每分钟 + 15:01 收盘回报核对"
            if self.interval_minutes else f"{self.hour:02d}:{self.minute:02d}"
        )
        return {
            "task_name": self.task_name,
            "cn_name": self.cn_name,
            "exists": True,
            "backend": "python",
            "enabled": self.enabled,
            "status": st,
            "next_run": self.next_run,
            "last_run": self.last_run,
            "last_status": self.last_status,
            "last_message": self.last_message,
            "schedule": schedule,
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

    def claim(self) -> bool:
        """给「立即跑」提前占位：job_store 排队等并发名额期间也要挡住定时循环。

        之前路由只在提交前检查一次 sched.running，isolated 任务排队时 running
        仍为 False，定时循环可以插进来并发跑同一个任务（重复下单/重复推企微）。
        """
        if self.running or self._stopping:
            return False
        self.running = True
        self.last_run = _now().isoformat(sep=" ")
        self.last_status = "running"
        self.last_message = f"{self.cn_name}已提交，等待并发名额"
        self._claim_pending = True
        self._claim_at = time.monotonic()
        self._save()
        return True

    def release_claim(self) -> None:
        """释放占位并收口状态（路由 finally 调用，幂等）。"""
        self._claim_pending = False
        if not self.running:
            return
        self.running = False
        if self.last_status == "running":
            self.last_status = "error"
            self.last_message = "异常退出"
        self._recompute_next()
        self._save()

    async def run_now(self) -> Dict[str, Any]:
        if self.running:
            return {**self.status(), "message": f"{self.cn_name}已在执行中", "accepted": False}
        await self._execute()
        return self.status()

    async def _execute(self, *, claimed: bool = False) -> None:
        from zstock.common.logging_setup import (
            attach_file_log,
            reset_active_log_script,
            set_active_log_script,
        )
        from zstock.monitor_management.alerts import alert_session, flush_current

        if self._stopping and not claimed:
            return
        # claimed=True：路由已用 claim() 提前占位（含 job_store 排队期），
        # 不要再检查/设置 running，否则会把自己挡掉或覆盖提交时间。
        if not claimed:
            if self.running:
                return
            self.running = True
            self.last_run = _now().isoformat(sep=" ")
        self.last_status = "running"
        self.last_message = f"{self.cn_name}执行中"
        self._save()
        # 标记当前任务的日志脚本名：root 上挂着的各任务 FileHandler 只放行
        # 属于自己的记录，避免并发/多个任务共存时日志串进别的文件（如盘中
        # 每分钟报错刷进盘后复盘日志）。ContextVar 会随 asyncio.to_thread
        # 传播到 executor 线程，任务内部的日志同样正确归属。
        # 一次任务只发一条企微：执行期间的告警（pipeline 异常等）先缓冲，
        # 任务收口时合并成一条汇总再推。ContextVar 会随 to_thread 传播。
        async with alert_session(f"{self.cn_name} ({self.key})"):
            script_token = set_active_log_script(self.log_name)
            try:
                log_path = attach_file_log(self.log_name)
                self.last_log_file = str(log_path)
                logger.info("%s日志文件: %s", self.cn_name, log_path)
                # 任务级起止锚点：一次运行在自己的日志文件里有明确的开始与结束，
                # 带上最终 status/message，排查时不用从几十行执行体细节里翻。
                logger.info("%s开始执行 at=%s", self.cn_name, self.last_run)
                # shield：stop() 取消调度循环时不会打断线程池里的执行体，
                # 由 stop() 等待它真正收口，避免「Web 已关闭、线程仍在下单」。
                self._exec_done.clear()
                fut = asyncio.ensure_future(asyncio.to_thread(self._executor))
                fut.add_done_callback(lambda _f: self._exec_done.set())
                self._exec_future = fut
                try:
                    result = await asyncio.shield(fut)
                finally:
                    self._exec_future = None
                apply_scheduled_result(self, result)
            except asyncio.CancelledError:
                apply_scheduled_error(self, "任务被取消（调度关闭）")
                raise
            except Exception as e:
                apply_scheduled_error(self, e)
                logger.exception("%s执行失败", self.cn_name)
            finally:
                # 在 reset_active_log_script 之前 flush，汇总推送的日志仍归属
                # 本任务文件；发送失败由 alerts 自己吞掉，不影响任务状态。
                try:
                    await flush_current()
                except Exception:
                    logger.exception("企微告警汇总推送异常（不影响主流程）")
                # 结束日志必须在 reset 之前打：此时 active script 仍是本任务，
                # 记录只会落进本任务文件，不会串到别的任务日志里。
                logger.info("%s执行结束 status=%s message=%s",
                            self.cn_name, self.last_status, self.last_message)
                reset_active_log_script(script_token)
                self.running = False
                self._recompute_next()
                self._save()

    @staticmethod
    def _summarize(result: Dict[str, Any]) -> str:
        bits: List[str] = []
        for key in ("target_count", "orders_submitted", "sells", "cancelled",
                    "resubmitted", "resubmitted_reused", "resubmit_failed",
                    "resubmit_skipped", "cancel_flow_skipped", "bond_volume"):
            if key in result and result[key]:
                bits.append(f"{key}={result[key]}")
        err = result.get("error")
        if err:
            one_line = str(err).replace("\n", " ").strip()
            bits.append(f"error={one_line[:160]}")
        # 任务正常跳过时给出的说明（如盘尾"现金不足一手"），让状态栏也能
        # 看到具体原因，而不是只有"完成 status=no_orders"。
        msg = result.get("message")
        if msg:
            bits.append(str(msg)[:160])
        return " ".join(bits) or f"完成 status={result.get('status')}"

    async def _execute_scheduled(self) -> None:
        """定时到点：先落一条 zstock_jobs 执行记录，再执行 ``_execute``。

        之前 ``_loop`` 直接 ``await self._execute()``，只写本地
        ``scheduler_state.json``，页面「异步任务」列表（数据源 zstock_jobs）
        看不到定时触发，容易被误判成「任务没运行」。这里走 job_store.run
        的 wait=True 分支，与「立即跑」复用同一套记录/日志/持久化，各调度任务
        统一留痕；wait=True 保证跑完才进下一拍，语义与原来一致。

        与「立即跑」必须完全同一条执行路径：
        - claim() 先占位：孤立任务排队等并发名额期间也挡住「立即跑」并发触发
          （两边都靠 running 互斥，否则同一天可以同时下一遍单）。
        - isolated=True：和手动触发一样在隔离线程 + 独立事件循环 + 临时 Mongo
          会话里跑 ``_execute``。之前这里是 isolated=False，定时任务跑在
          uvicorn 主循环和全局 db_manager 上：夜跑收尾的
          ``db_manager.close_connections()`` 只会在隔离会话里被跳过，
          20:00 定时跑完就会把 Web 后端共用的全局 Mongo 连接一起关掉，
          而「立即跑」没有这个问题——两条路径行为不一致。
        """
        from web.backend.job_store import job_store

        scheduled_at = self.next_run
        # 只有盘中任务独占交易名额（slot_group="trading"）：盘前体检 / 盘后复盘 / 夜跑
        # 都是重任务，走通用池；否则它们占住唯一交易名额会把 9:15 集合竞价拍挡在队列里。
        slot_group = "trading" if self.key == "intraday" else "user"
        # 与路由「立即跑」同一套占位：claim 失败说明已有执行在跑/在排队。
        if not self.claim():
            return

        started = {"value": False}

        async def _run(job):
            # stop() 取消调度循环时排队线程可能刚好拿到名额：此时不得再进入执行体，
            # 避免「Web 已关闭、线程仍在下单」。claimed=True 会绕过 _execute 里的
            # _stopping 检查，所以必须在进入前显式拦住。
            if self._stopping or getattr(job, "abort_requested", False):
                raise RuntimeError("调度已停止，取消本次执行")
            started["value"] = True
            job_store.log(job.id, f"{self.job_kind} 开始（定时触发）")
            await self._execute(claimed=True)
            job_store.log(
                job.id,
                f"结束 last_status={self.last_status} {self.last_message}",
            )
            if self.last_status != "ok":
                raise RuntimeError(self.last_message or f"{self.cn_name}失败")
            return {
                "ok": True,
                "trigger": "scheduled",
                "last_status": self.last_status,
                "last_message": self.last_message,
                "last_run": self.last_run,
                "log_file": self.last_log_file,
                "status": self.status(),
            }

        alert_reason: Optional[str] = None
        try:
            job = await job_store.run(
                self.job_kind,
                _run,
                message=f"定时触发{self.cn_name}",
                isolated=True,
                params={"trigger": "scheduled", "scheduled_at": scheduled_at},
                wait=True,
                slot_group=slot_group,
            )
            if not started["value"] and job.status == "error":
                # 等名额超时 / 排队被取消等：执行体没起来，失败原因也要落到调度状态，
                # 不能停在 claim() 写入的「已提交，等待并发名额」。
                reason = job.message or f"{self.cn_name}未能获取执行名额"
                apply_scheduled_error(self, reason)
                # 这种情况没进过 _execute 的 alert_session，任务自己的告警通道
                # 不会覆盖；先释放占位再补企微 + 事件日志（放在 release 之后：
                # 企微 HTTP 最长 10s，不能因为它推慢把下一拍的 next_run 推过整分）。
                if not getattr(job, "abort_requested", False):
                    alert_reason = reason
        finally:
            self.release_claim()
        if alert_reason is not None:
            await self._alert_not_started(alert_reason, scheduled_at=scheduled_at)

    async def _alert_not_started(self, reason: Any, *, scheduled_at: Optional[str] = None) -> None:
        """定时拍到点后执行体没能启动（等名额超时/排队被取消）：推企微 + 记事件日志。

        这类失败发生在执行体进入 alert_session 之前，盘中没人盯状态栏就发现不了
        （14:55 盘尾避险这类拍点错过还会丢当天动作）。停机收口（_stopping）不告警；
        推送/落盘异常只记 debug，绝不影响调度循环自身收口。
        """
        if self._stopping:
            return
        reason_text = str(reason or f"{self.cn_name}未能获取执行名额")
        try:
            from zstock.monitor_management.event_log import record_event

            record_event(
                "scheduler",
                "error",
                f"{self.cn_name} 定时拍未启动：{reason_text}",
                source=f"job_scheduler:{self.key}",
                detail={
                    "key": self.key,
                    "scheduled_at": scheduled_at or self.next_run,
                    "reason": reason_text[:300],
                },
            )
        except Exception:
            logger.debug("记录定时拍未启动事件失败", exc_info=True)
        try:
            from zstock.monitor_management.alerts import send_alert_async

            await send_alert_async(
                f"### ⚠️ 定时任务到点未启动\n"
                f"> 任务: {self.cn_name}\n"
                f"> 计划触发: {scheduled_at or self.next_run or '-'}\n\n"
                f"原因：{reason_text}\n\n"
                "本拍执行体没有运行（不是任务内部报错），调度循环已按下一拍时间继续；"
                "若该任务当日已无后续拍次，这一拍就丢了，请人工确认。"
            )
        except Exception:
            logger.debug("推送定时拍未启动告警失败", exc_info=True)

    async def _loop(self) -> None:
        logger.info(
            "%s调度已启动 enabled=%s schedule=%s next=%s",
            self.cn_name, self.enabled, self.status()["schedule"], self.next_run,
        )
        while True:
            try:
                # 交易日历续期放 worker 线程（10 分钟一次，平时只是内存判断），
                # 保证 _recompute_next 里的同步路径只命中缓存、不阻塞事件循环。
                await warm_trading_calendar()
                # 占位后排队被终止/放弃时 job_store 不会再调 _run，占位会永久
                # 卡住定时循环；超时自愈（正常执行时 last_message 已被覆盖）。
                if (self._claim_pending
                        and self.last_status == "running"
                        and self.last_message == f"{self.cn_name}已提交，等待并发名额"
                        and time.monotonic() - self._claim_at > _CLAIM_TIMEOUT_SECONDS):
                    logger.error("%s 立即跑占位超时未启动，自动释放", self.cn_name)
                    self.release_claim()
                if self.enabled and not self.running and not self._stopping and self.next_run:
                    due = datetime.strptime(self.next_run, "%Y-%m-%d %H:%M:%S")
                    if _now() >= due:
                        await self._execute_scheduled()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("%s调度循环异常", self.cn_name)
            await asyncio.sleep(self.poll_seconds)

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name=f"zstock-job-{self.key}")

    async def stop(self) -> None:
        self._stopping = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                # 主动 stop() 取消 _loop 是正常的收口路径
                logger.debug("%s 调度循环已取消", self.cn_name)
        self._task = None
        # 线程池里的同步执行体无法被中断，只能等它自己跑完再让进程退出。
        # _exec_done 是 threading.Event，可安全跨事件循环等待（_exec_future 属于隔离线程
        # 的 loop，主循环对它 asyncio.wait 会抛 AttributeError/ValueError）。
        if not await asyncio.to_thread(self._exec_done.wait, _STOP_WAIT_SECONDS):
            logger.error(
                "%s 执行体仍在线程池中且无法中断，进程退出时会被强制结束",
                self.cn_name,
            )


def apply_scheduled_result(scheduler: "JobScheduler", result: Any) -> None:
    """四个定时任务统一的结果解释（复用 StepFailures 的失败明细）。

    只要执行体返回 failed_steps（任一步失败），最终状态一律 error，
    并把「哪一步、什么原因」写进状态栏文案；否则沿用白名单与常规摘要。
    """
    from web.backend.job_result import scheduler_execution_ok

    if isinstance(result, BaseException):
        apply_scheduled_error(scheduler, result)
        return
    items = result.get("failed_steps") if isinstance(result, dict) else None
    if items:
        scheduler.last_status = "error"
        scheduler.last_message = StepFailures.format_detail(items)[:400]
    else:
        scheduler.last_status = "ok" if scheduler_execution_ok(result) else "error"
        scheduler.last_message = scheduler._summarize(result)


def apply_scheduled_error(
    scheduler: "JobScheduler",
    reason: Any,
    *,
    step: str = "执行",
    name: Optional[str] = None,
) -> None:
    """执行体抛异常/被取消时，也按统一 failed_steps 口径记状态与失败原因。"""
    failures = StepFailures()
    if isinstance(reason, JobStepError):
        failures.add(reason.step, reason.name, reason, log=False)
    else:
        failures.add(step, name or scheduler.cn_name, reason, log=False)
    apply_scheduled_result(scheduler, failures.finalize({"status": "error"}))


def run_standalone(
    sched: JobScheduler,
    *,
    description: str,
    argv: Optional[List[str]] = None,
) -> int:
    """各 job 脚本 main() 共用的 CLI：--run-once / --time / --disable / 常驻。"""
    # 与调度器内部 attach_file_log(self.log_name) 共用脚本名，并采用 stamped=True：
    # 独立 CLI 与 Web 进程内调度都落 logs/<log_name>/<YYYY-MM-DD>.log，
    # 不再额外生成 logs/zstock_<key>.log 这种根目录平铺、跨天混写的日志文件。
    setup_logging_name = sched.log_name
    from zstock.common.logging_setup import setup_logging

    setup_logging(
        setup_logging_name,
        stamped=True,
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    p = argparse.ArgumentParser(description=description)
    p.add_argument("--time", default=None, help="每日运行时间 HH:MM（覆盖默认）")
    p.add_argument("--run-once", action="store_true", help="立即跑一次后退出")
    p.add_argument("--disable", action="store_true", help="禁用定时（仅写状态）")
    args = p.parse_args(argv)
    if args.time:
        hour, minute = _parse_hhmm(args.time, (sched.hour, sched.minute))
        sched.set_time(hour, minute)
    if args.disable:
        sched.set_enabled(False)
        print(sched.status())
        return 0
    sched.set_enabled(True)
    if args.run_once:
        return 0 if asyncio.run(sched.run_now()).get("last_status") == "ok" else 1

    async def _serve():
        sched.start()
        while True:
            await asyncio.sleep(3600)

    asyncio.run(_serve())
    return 0
