"""「因子 / 流水线（手动）」里 4 个「（结束时间）」按钮的执行体。

与定时调度器的「立即跑」不同：这里**不碰调度器单例**（不动 running / last_run /
next_run / state 文件），只是把同一套执行体按指定交易日跑一次，作为普通异步任务
记进「异步任务」列表。这样补跑历史某天不会把常驻调度器的状态、下一拍时间打乱。

「以结束日期为准」的具体口径：把所选的「结束」日期当作任务执行日，时刻取该任务
自己的定点时间（8:00 盘前体检 / 9:15 盘中首拍 / 18:00 盘后复盘 / 20:00 夜跑），
影子账、今日委托、报告、日结摘要与对账落库都按这一天取数。开始日期不参与。

注意：除盘中补跑已跳过 QMT 报单外，其余仍是真实链路（盘后会写订单回写与
日结对账、夜跑会写影子账、盘前会推企微），不是模拟回放；确认弹窗里已明确提示。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any, Dict

# 4 个新 action，与 /api/data/trigger 的 action 字段一一对应。
TASK_ACTIONS = ("task_premarket", "task_intraday", "task_postmarket", "task_nightly")

TASK_LABELS = {
    "task_premarket": "8:00盘前体检任务（结束时间）",
    "task_intraday": "9:15到14:55盘中任务（结束时间）",
    "task_postmarket": "18:00盘后复盘任务（结束时间）",
    "task_nightly": "20:00夜间计算任务（结束时间）",
}

# 与 job_scripts 里各调度单例的定点时间一致。
TASK_CLOCK = {
    "task_premarket": "08:00:00",
    "task_intraday": "09:15:00",
    "task_postmarket": "18:00:00",
    "task_nightly": "20:00:00",
}

# 与各调度器的 log_name 一致，让手动跑的日志落进同一个文件夹。
TASK_LOG_NAME = {
    "task_premarket": "premarket_review",
    "task_intraday": "trading_intraday",
    "task_postmarket": "postmarket_review",
    "task_nightly": "nightly_pipeline",
}


def normalize_day(day: str) -> str:
    """校验并返回 YYYY-MM-DD；无效日期直接抛错，不静默退回今天。"""
    text = str(day or "").strip()
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d")
    except ValueError as e:
        raise ValueError(f"无效的结束日期: {text!r}（应为 YYYY-MM-DD）") from e
    return parsed.strftime("%Y-%m-%d")


def target_now(action: str, day: str) -> datetime:
    """该任务在指定交易日「定点时刻」的 datetime。"""
    if action not in TASK_ACTIONS:
        raise ValueError(f"未知的手动任务 action: {action}")
    return datetime.strptime(
        f"{normalize_day(day)} {TASK_CLOCK[action]}", "%Y-%m-%d %H:%M:%S"
    )


def _run_premarket(now: datetime) -> Dict[str, Any]:
    """8:00 盘前体检：复用 premarket_review 的 now 参数，影子账/系统日志都按 now 取。

    不走 premarket_0800.run()：它内部 datetime.now() 且 _sync_task_report() 也按
    今天落盘，会把补跑结果写进错误日期。run() 里的 env 加载与 event_source 在这里
    原样补上。
    """
    from zstock.common.utils.db_utils import _load_project_env
    from zstock.monitor_management.event_log import event_source
    from zstock.monitor_management.script import premarket_review

    _load_project_env()
    cfg = premarket_review._load_config()
    with event_source("premarket_review"):
        # backfill=True：跳过实时快讯/QMT ping，避免运行时刻的数据混进历史日结论。
        return premarket_review._run_collected(
            cfg, now, use_llm=True, push=True, backfill=True
        )


def _run_intraday(now: datetime) -> Dict[str, Any]:
    """9:15~14:55 盘中任务：run(now=...) 本来就支持指定时刻，跑一拍（9:15 首拍）。

    补跑用 skip_qmt_orders=True 跳过全部报单/撤单步骤：9:15 集合竞价照常按目标日
    影子账生成调仓订单并以 created 落库 MongoDB（qmt_submitted=false / source=backfill
    标记供盘后对账识别），但绝不向 QMT 桥报单；风控卖出/补发/撤挂/盘尾避险整段跳过。
    定时调度器与「立即跑」无参调用 intraday_0930.run()，默认不跳过，下单链路不受影响。
    """
    from web.backend.job_scripts import intraday_0930

    return intraday_0930.run(now=now, skip_qmt_orders=True)


def _run_postmarket(now: datetime) -> Dict[str, Any]:
    """18:00 盘后复盘：直接调 _run_collected(now, day=...)，采集/报告/对账都按该日。"""
    from zstock.monitor_management.event_log import event_source
    from web.backend.job_scripts import postmarket_1800

    day = now.strftime("%Y-%m-%d")
    with event_source("postmarket_review"):
        return postmarket_1800._run_collected(now, use_llm=True, push=True, day=day)


async def _run_nightly(now: datetime) -> Dict[str, Any]:
    """20:00 夜间计算：走 nightly_pipeline 的 --end，起始日按 --sync-days 从 end 回推。

    不能让 _parse_args([]) 的默认起始日按「今天」算：补跑历史日期时那会得到一个
    晚于 end 的 start，区间直接反了。
    """
    from zstock.data_management.script.nightly_pipeline import _parse_args, run_nightly

    day = now.strftime("%Y-%m-%d")
    args = _parse_args(["--end", day])
    if not args.start:
        args.start = (now - timedelta(days=int(args.sync_days))).strftime("%Y-%m-%d")
    code = await run_nightly(args)
    if code != 0:
        from zstock.common.job_context import StepFailures

        # 夜跑已统一 failed_steps（中文步号 + 步骤名 + 原因），优先用它，
        # 让手动补跑失败时也能在任务列表看到「哪一步」失败，而非只有 key:reason。
        detail = StepFailures.format_detail(getattr(args, "failed_steps", None))
        if not detail:
            detail = "；".join(getattr(args, "errors", None) or [])
        raise RuntimeError((detail or f"nightly_pipeline 失败（退出码 {code}）")[:400])
    return {"ok": True, "start": args.start, "end": day}


async def run_manual_task(action: str, day: str) -> Dict[str, Any]:
    """在 /api/data/trigger 的隔离任务里调用，返回精简、可 JSON 序列化的结果。

    各执行体的完整返回值可能很大（逐笔委托/影子账持仓/AI 结论），不作为 job.result
    落库；关键状态由这里摘要，完整过程仍留在任务日志与各自的报告文件里。
    """
    now = target_now(action, day)
    trade_date = now.strftime("%Y-%m-%d")

    if action == "task_nightly":
        detail = await _run_nightly(now)
    else:
        # 前 3 个执行体是同步函数，且内部会自己 asyncio.run 开隔离事件循环；
        # 必须放进线程，否则会在 job_store 隔离任务的运行中循环里触发
        # "asyncio.run() cannot be called from a running event loop"。
        runners = {
            "task_premarket": _run_premarket,
            "task_intraday": _run_intraday,
            "task_postmarket": _run_postmarket,
        }
        detail = await asyncio.to_thread(runners[action], now)

    if not isinstance(detail, dict):
        detail = {"value": detail}
    status = detail.get("status")
    from web.backend.job_result import manual_task_ok

    ok = manual_task_ok(detail)
    out = {
        "ok": ok,
        "action": action,
        "trade_date": trade_date,
        "ran_at": now.isoformat(sep=" "),
        "status": status,
        "message": str(detail.get("message") or "")[:240],
    }
    if not ok:
        out["error"] = str(
            detail.get("error") or detail.get("message") or f"任务执行失败 status={status}"
        )[:240]
    # 夜跑的起止区间对排查很有用，其它任务不需要额外字段。
    if action == "task_nightly":
        out["start"] = detail.get("start")
        out["end"] = detail.get("end")
    if action == "task_intraday":
        # 盘中 result 的 status=ok 只代表"这一拍走完"，9:15 集合竞价报单是
        # 单独的子结果，失败时不会改外层 status。若只记 status/message（空），
        # 页面会显示任务完成但当日没有订单，且完全没有线索。这里把关键收口
        # 摘要进 job.result，失败时给出明确文案。
        auction = detail.get("morning_auction") or {}
        out["orders_submitted"] = int(detail.get("orders_submitted") or 0)
        out["auction_status"] = auction.get("status")
        # 补跑只落库不报单：把生成并落库的订单数带出来，避免页面看到 0 委托
        # 就误以为「没跑出数据」。真实报单路径不产生这个字段。
        generated = int(auction.get("orders_generated") or detail.get("orders_generated") or 0)
        if generated:
            out["orders_generated"] = generated
        if auction.get("status") == "error" and not out["message"]:
            out["message"] = (
                f"9:15 集合竞价报单失败：{auction.get('error') or '未知原因'}"
            )[:240]
    return out
