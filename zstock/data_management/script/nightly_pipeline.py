"""
每晚生产流水线：stockdb 同步行情/资金流 → 全市场因子预计算写入 PostgreSQL。

步骤：
  0. (准备) stockdb 数据更新（数据更新.exe → 本地库；--skip-data-update 可跳过）
  1. sync_ohlcv          （stockdb → ohlcv）
  2. sync_capital_flow   （stockdb → capital_flow, period=L2_daily）
  3. sync_lhb            （stockdb → lhb；失败不阻断后续步骤，见下）
  4. precompute_factors  （写入 factor_market/factor_sector/factor_dragon/factor_force）
  5. shadow              （按最新行情日算目标；日志按执行当晚日期；影子账标签日为下一交易日，不下单）
  6. completeness        （最近 10 天全市场日线覆盖率抽查，不达标算失败）

1/2/4/5 任意一步失败会跳过第 5 步影子账（这几步是策略当天打分真正依赖的
数据）；3（龙虎榜）失败只影响整体 ok 判定和告警，不阻断影子账——因为龙虎榜
加分因子目前不在生效权重表里，不应该让一个当前不影响选股打分的辅助数据源
拖累整条流水线。

默认增量窗口：最近 15 个自然日同步数据；因子预计算最近 5 个自然日
（加载 lookback 天历史做滚动计算）。

用法：
    python -m zstock.data_management.script.nightly_pipeline
    python -m zstock.data_management.script.nightly_pipeline --sync-days 20 --factor-days 3
    python -m zstock.data_management.script.nightly_pipeline --skip-sync
    python -m zstock.data_management.script.nightly_pipeline --skip-factors

定时调度（随 Web API 启动，见 web/backend/job_scripts/nightly_2000.py）：
    python -m web.backend.job_scripts.nightly_2000 --run-once
    python -m web.backend.job_scripts.nightly_2000 --time 20:00
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional

if TYPE_CHECKING:
    from zstock.factor_management.script.precompute_factors import FactorPrecomputeService

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zstock.common.job_context import (
    StepFailures,
    cn_step,
    step_end,
    step_start,
)

logger = logging.getLogger(__name__)

# 冷缓存兜底查交易日历的等待上限（秒）：超时按「未知」处理，不卡夜跑事件循环
_CALENDAR_CHECK_TIMEOUT_SECONDS = 5.0

# 夜跑步骤规范：第一步～第八步，日志步号与 failed_steps 共用同一份定义，
# 严格连续、不跳号、不混排「准备 / [1/6] / 第1步」等旧写法。
_STEP_DEFS: Dict[str, tuple] = {
    "service": (1, "启动 stockdb 本地服务"),
    "data_update": (2, "更新 stockdb 本地行情（数据更新.exe）"),
    "ohlcv": (3, "同步日线 OHLCV（stockdb → PostgreSQL）"),
    "capital_flow": (4, "同步资金流（stockdb → PostgreSQL）"),
    "lhb": (5, "同步龙虎榜（stockdb → PostgreSQL）"),
    "factors": (6, "预计算因子（写入 PostgreSQL）"),
    "shadow": (7, "写影子账（shadow/{下一工作日}.json）"),
    "completeness": (8, "完整性抽查（最近 10 天全市场日线覆盖率）"),
}
_STEP_LABELS: Dict[str, tuple] = {
    "pipeline": ("启动", "夜跑实例检查"),
    **{key: (cn_step(idx), name) for key, (idx, name) in _STEP_DEFS.items()},
}


def _begin_step(key: str) -> None:
    idx, name = _STEP_DEFS[key]
    step_start(idx, name, log=logger)


def _end_step(key: str, payload: Any = None) -> None:
    idx, _ = _STEP_DEFS[key]
    step_end(idx, log=logger, payload=payload)


def _record_step_error(
    failures: StepFailures, errors: List[str], key: str, reason: Any
) -> None:
    """同时维护旧版 errors 字符串列表与统一 failed_steps 明细。"""
    step, name = _STEP_LABELS.get(key, ("执行", key))
    failures.add(step, name, reason, log=False)
    errors.append(f"{key}: {reason}")


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _days_ago(n: int) -> str:
    return (datetime.now() - timedelta(days=max(0, n))).strftime("%Y-%m-%d")


def _setup_logging(log_dir: Optional[Path] = None) -> Path:
    """默认写项目 ``logs/``；传入目录时在该目录下生成 nightly_*.log（单测）。"""
    from zstock.common.logging_setup import default_log_path, setup_logging

    if log_dir is not None:
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"nightly_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"
    else:
        path = default_log_path("nightly_pipeline")
    return setup_logging(
        "nightly_pipeline",
        log_file=path,
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )


# 数据更新.exe 最久等待 15 分钟：2026-12-29 实测一次正常同步（下载 .ldb + 等上游
# 响应重试 + 写 manifest）耗时 5 分钟以上，旧的 300s 上限会提前杀掉仍在同步的
# 客户端；manifest 空闲后仍会被 _wait_updater_process 更快地强关 GUI。
DATA_UPDATE_MAX_WAIT_SECONDS = 900.0
DATA_UPDATE_TIMEOUT_SECONDS = float(
    os.environ.get("NIGHTLY_DATA_UPDATE_TIMEOUT", str(int(DATA_UPDATE_MAX_WAIT_SECONDS)))
)


def _probe_stockdb_latest_daily(day: str) -> str:
    """读本地 stockdb 里基准股 000001 的最新日线日期（YYYY-MM-DD），失败返回空串。"""
    from zstock.common.utils.stockdb_utils import StockDbClient

    start = (
        datetime.strptime(day, "%Y-%m-%d") - timedelta(days=14)
    ).strftime("%Y-%m-%d")
    client = StockDbClient()
    client.connect()
    frames = client.get_bars(["000001"], start, day, frequency="1d")
    frame = frames.get("000001")
    if frame is None or getattr(frame, "empty", True):
        return ""
    if "trade_date" not in getattr(frame, "columns", []):
        return ""
    dates = [
        str(x)[:10]
        for x in frame["trade_date"].tolist()
        if str(x or "").strip()
    ]
    return max(dates) if dates else ""


async def _stockdb_has_daily_bar(day: str) -> bool:
    """校验本地 stockdb 是否已有 day 当天的日线（用于「无需更新」误报兜底）。"""
    try:
        latest = await asyncio.to_thread(_probe_stockdb_latest_daily, day)
    except Exception as e:
        logger.error("校验 stockdb 本地库最新日线失败: %s", e)
        return False
    if latest:
        logger.info("stockdb 本地库最新日线=%s（目标日 %s）", latest, day)
    return bool(latest and latest >= day)


async def _verify_local_daily_bar(target_day: str, reason: str) -> None:
    """无 manifest 更新证据时，确认本地 stockdb 已含目标交易日日线（仅交易日）。

    2026-12-25 18:00 事故：数据更新.exe 运行 90s 后 manifest 无变化被 idle 强杀，
    _run_stockdb_update 仍按成功返回，随后 sync_ohlcv 写入 0 行个股日线，页面
    收益曲线只能沿用前一交易日。这里在 idle 强杀分支补一次本地库实测；先查数据，
    已有目标日日线（补跑历史日/同日重复执行）直接放行；缺线时仅交易日判失败，
    休市日与交易日历不可用时保守跳过，避免误报。
    """
    from zstock.common.utils.common_utils import trading_day_status_async

    # 补跑历史日/同日重复执行时本地库通常已有该日日线，先查数据直接放行，
    # 连交易日历接口都不用碰；只有确实缺线时才需要确认是不是交易日。
    if await _stockdb_has_daily_bar(target_day):
        return
    # 事件循环里只读内存缓存、冷缓存退 worker 线程并限时，避免 akshare 无超时的
    # 网络请求把整条夜跑流水线卡住；超时/失败按未知（None）处理，不误判失败。
    status = await trading_day_status_async(
        target_day, timeout=_CALENDAR_CHECK_TIMEOUT_SECONDS
    )
    if status is not True:
        return
    raise RuntimeError(
        f"{reason}，且本地 stockdb 尚无 {target_day} 日线："
        "上游 stockdb 数据源可能尚未发布当日数据或同步失败，"
        "请检查 D:\\stockdb\\sync_url.txt 与数据更新.exe 日志"
    )


async def _run_stockdb_update(day: Optional[str] = None) -> Dict[str, Any]:
    """夜跑准备步骤：先跑 stockdb 数据更新.exe，把当天本地库同步到最新。

    这是 2026-12-15 事故后补的：之前夜跑只从 stockdb 本地库读、从不更新它，
    某天没手动跑数据更新.exe，本地库就停在 T-1，夜跑同步的也是 T-1，最后
    完整性抽查才发现当天只有 4 条指数。根因在数据更新没做，但只看流水线日志
    根本看不出来（六步全"成功"，只有抽查失败）。

    update_data() 内部是同步阻塞的 subprocess 调用（等 GUI 客户端退出），放
    线程池里跑，避免卡住和 Web API/Monitor 共享的事件循环。用 asyncio.to_thread
    而不是 run_in_executor：后者不复制 ContextVar，子线程日志会丢掉当前任务
    的日志归属（夜跑日志里看不到"启动 stockdb 数据更新"这类关键行）。
    """
    from zstock.common.utils.stockdb_utils import terminate_stockdb_updater_orphans, update_data

    target_day = str(day or _today())[:10]
    terminate_stockdb_updater_orphans()
    result = await asyncio.to_thread(
        update_data,
        wait=True,
        timeout=DATA_UPDATE_TIMEOUT_SECONDS,
        kill_on_timeout=True,
    )
    # update_data 在 Windows 上会按 manifest 空闲强关 GUI；再清一遍残留子进程。
    terminate_stockdb_updater_orphans()
    running = bool(result.get("running"))
    returncode = result.get("returncode")
    closed_after_idle = bool(result.get("closed_after_idle"))
    manifest_updated = bool(result.get("manifest_updated"))
    if running:
        terminate_stockdb_updater_orphans()
        raise RuntimeError(
            f"stockdb 数据更新在 {DATA_UPDATE_TIMEOUT_SECONDS:.0f}s 内仍未结束，"
            "已尝试强制结束；请检查任务管理器是否还有 数据更新.exe / stockdb.exe"
        )
    # 数据更新.exe 是 Windows GUI，退出码不能作为成败判据：
    #   - 同步完常不关窗口，夜跑按 manifest 稳定/超时 taskkill，退出码常为 1；
    #   - 库已最新/周末无增量时程序自行退出，退出码也常为 1。
    # 这两种都不代表同步失败。真正可信的"确实写了本地库"信号是 manifest 在本次
    # 运行期间被更新（manifest_updated）或 GUI 被 idle 规则结束（closed_after_idle）。
    # 但「库已最新/无增量自行退出」时 manifest 也不会变——这时不能再只看
    # manifest，否则会把一次正常的 no-op 误判成失败（2026-12-19 误报的残留
    # 分支）。退出码非0 + 非 idle + manifest 未变时，先核对本地 stockdb 是否
    # 已经有目标日数据：有就按「无需更新」成功处理；没有/核对失败才判真失败。
    if returncode not in (0, None) and not closed_after_idle and not manifest_updated:
        if await _stockdb_has_daily_bar(target_day):
            logger.error(
                "数据更新.exe 退出码 %s 且 manifest 未更新，但 stockdb 本地库"
                "已有 %s 日线，按「无需更新」处理",
                returncode, target_day,
            )
            return {
                "ok": True,
                "returncode": returncode,
                "closed_after_idle": False,
                "manifest_updated": False,
                "noop_verified": True,
            }
        raise RuntimeError(
            f"数据更新.exe 退出码 {returncode}: "
            f"{(result.get('stderr') or result.get('stdout') or '')[-500:]}"
        )
    if closed_after_idle:
        await _verify_local_daily_bar(
            target_day, "数据更新.exe 已按 manifest 空闲规则结束（未更新 manifest）"
        )
        logger.info(
            "stockdb 数据更新完成（GUI 未自行退出，已按 manifest 空闲规则结束，code=%s）",
            returncode,
        )
    elif manifest_updated:
        logger.info(
            "stockdb 数据更新完成（GUI 自行退出 code=%s，但 manifest 已更新=同步成功）",
            returncode,
        )
    else:
        logger.info("stockdb 数据更新完成")
    return {
        "ok": True,
        "returncode": returncode,
        "closed_after_idle": closed_after_idle,
        "manifest_updated": manifest_updated,
    }


def _run_isolated(coro_factory: Callable[[], Awaitable[Any]]) -> Any:
    """在独立事件循环 + 隔离 PG 连接池会话里跑夜跑的同步协程。

    Web「立即跑」从 FastAPI 主循环/线程池进来时，外层可能已用 ContextVar 注入
    了属于主循环的连接池；内层再 asyncio.run 开新事件循环时，psycopg 的异步
    任务/后台线程若共用外层池会串事件循环，且 sync_ohlcv.main 收尾的
    close_storage() 会误关外层共享的全局池。这里与
    web/backend/job_scripts/_base.py 的 run_async_with_isolated_db 同口径：
    在 isolated_storage_session 内把 ContextVar 覆盖成临时池，跑完只关临时池，
    不碰外层全局池。
    """
    from zstock.data_management.db.connection import isolated_storage_session

    async def _runner() -> Any:
        async with isolated_storage_session(max_size=8):
            return await coro_factory()

    return asyncio.run(_runner())


def run_stockdb_update_sync(day: Optional[str] = None) -> Dict[str, Any]:
    """同步入口：供 18:00 盘后复盘等同步任务复用夜跑的 stockdb 数据更新步骤。

    _run_stockdb_update 内部用 asyncio.to_thread 跑阻塞的 update_data() 并复制
    ContextVar（保留当前任务的日志归属），这里只负责给它开一个事件循环，
    GUI 判定 / manifest 空闲 / no-op 校验等全部沿用夜跑同一份实现。
    """
    return _run_isolated(lambda: _run_stockdb_update(day))


async def _run_ohlcv_sync(start: str, end: str) -> Dict[str, Any]:
    from zstock.data_management.script import sync_ohlcv

    return await sync_ohlcv.main([
        "--freq", "1d",
        "--start", start,
        "--end", end,
        "--newest-first",
        "--require-end-day-bars",
    ])


def run_ohlcv_sync_sync(start: str, end: str) -> Dict[str, Any]:
    """同步入口：供 18:00 盘后复盘复用夜跑的第三步「同步日线 OHLCV」。

    只开事件循环调用夜跑同一份 _run_ohlcv_sync；本地 D:\\stockdb 更新后还
    必须把日线导入 PostgreSQL（ohlcv 表），影子账收益曲线/最大回撤读的才是当日新数据。
    """
    return _run_isolated(lambda: _run_ohlcv_sync(start, end))


async def _run_capital_flow_sync(start: str, end: str) -> int:
    from zstock.data_management.script.sync_capital_flow import sync_capital_flow_range

    # 与 _run_ohlcv_sync 的 --require-end-day-bars 同口径：交易日结束日资金流
    # 写 0 条也不能按成功收口，否则 20:00 夜跑/18:00 盘后复盘会用陈旧资金流
    # 继续预计算因子；补跑历史日与同日重复执行由「先查数据」保证幂等。
    return await sync_capital_flow_range(start, end, require_end_day_flow=True)


def run_capital_flow_sync_sync(start: str, end: str) -> int:
    """同步入口：供 18:00 盘后复盘复用夜跑的第四步「同步资金流」。"""
    return _run_isolated(lambda: _run_capital_flow_sync(start, end))


async def _run_lhb_sync(start: str, end: str) -> Dict[str, Any]:
    from zstock.data_management.script.sync_lhb import sync_lhb_range

    return await sync_lhb_range(start, end)


def _nightly_precompute_service() -> "FactorPrecomputeService":
    """夜跑预计算并发：默认略高于旧版 (1/2/2)，且可用 ZSTOCK_PRECOMPUTE_* 覆盖。

    2026-12-19 日志：5 个交易日、5640 只股票、workers=1 时单日 compute≈65–90s，
    5 日合计约 6 分钟纯计算；预加载 ~85s（其中板块 OHLCV 聚合 ~35s）。
    """
    from zstock.factor_management.script.precompute_factors import FactorPrecomputeService

    cpu = os.cpu_count() or 8
    env_compute = os.environ.get("ZSTOCK_PRECOMPUTE_WORKERS")
    env_load = os.environ.get("ZSTOCK_PRECOMPUTE_LOAD_WORKERS")
    env_query = os.environ.get("ZSTOCK_PRECOMPUTE_QUERY_WORKERS")
    compute = int(env_compute) if env_compute else min(4, max(1, cpu // 4))
    load = int(env_load) if env_load else min(6, max(2, cpu // 4))
    query = int(env_query) if env_query else min(8, max(4, cpu // 2))
    logger.info(
        "因子预计算并发: compute=%d load=%d query=%d (CPU=%d，可用环境变量覆盖)",
        compute,
        load,
        query,
        cpu,
    )
    return FactorPrecomputeService(
        compute_workers=compute,
        load_workers=load,
        query_workers=query,
    )


async def _run_precompute(start: str, end: str, lookback: int) -> Dict[str, Any]:
    from zstock.data_management.db.connection import init_storage

    init_storage()
    service = _nightly_precompute_service()
    return await service.precompute_date_range(start, end, lookback_days=lookback)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="每晚 stockdb 同步 + 因子预计算")
    p.add_argument("--sync-days", type=int, default=15, help="同步回看自然日，默认 15")
    p.add_argument("--factor-days", type=int, default=5, help="因子计算回看自然日，默认 5")
    p.add_argument("--lookback", type=int, default=120, help="因子滚动窗口天数，默认 120")
    p.add_argument("--start", default=None, help="覆盖同步/因子起始日 YYYY-MM-DD")
    p.add_argument("--end", default=None, help="覆盖结束日 YYYY-MM-DD，默认今天")
    p.add_argument("--skip-sync", action="store_true", help="跳过 stockdb 同步")
    p.add_argument(
        "--skip-data-update",
        action="store_true",
        help="跳过 stockdb 数据更新.exe（本地库已确认最新、或离线测试时用）",
    )
    p.add_argument("--skip-ohlcv", action="store_true", help="跳过日线同步")
    p.add_argument("--skip-flow", action="store_true", help="跳过资金流同步")
    p.add_argument("--skip-lhb", action="store_true", help="跳过龙虎榜同步")
    p.add_argument("--skip-factors", action="store_true", help="跳过因子预计算")
    p.add_argument(
        "--log-dir",
        default=None,
        help="日志目录（默认项目根 logs/）",
    )
    return p.parse_args(argv)


def _broker_account(day: str) -> Optional[Dict[str, Any]]:
    """day 收盘后的券商真实持仓：先直接查 QMT，QMT 关了就用当天 15:01 存的那份。"""
    from zstock.common.utils.common_utils import shanghai_now_iso
    from zstock.data_management import shadow_store
    from zstock.order_management.broker import XtQuantExecutor

    now = shanghai_now_iso()
    # 下一个交易日 9:15 之后持仓会变，不能再当成 day 的收盘持仓
    if (now[:10] == day and now[11:16] >= "15:00") or (now[:10] > day and now[11:16] < "09:15"):
        try:
            account = XtQuantExecutor().account_snapshot()
            if account is not None:
                return account
        except Exception as exc:  # noqa: BLE001
            logger.info("夜跑时 QMT 不可用，改用收盘时存的持仓: %s", exc)
    return (shadow_store.load_receipt(day) or {}).get("broker_account")


async def _run_shadow(end: Optional[str] = None) -> Dict[str, Any]:
    """同步和因子都成功后，按库里最新的沪深300交易日写影子账。"""
    from zstock.data_management.stores import market_store
    from zstock.strategy_management.live_target import write_shadow_snapshot

    # 补跑历史结束日时必须用 end 截断行情日：库里的行情基础数据不在清库范围，
    # 常常比指定结束日新（如结束日 12-11、库里已到 12-18）。若这里不按 end 取，
    # 影子账会拿库里最新的行情算，生成与结束日完全脱节的标签日（12-11 → 12-21）。
    # 实时定时任务 end=当天，库里最新也=当天，加不加截断结果一致，不受影响。
    day = await market_store.latest_trade_date_on_or_before(end, "D", "399300")
    if not day:
        raise RuntimeError("没有沪深300日线，不能写影子账")
    logger.info("影子账交易日 %s source=ohlcv end=%s", day, end or "无")

    # 2026-12-16 事故：股票日线已到 12-16，但 stock_sdk 缺 normalize_code，
    # 399300 走 akshare 降级时当天指数还没更新，影子账就退回 12-15。上层日志
    # 仍报"已写入"，看起来像没产出，实际是沿用了旧快照。这里显式对比全市场
    # 最新交易日，落后时给出可操作的告警。
    stock_day = await market_store.latest_trade_date_on_or_before(end, "D")
    stale = bool(stock_day and day < stock_day)
    if stale:
        logger.error(
            "影子账交易日 %s 落后于全市场最新交易日 %s：多半是沪深300指数当天"
            "尚未入库；本次按 %s 重算覆盖旧快照，但这一步会记为失败，待指数"
            "补齐后重跑夜跑才会生成新日期",
            day, stock_day, day,
        )

    # 影子账标签日是下一交易日。先刷新当年和次年日历。
    # 同步失败不改走「只跳周末」：标签日函数在日历缺失时会直接失败。
    try:
        from datetime import date as _date
        from zstock.data_management.script.sync_trade_calendar import sync_years

        signal_year = int(str(day)[:4])
        sync_years(signal_year, max(signal_year, _date.today().year + 1))
    except Exception as exc:  # noqa: BLE001
        logger.error("交易日历同步失败，影子账标签日无法按开市日计算: %s", exc)

    from zstock.monitor_management.collectors import label_day_after_signal_day

    label_day = label_day_after_signal_day(day)
    account = await asyncio.to_thread(_broker_account, day)
    if account is None:
        logger.error("拿不到 %s 的券商真实持仓，本次沿用影子持仓，目标可能和账户脱节", day)
    else:
        logger.info("当前持仓取自券商（%s）: %s", account.get("captured_at"), account.get("holdings"))
    payload = await write_shadow_snapshot(
        day, snapshot_trade_date=label_day, broker_account=account
    )
    logger.info(
        "影子账已写入 %s（行情截止 %s）grade=%s holdings=%s",
        label_day,
        day,
        payload.get("market_grade"),
        len(payload.get("holdings") or []),
    )
    if stale:
        # 不能让"写了一份旧日期快照"冒充当天成功：否则夜跑 ok=True、页面显示
        # 正常，用户却拿不到当天目标仓。计入 errors 后 overall ok=False 并告警。
        raise RuntimeError(
            f"影子账交易日 {day} 落后于全市场最新交易日 {stock_day}："
            "沪深300指数尚未入库，未生成当日快照"
        )
    return payload


async def run_nightly(args: argparse.Namespace) -> int:
    from zstock.data_management.script.nightly_pipeline_lock import nightly_pipeline_locked

    with nightly_pipeline_locked() as lock_ok:
        if not lock_ok:
            msg = "已有夜跑实例在运行（pipeline.lock），本次拒绝启动"
            args.errors = [f"pipeline: {msg}"]
            failures = StepFailures()
            step, name = _STEP_LABELS["pipeline"]
            failures.add(step, name, msg, log=False)
            args.failed_steps = failures.items
            logger.error(msg)
            return 1
        return await _run_nightly_body(args)


async def _run_nightly_body(args: argparse.Namespace) -> int:
    end = args.end or _today()
    sync_start = args.start or _days_ago(int(args.sync_days))
    factor_start = args.start or _days_ago(int(args.factor_days))
    summary: Dict[str, Any] = {
        "end": end,
        "sync_start": sync_start,
        "factor_start": factor_start,
        "steps": {},
    }
    t0 = datetime.now()
    logger.info("=" * 60)
    logger.info("每晚流水线开始  end=%s sync=%s~  factors=%s~ lookback=%s", end, sync_start, factor_start, args.lookback)
    logger.info("=" * 60)

    # 第一步：先确保 stockdb.exe 本地服务已启动并监听 127.0.0.1:7899。
    # 服务被关掉时，哪怕「数据更新.exe」把本地数据拉齐，后面各步读 7899
    # 仍然全部失败；这一步失败直接终止流水线，不浪费时间跑注定失败的下游。
    from zstock.common.utils.stockdb_utils import ensure_stockdb_service

    _begin_step("service")
    try:
        summary["steps"]["service"] = {"ok": True, **ensure_stockdb_service()}
        _end_step("service", summary["steps"]["service"])
    except Exception as e:
        summary["steps"]["service"] = f"fail: {e}"
        logger.error("启动 stockdb 本地服务失败: %s\n%s", e, traceback.format_exc())
        _end_step("service", {"ok": False, "error": str(e)})
        args.errors = [f"service: {e}"]
        failures = StepFailures()
        _record_step_error(failures, args.errors, "service", e)
        failures.finalize(summary)
        args.failed_steps = list(summary["failed_steps"])
        return 1

    errors: List[str] = []
    failures = StepFailures()
    # critical_errors 只收数据更新/行情/资金流/因子预计算这几步——它们是策略
    # 当天打分真正依赖的数据，任意一步没跑成，当天目标仓的试算（影子账）就建立在
    # 残缺数据上，必须跳过。errors 收全部步骤的失败，用于整体 ok/exit code
    # 判断和调度层告警，范围更宽，但不是"要不要跑影子账"的判断依据——否则
    # 龙虎榜/完整性抽查这类目前不影响选股打分的辅助步骤失败，会连带把影子
    # 账也挡掉，没必要。
    critical_errors: List[str] = []

    # 第二步：先跑 stockdb 数据更新.exe，把当天行情拉进本地库。2026-12-15 之前
    # 没有这一步：夜跑只读本地库、从不更新它，某天忘了手动双击数据更新.exe，
    # 本地库停在 T-1，整晚六步全"成功"却同步的是旧数据，直到最后的完整性抽查
    # 才发现当天只有 4 条指数。这里把它接进来，失败按关键步骤处理（后续同步
    # 读到的仍是旧数据，影子账必须跳过）。--skip-data-update 供离线测试/确认
    # 库已是最新时用。
    if not args.skip_data_update:
        _begin_step("data_update")
        try:
            result = await _run_stockdb_update(end)
            summary["steps"]["data_update"] = {"ok": True, **(result or {})}
            _end_step("data_update", summary["steps"]["data_update"])
        except Exception as e:
            _record_step_error(failures, errors, "data_update", e)
            critical_errors.append(f"data_update: {e}")
            summary["steps"]["data_update"] = f"fail: {e}"
            logger.error("stockdb 数据更新失败: %s\n%s", e, traceback.format_exc())
            _end_step("data_update", {"ok": False, "error": str(e)})
    else:
        summary["steps"]["data_update"] = "skipped"
        _begin_step("data_update")
        _end_step("data_update", {"ok": True, "skipped": "--skip-data-update"})

    if not args.skip_sync and not args.skip_ohlcv:
        _begin_step("ohlcv")
        try:
            result = await _run_ohlcv_sync(sync_start, end)
            summary["steps"]["ohlcv"] = {"ok": True, **(result or {})}
            _end_step("ohlcv", summary["steps"]["ohlcv"])
        except Exception as e:
            # sync_ohlcv.main 现在会在有失败批次时主动 raise，这里不能再把
            # "跑完没抛异常"当成"今天数据齐了"——批次级失败必须算真失败，
            # 阻断后面的影子账，否则策略层会悄悄读到不完整的当天数据。
            _record_step_error(failures, errors, "ohlcv", e)
            critical_errors.append(f"ohlcv: {e}")
            summary["steps"]["ohlcv"] = f"fail: {e}"
            logger.error("ohlcv 同步失败: %s\n%s", e, traceback.format_exc())
            _end_step("ohlcv", {"ok": False, "error": str(e)})
    else:
        summary["steps"]["ohlcv"] = "skipped"
        _begin_step("ohlcv")
        _end_step("ohlcv", {"ok": True, "skipped": True})

    if not args.skip_sync and not args.skip_flow:
        _begin_step("capital_flow")
        try:
            n = await _run_capital_flow_sync(sync_start, end)
            summary["steps"]["capital_flow"] = {"ok": True, "written": n}
            _end_step("capital_flow", summary["steps"]["capital_flow"])
        except Exception as e:
            # 同上：sync_capital_flow_range 现在批次失败会 raise，不再是
            # "写了 n 条就永远标 ok" 的硬编码。
            _record_step_error(failures, errors, "capital_flow", e)
            critical_errors.append(f"capital_flow: {e}")
            summary["steps"]["capital_flow"] = f"fail: {e}"
            logger.error("资金流同步失败: %s\n%s", e, traceback.format_exc())
            _end_step("capital_flow", {"ok": False, "error": str(e)})
    else:
        summary["steps"]["capital_flow"] = "skipped"
        _begin_step("capital_flow")
        _end_step("capital_flow", {"ok": True, "skipped": True})

    if not args.skip_sync and not args.skip_lhb:
        _begin_step("lhb")
        try:
            result = await _run_lhb_sync(sync_start, end)
            summary["steps"]["lhb"] = {"ok": True, **(result or {})}
            _end_step("lhb", summary["steps"]["lhb"])
        except Exception as e:
            # 龙虎榜加分因子目前不在生效权重表里（active_factors.force 没有
            # longhu_board_bonus），这一步失败只计入 errors 影响整体 ok/
            # 告警，不计入 critical_errors——不应该因为一个当前不影响选股
            # 打分的辅助数据源失败，就连带把下面的因子预计算、影子账都挡掉。
            _record_step_error(failures, errors, "lhb", e)
            summary["steps"]["lhb"] = f"fail: {e}"
            logger.error("龙虎榜同步失败: %s\n%s", e, traceback.format_exc())
            _end_step("lhb", {"ok": False, "error": str(e)})
    else:
        summary["steps"]["lhb"] = "skipped"
        _begin_step("lhb")
        _end_step("lhb", {"ok": True, "skipped": True})

    if not args.skip_factors:
        _begin_step("factors")
        try:
            result = await _run_precompute(factor_start, end, int(args.lookback))
            summary["steps"]["factors"] = result
            _end_step("factors", result)
        except Exception as e:
            _record_step_error(failures, errors, "factors", e)
            critical_errors.append(f"factors: {e}")
            summary["steps"]["factors"] = f"fail: {e}"
            logger.error("因子预计算失败: %s\n%s", e, traceback.format_exc())
            _end_step("factors", {"ok": False, "error": str(e)})
    else:
        summary["steps"]["factors"] = "skipped"
        _begin_step("factors")
        _end_step("factors", {"ok": True, "skipped": True})

    if not critical_errors:
        _begin_step("shadow")
        try:
            summary["steps"]["shadow"] = await _run_shadow(end)
            _end_step("shadow", summary["steps"]["shadow"])
        except Exception as e:
            _record_step_error(failures, errors, "shadow", e)
            critical_errors.append(f"shadow: {e}")
            summary["steps"]["shadow"] = f"fail: {e}"
            logger.error("影子账失败: %s\n%s", e, traceback.format_exc())
            _end_step("shadow", {"ok": False, "error": str(e)})
    else:
        summary["steps"]["shadow"] = "skipped"
        _begin_step("shadow")
        _end_step("shadow", {"ok": True, "skipped": "前置关键步骤失败"})

    # 2026-12-11 新增：前 5 步各自内部都有批次级终止检查（sync_ohlcv.py /
    # sync_capital_flow.py / sync_lhb.py / precompute_factors.py），终止后
    # 会在各自下一批次边界 fail-fast，这里上层 try/except 会接住那个异常
    # 记成 errors 然后继续走下一步——但下一步一进自己的循环也会立刻再次
    # 检查到同一个终止标记、同样 fail-fast，不会真的把整段剩余工作跑完。
    # 唯一没有任何检查点的是这最后一步（完整性抽查，单次查询不是循环），
    # 这里补一次，跳过这一步，不让它在终止之后还去跑一次完整的审计查询。
    # 不往外 raise——和上面五步同一个约定（记进 errors，照常走到函数末尾
    # 做清理/返回），job_store 自己会在协程正常返回后再检查
    # job.abort_requested 并覆盖成"已手动终止"，不需要这里额外抛异常。
    aborted = False
    try:
        from zstock.common.job_context import check_job_aborted

        check_job_aborted()
    except ImportError:
        pass
    except Exception as e:
        aborted = True
        _record_step_error(failures, errors, "completeness", e)
        summary["steps"]["completeness"] = "skipped: 已手动终止"
        logger.error("完整性抽查跳过：%s", e)
        _begin_step("completeness")
        _end_step("completeness", {"ok": True, "skipped": "已手动终止"})

    if not aborted:
        _begin_step("completeness")
        try:
            from zstock.data_management.script.audit_db_completeness import quick_completeness_check

            check = await quick_completeness_check(end)
            summary["steps"]["completeness"] = check
            _end_step("completeness", check)
            if not check.get("ok"):
                # 完整审计脚本本身能发现重复键/日期缺口，但从来没有接入任何自动化
                # 流程——写得再好也没人会在它之外发现"今晚数据其实不全"。这里只
                # 接一个最小子集（覆盖率），覆盖率不达标就算这一步失败，和其它
                # 步骤一样推进 errors，触发调度层的失败告警（见 nightly_scheduler）。
                _record_step_error(
                    failures, errors, "completeness",
                    f"最近 10 天全市场日线覆盖率 "
                    f"{check.get('calendar_coverage_pct')}% 低于阈值",
                )
                logger.error("完整性抽查未达标: %s", check)
        except Exception as e:
            _record_step_error(failures, errors, "completeness", e)
            summary["steps"]["completeness"] = f"fail: {e}"
            logger.error("完整性抽查异常: %s\n%s", e, traceback.format_exc())
            _end_step("completeness", {"ok": False, "error": str(e)})

    elapsed = (datetime.now() - t0).total_seconds()
    summary["elapsed_sec"] = round(elapsed, 1)
    summary["ok"] = not errors
    logger.info("=" * 60)
    logger.info("每晚流水线结束  ok=%s  耗时 %.1fs  errors=%s", summary["ok"], elapsed, errors or "无")
    logger.info("摘要: %s", summary)
    logger.info("=" * 60)

    # 2026-12-11 新增：之前调用方（nightly_scheduler._execute()/web 手动触发）
    # 只拿到这个函数最终的 0/1 退出码，六步具体哪一步、为什么失败全部留在
    # 这份函数内部的 errors 列表里，调度状态和 Job 结果里永远只能看到
    # "退出码 1"——用户点"立即跑夜跑"遇到失败，必须靠人（我）去翻当天完整
    # 日志文件才能找到真正原因（这次就是完整性抽查没过，不是同步/因子算崩了）。
    # 不改返回类型（CLI main() 仍然要这里是纯 int 退出码，一堆现有测试也在
    # 断言 int），而是把 errors 挂到 args 这个本来就是调用方传进来、可写的
    # 对象上——调用方 await 完之后自己读 getattr(args, "errors", None)，
    # 不用的调用方（CLI/现有测试）完全不受影响。
    args.errors = list(errors)
    # 与另三个定时任务共用同一 failed_steps 契约：步骤名 + 失败原因。
    # 保留 args.errors / int 退出码，CLI 与现有测试完全兼容。
    failures.finalize(summary)
    args.failed_steps = list(summary["failed_steps"])

    try:
        from zstock.data_management.db.connection import close_storage

        close_storage()
    except Exception:
        pass

    return 0 if not errors else 1


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    log_path = _setup_logging(Path(args.log_dir) if args.log_dir else None)
    logger.info("日志文件: %s", log_path)
    return asyncio.run(run_nightly(args))


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    raise SystemExit(main())
