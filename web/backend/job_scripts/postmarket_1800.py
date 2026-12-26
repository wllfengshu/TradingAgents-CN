"""18:00 盘后复盘任务：收集今天各定时任务的执行情况 + 今日委托结果 + 系统日志，
交给 LLM 判断有没有问题，达到阈值才发企微，最后复用夜跑逻辑同步 stockdb 本地行情、当日日线与资金流。
不管 AI/企微能不能用，本地报告每次都写。

和盘前体检是同一套模式（收集 → AI → 阈值推送 → 本地报告），只是体检对象换成
「今天一天的任务执行情况」。复盘读的 state 文件仍是各任务脚本写入的原路径。

独立运行：
    python -m web.backend.job_scripts.postmarket_1800 --run-once
    python -m web.backend.job_scripts.postmarket_1800 --no-llm
    python -m web.backend.job_scripts.postmarket_1800 --no-push
    python -m web.backend.job_scripts.postmarket_1800          # 常驻定点调度
"""
from __future__ import annotations

import argparse
import json
import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

from zstock.common.logging_setup import output_dir

from ._base import (
    OUTPUT_ROOT,
    PROJECT_ROOT,
    StepFailures,
    _now,
    _setup_logging,
    JobScheduler,
    default_hhmm,
    log_step,
    run_async_with_isolated_db,
    run_standalone,
    write_task_report,
)

logger = logging.getLogger(__name__)

# 与另外 6 个任务同一套报告目录：output/postmarket/<交易日>.md。
OUTPUT_DIR = OUTPUT_ROOT / "postmarket"

_RISK_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}
_RISK_LABEL = {"none": "正常", "low": "轻微", "medium": "中等", "high": "严重"}

# 复盘要读的各调度器状态文件（相对 PROJECT_ROOT），键是展示名。
# 4 个调度任务的 state 全部统一在项目根 output/<key>/scheduler_state.json。
# 路径与各 job 脚本的 state_path 严格一致，不能改。
# 用 output_dir() 而不是 _base.OUTPUT_ROOT：后者会被 UT 的 tmp_path 顶掉，
# 模块导入时 relative_to(PROJECT_ROOT) 就会抛 ValueError。
_TRADING_OUT = str(output_dir().relative_to(PROJECT_ROOT)).replace("\\", "/")
_SCHEDULER_STATES = {
    "8:00盘前体检": f"{_TRADING_OUT}/premarket/scheduler_state.json",
    # 早盘集合竞价（原 9:15）与盘尾避险已并入盘中任务，只留一个盘中 state。
    "9:15~15:01盘中任务(含9:15集合竞价报单/14:00撤挂/14:55盘尾避险/15:01收盘回报核对)": f"{_TRADING_OUT}/intraday/scheduler_state.json",
    "18:00盘后复盘": f"{_TRADING_OUT}/postmarket/scheduler_state.json",
    "20:00夜间计算": f"{_TRADING_OUT}/nightly/scheduler_state.json",
}


def _load_config() -> Dict[str, Any]:
    from zstock.common.config.strategy_config import load_strategy_params

    params = load_strategy_params()
    cfg = dict(params.get("postmarket_review") or {})
    cfg.setdefault("risk_alert_threshold", "medium")
    cfg.setdefault("news_limit", 20)
    cfg.setdefault("log_lookback_hours", 12)
    return cfg


def collect_task_states(day: Optional[str] = None) -> Dict[str, Any]:
    """读各定时任务最近一次运行状态，按目标日/非目标日标注新鲜度。

    day 为「按结束日期手动执行」传入的交易日；不传仍按今天（定时/立即跑路径）。
    """
    today = day or _now().strftime("%Y-%m-%d")
    states: Dict[str, Any] = {}
    for label, rel in _SCHEDULER_STATES.items():
        path = PROJECT_ROOT / rel
        entry: Dict[str, Any] = {"available": False}
        if not path.is_file():
            entry["error"] = f"无状态文件: {rel}"
            states[label] = entry
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            entry["error"] = f"读取失败: {e}"
            states[label] = entry
            continue
        last_run = str(data.get("last_run") or "")
        entry.update({
            "available": True,
            "enabled": data.get("enabled"),
            "last_run": last_run or None,
            "last_status": data.get("last_status"),
            "last_message": data.get("last_message"),
            "ran_today": last_run[:10] == today,
        })
        states[label] = entry
    return states


def collect_today_orders(day: Optional[str] = None) -> Dict[str, Any]:
    """从 Mongo 拉目标交易日的委托，按状态、方向、代码汇总。

    day 为「按结束日期手动执行」传入的交易日；不传仍按今天（定时/立即跑路径）。
    Web 进程内由「立即跑」触发时，job_store 已在主循环开了 Motor client；
    直接复用 db_manager.mongo_db 会报 "attached to a different loop"。
    和其它交易任务一样走隔离会话：在独立事件循环里开临时连接，
    用 get_database() 取当前会话注入的库（Motor Database 不能做布尔判断）。
    """
    from zstock.order_management.orders import ORDER_COLLECTION_NAME

    target_day = day or _now().strftime("%Y-%m-%d")
    out: Dict[str, Any] = {"available": False, "total": 0, "by_status": {},
                           "by_direction": {}, "bond_bought": 0, "items": [], "error": None}
    try:
        async def _query():
            from zstock.common.utils.db_utils import get_database

            docs = await get_database()[ORDER_COLLECTION_NAME].find(
                {"$or": [
                    {"submitted_at": {"$regex": f"^{target_day}"}},
                    {"created_at": {"$regex": f"^{target_day}"}},
                    {"trade_date": target_day},
                ]}
            ).to_list(length=None)
            return docs or []

        docs = run_async_with_isolated_db(_query)
        by_status: Dict[str, int] = {}
        by_direction: Dict[str, int] = {}
        items: List[Dict[str, Any]] = []
        bond_bought = 0
        for doc in docs:
            st = str(doc.get("status") or "unknown")
            dr = str(doc.get("direction") or "unknown")
            by_status[st] = by_status.get(st, 0) + 1
            by_direction[dr] = by_direction.get(dr, 0) + 1
            code = str(doc.get("stock_code") or "")
            if dr == "buy" and code in {"511090", "511090.SH"} and st in {"pending", "partial", "filled", "partial_filled"}:
                bond_bought += 1
            # 逐笔明细也留下来：只有按状态/方向汇总的数字时，盘后日志看不出
            # 今天到底生成了哪些单、被拒的原因、成交价量各是多少。
            items.append({
                "order_id": doc.get("order_id"),
                "stock_code": doc.get("stock_code") or doc.get("code"),
                "direction": doc.get("direction"),
                "volume": doc.get("volume"),
                "price_type": doc.get("price_type"),
                "price": doc.get("price"),
                "status": doc.get("status"),
                "filled_volume": doc.get("filled_volume"),
                "filled_price": doc.get("filled_price"),
                "xt_order_id": doc.get("xt_order_id"),
                # 券商拒单/撤单失败的原因写在 rejection_reason，早期单据用 reject_reason；
                # 只取后一个会让「未成交 / 失败订单」的拒单原因整列显示「—」。
                "reject_reason": doc.get("reject_reason") or doc.get("rejection_reason"),
                "submitted_at": doc.get("submitted_at"),
                "created_at": doc.get("created_at"),
                "trade_date": doc.get("trade_date"),
            })
        log_step("第一步", f"今日委托逐笔明细（共 {len(items)} 笔）", items)
        out.update({
            "available": True,
            "total": len(docs),
            "by_status": by_status,
            "by_direction": by_direction,
            "bond_bought": bond_bought,
            "items": items,
        })
    except Exception as e:
        out["error"] = str(e)[:300]
        logger.error("读取今日委托失败: %s", e)
    return out


def collect_shadow_snapshot(day: Optional[str] = None) -> Dict[str, Any]:
    """读目标交易日影子账快照（与 09:15 早盘同一文件），供 AI 对照当日委托。

    day 为「按结束日期手动执行」传入的交易日；不传仍按今天（定时/立即跑路径）。
    """
    from zstock.monitor_management.collectors import calendar_today, collect_target_positions

    shadow_day = day or calendar_today()
    raw = collect_target_positions(required_trade_date=shadow_day)
    holdings = raw.get("holdings") or []
    out = {
        "available": bool(raw.get("available")),
        "required_trade_date": shadow_day,
        "trade_date": raw.get("trade_date"),
        "market_grade": raw.get("market_grade"),
        "book_state": raw.get("book_state"),
        "volatility_regime": raw.get("volatility_regime"),
        "holdings": [
            {"code": str(h.get("code") or ""), "weight": float(h.get("weight") or 0.0)}
            for h in holdings if str(h.get("code") or "").strip()
        ],
        "error": raw.get("error"),
    }
    # 与早盘/盘中相同：从 MongoDB 读当天影子账快照；拿不到是硬错误——上游 20:00
    # 夜跑没产出当天快照，早盘/盘中任务都因此停摆，复盘必须把它记成 error，
    # 不能只留一条 WARNING 却让任务状态仍显示 ok。报告/告警照常产出，
    # 因为「暴露这个问题」正是复盘的价值，不在采集阶段直接抛异常停摆。
    if not out["available"]:
        logger.error("盘后复盘影子账不可用: %s", out["error"])
    return out


def build_prompt(tasks: Dict[str, Any], orders: Dict[str, Any],
                 health: Dict[str, Any], news: Dict[str, Any],
                 shadow: Optional[Dict[str, Any]] = None,
                 *, as_of: Optional[datetime] = None,
                 backfill: bool = False) -> str:
    """as_of 为「按结束日期补跑」传入的目标时刻；不传仍是运行时刻。"""
    from zstock.monitor_management.collectors import BACKFILL_STATE_NOTE

    lines = [f"# 盘后复盘 {(as_of or _now()).strftime('%Y-%m-%d %H:%M')}", ""]

    lines.append("## 1. 今天各定时任务执行情况")
    lines.append("判定口径：只有「今日已跑」且 last_status 为失败时，才算今天的新故障；"
                 "「今天没有运行记录」或 last_status 失败但 last_run 是往日，均为历史遗留状态，"
                 "不要当成今日新发生的问题写入 issues。")
    for label, st in tasks.items():
        if not st.get("available"):
            lines.append(f"- {label}: ⚠️ {st.get('error')}")
        elif st.get("ran_today"):
            lines.append(
                f"- {label}: 【今日已跑】last_run={st.get('last_run') or '—'} "
                f"last_status={st.get('last_status')} "
                f"last_message={st.get('last_message')}"
            )
        else:
            lines.append(
                f"- {label}: 【今日未运行｜历史状态，非今日故障】"
                f"上次 {st.get('last_run') or '—'} status={st.get('last_status')} "
                f"enabled={st.get('enabled')}"
            )
    lines.append("")

    lines.append("## 2. 今日委托结果")
    if not orders.get("available"):
        lines.append(f"- ⚠️ 拿不到今日委托: {orders.get('error')}")
    elif orders.get("total", 0) == 0:
        lines.append("- 今天没有任何委托记录")
    else:
        lines.append(f"- 委托总数: {orders['total']}")
        lines.append(f"- 按状态: {json.dumps(orders.get('by_status') or {}, ensure_ascii=False)}")
        lines.append(f"- 按方向: {json.dumps(orders.get('by_direction') or {}, ensure_ascii=False)}")
        lines.append(f"- 30 年国债(511090)买入笔数: {orders.get('bond_bought', 0)}")
        items = orders.get("items") or []
        if items:
            lines.append(f"- 委托逐笔明细（{len(items)} 笔，最多列 50 笔）:")
            for item in items[:50]:
                lines.append(f"  - {json.dumps(item, ensure_ascii=False, default=str)}")
            if len(items) > 50:
                lines.append(f"  - ...其余 {len(items) - 50} 笔略")
    lines.append("")

    lines.append("## 3. 影子账目标（本交易日标签，早盘下单依据）")
    shadow = shadow or {}
    if not shadow.get("available"):
        lines.append(f"- ⚠️ 拿不到影子账快照: {shadow.get('error')}")
    else:
        lines.append(f"- 快照交易日: {shadow.get('trade_date')}")
        lines.append(
            f"- 市场灯色/状态: {shadow.get('market_grade')} / "
            f"{shadow.get('book_state')}"
        )
        from zstock.common.config.strategy_config import load_strategy_params
        from zstock.strategy_management.market_book import (
            VOLATILITY_REGIME_LABELS,
            normalize_volatility_regime,
        )

        brake = (load_strategy_params().get("book_regime") or {}).get("volatility_brake") or {}
        vol_regime = normalize_volatility_regime(dict(shadow), brake)
        lines.append(
            f"- 市场波动: {VOLATILITY_REGIME_LABELS.get(vol_regime, vol_regime)}"
        )
        holdings = shadow.get("holdings") or []
        lines.append(f"- 目标持仓 {len(holdings)} 只:")
        for h in holdings:
            lines.append(f"  - {h.get('code')}: {h.get('weight')}")
    lines.append("")

    lines.append("## 4. 系统运行状况（今日日志错误/警告）")
    if backfill:
        lines.append(BACKFILL_STATE_NOTE)
    backend = health.get("web_backend_errors") or {}
    if not backend.get("available"):
        lines.append(f"- ⚠️ 拿不到 Web 后端日志: {backend.get('error')}")
    elif backend.get("lines"):
        lines.append("- Web 后端日志报错/警告：")
        for line in backend["lines"][-15:]:
            lines.append(f"  - {line}")
    else:
        lines.append("- Web 后端日志没有报错")
    bridge = health.get("qmt_bridge") or {}
    if not bridge.get("available"):
        lines.append(f"- ⚠️ QMT 下单桥日志拿不到: {bridge.get('error')}")
    elif bridge.get("events"):
        lines.append("- QMT 下单桥异常事件：")
        for ev in bridge["events"][-15:]:
            lines.append(f"  - {json.dumps(ev, ensure_ascii=False)}")
    else:
        lines.append("- QMT 下单桥没有异常事件")
    lines.append("")

    lines.append("## 5. 国内外财经快讯")
    if news.get("skipped"):
        lines.append(f"- 财经快讯：{news.get('error')}")
    elif not news.get("available"):
        lines.append(f"- ⚠️ 拿不到新闻: {news.get('error')}")
    elif not news.get("items"):
        lines.append("- 没有抓到新闻")
    else:
        for item in news["items"]:
            lines.append(f"- [{item.get('published_at')}] {item.get('title')}：{item.get('summary')}")
    return "\n".join(lines)


def _format_wecom_message(analysis: Dict[str, Any]) -> str:
    level = analysis.get("risk_level", "none")
    label = _RISK_LABEL.get(level, level)
    lines = [f"### 盘后复盘：{label}", f"**{analysis.get('summary') or ''}**", ""]
    issues = analysis.get("issues") or []
    if issues:
        lines.append("**问题：**")
        for issue in issues:
            lines.append(f"- {issue}")
        lines.append("")
    if analysis.get("recommendation"):
        lines.append(f"**建议：** {analysis['recommendation']}")
    return "\n".join(lines)


def _format_degraded_message(tasks: Dict[str, Any], orders: Dict[str, Any], reason: Optional[str],
                             shadow: Optional[Dict[str, Any]] = None) -> str:
    lines = ["### 盘后复盘：AI 不可用（降级告警）", f"> 原因：{reason or '未知'}", ""]
    # 只有「今天真跑了且失败」才算今日故障；往日 error 是历史遗留，单独归到 not_run 一类。
    failed = [f"{k}({v.get('last_status')})" for k, v in tasks.items()
              if v.get("available") and v.get("ran_today")
              and str(v.get("last_status") or "").lower() in {"error", "fail"}]
    not_run = [k for k, v in tasks.items() if v.get("available") and not v.get("ran_today")]
    if failed:
        lines.append(f"- 今日失败任务: {', '.join(failed)}")
    if not_run:
        lines.append(f"- 今天无运行记录: {', '.join(not_run)}")
    if not orders.get("available"):
        lines.append(f"- ⚠️ 今日委托读取失败: {orders.get('error')}")
    else:
        lines.append(f"- 今日委托 {orders.get('total', 0)} 笔，状态 {json.dumps(orders.get('by_status') or {}, ensure_ascii=False)}")
    if shadow and shadow.get("available"):
        targets = ", ".join(f"{h['code']}:{h['weight']}" for h in shadow.get("holdings") or [])
        lines.append(f"- 影子账（{shadow.get('trade_date')}）{len(shadow.get('holdings') or [])} 只：{targets}")
    lines.append("")
    lines.append("建议：人工查看 logs/web_backend/<日期>.log 与任务调度日志，检查 AI key 配置。")
    return "\n".join(lines)


def start_stockdb_service() -> Dict[str, Any]:
    """第六步：确保 D:\\stockdb\\stockdb.exe 本地服务已启动并监听 7899。

    服务被关时「数据更新.exe」与日线/资金流同步都会连不上 7899，这里统一
    复用 stockdb_utils.ensure_stockdb_service() 做幂等启动与就绪探测。
    """
    from zstock.common.utils.stockdb_utils import ensure_stockdb_service

    return ensure_stockdb_service()


def sync_stockdb_data(day: Optional[str] = None) -> Dict[str, Any]:
    """盘后复盘最后一步：更新 stockdb 本地行情 + 同步日线/资金流到 MongoDB。

    三步都复用 20:00 夜跑的实现（run_stockdb_update_sync / run_ohlcv_sync_sync /
    run_capital_flow_sync_sync），不写第二份同步逻辑。只更新本地库不够——影子账
    收益曲线/最大回撤读的是 MongoDB 的 zstock_ohlcv，必须再跑夜跑第三步「同步日线 OHLCV」；
    夜跑第四步「同步资金流」同步当日资金流。
    失败只记 ERROR 与状态栏，不覆盖复盘报告与对账结论
    （20:00 夜跑还会再跑一次并做硬失败判定）。
    """
    from zstock.data_management.script.nightly_pipeline import (
        run_capital_flow_sync_sync,
        run_ohlcv_sync_sync,
        run_stockdb_update_sync,
    )

    target_day = str(day or _now().strftime("%Y-%m-%d"))[:10]
    logger.info("盘后复盘开始同步 stockdb 数据（目标交易日 %s）", target_day)
    try:
        update_out = run_stockdb_update_sync(target_day)
        logger.info("盘后复盘 stockdb 本地库更新完成: %s", update_out)
        ohlcv_out = run_ohlcv_sync_sync(target_day, target_day)
        logger.info("盘后复盘当日日线入库 MongoDB 完成: %s", ohlcv_out)
        flow_out = run_capital_flow_sync_sync(target_day, target_day)
        logger.info("盘后复盘当日资金流入库 MongoDB 完成: %s 条", flow_out)
        return {
            "available": True,
            "ok": True,
            **(update_out or {}),
            "ohlcv": ohlcv_out,
            "capital_flow": flow_out,
        }
    except Exception as e:
        logger.error("盘后复盘 stockdb 数据同步失败: %s", e)
        return {"available": True, "ok": False, "error": str(e)[:300]}


def run(*, use_llm: bool = True, push: bool = True) -> Dict[str, Any]:
    """盘后复盘执行入口（同步，供调度器线程池调用）。"""
    from zstock.common.utils.db_utils import _load_project_env
    from zstock.monitor_management.event_log import event_source

    _load_project_env()
    now = _now()
    with event_source("postmarket_review"):
        return _run_collected(now, use_llm=use_llm, push=push)


def _run_collected(now: datetime, *, use_llm: bool, push: bool,
                   day: Optional[str] = None) -> Dict[str, Any]:
    """day 为「按结束日期手动执行」的目标交易日；不传则全部按 now 的日期。

    定时/立即跑路径行为完全不变（day=None，各采集函数自己取今天）。
    """
    from zstock.monitor_management import collectors
    from zstock.monitor_management.event_log import record_event
    from zstock.monitor_management.llm_client import LLMUnavailable, analyze
    from zstock.monitor_management.wecom_sender import WeComUnavailable, send_markdown

    day_explicit = day is not None
    backfill = day_explicit
    day = day or now.strftime("%Y-%m-%d")
    cfg = _load_config()
    failures = StepFailures()
    recon_skip_reasons: List[str] = []
    block_all_recon = False
    block_daily_recon = False
    logger.info("盘后复盘开始收集数据（目标交易日 %s，补跑=%s）", day, backfill)
    tasks = collect_task_states(day)
    orders = collect_today_orders(day)
    shadow = collect_shadow_snapshot(day)
    # 补跑历史交易日时，lookback 窗口的起点是 datetime.now()-N 小时，会把
    # 运行当天（而非目标日）的 ERROR 混进复盘、并漏掉目标日全天日志。
    # collect_system_health 的 log_date 按自然日过滤 web/桥日志、按
    # nightly_pipeline/{log_date}.log 读夜跑日志，正好是补跑要的口径。
    # 只有显式传 day 的补跑路径启用；定时/立即跑（day=None）仍用原 lookback
    # 窗口，实时行为不变。
    if day_explicit:
        health = collectors.collect_system_health(log_date=day)
    else:
        health = collectors.collect_system_health(lookback_hours=int(cfg["log_lookback_hours"]))
    news = collectors.collect_news(limit=int(cfg["news_limit"]), backfill=backfill)
    # 与盘前体检同一套留痕：采集 → 给 AI → AI 返回 → 给企微，四步完整数据
    # 都写进日志，否则只有"分析完成/已推送"概要，没法还原今天到底看了什么。
    log_step("第一步", "收集数据·定时任务状态", tasks)
    log_step("第一步", "收集数据·今日委托", orders)
    log_step("第一步", "收集数据·影子账户", shadow)
    log_step("第一步", "收集数据·系统运行状况", health)
    log_step("第一步", "收集数据·财经快讯", news)
    # 第一步：逐项记录采集失败。影子账快照与今日委托是下游对账/回写的前置数据，
    # 缺失时终止依赖它们的写库步骤（报告与告警照常产出，用于暴露问题）。
    for label, entry in tasks.items():
        if entry.get("available") is False:
            failures.add("第一步", f"收集数据·定时任务状态（{label}）",
                         entry.get("error") or "无状态文件")
    if orders.get("available") is False:
        failures.add("第一步", "收集数据·今日委托", orders.get("error") or "委托读取失败")
        block_all_recon = True
        recon_skip_reasons.append("今日委托读取失败")
    if not shadow.get("available"):
        failures.add("第一步", "收集数据·影子账户", shadow.get("error") or "影子账快照不可用")
        block_all_recon = True
        recon_skip_reasons.append("影子账缺失")
    if health.get("available") is False:
        failures.add("第一步", "收集数据·系统运行状况", health.get("error") or "系统日志采集失败")
    if news.get("available") is False:
        failures.add("第一步", "收集数据·财经快讯", news.get("error") or "财经快讯抓取失败")
    prompt = build_prompt(tasks, orders, health, news, shadow=shadow,
                          as_of=now, backfill=backfill)
    log_step("第二步", "给AI的数据 prompt", prompt)

    result: Dict[str, Any] = {
        "generated_at": now.isoformat(sep=" "),
        # 基类只认 ok/no_orders 为成功；不带 status 会被记成 error，
        # 连带「立即跑」抛 RuntimeError。复盘只要本地报告写出就算成功。
        "status": "ok", "message": None,
        "llm_skipped": False, "llm_skip_reason": None,
        "analysis": None, "pushed": False, "push_skip_reason": None,
    }

    analysis: Optional[Dict[str, Any]] = None
    if use_llm:
        try:
            analysis = analyze(prompt)
            result["analysis"] = analysis
            log_step("第三步", "AI返回的数据 analysis", analysis)
            logger.info("盘后复盘 AI 分析完成 risk_level=%s", analysis.get("risk_level"))
        except LLMUnavailable as e:
            failures.add("第三步", "AI 分析", e)
            result["llm_skipped"] = True
            result["llm_skip_reason"] = str(e)
            log_step("第三步", "AI返回的数据 analysis（AI 不可用）",
                        {"skipped": True, "reason": str(e)})
    else:
        result["llm_skipped"] = True
        result["llm_skip_reason"] = "--no-llm"
        log_step("第三步", "AI返回的数据 analysis（--no-llm 跳过）",
                    {"skipped": True, "reason": "--no-llm"})

    if push and analysis:
        threshold = str(cfg["risk_alert_threshold"])
        level = analysis.get("risk_level", "none")
        message = _format_wecom_message(analysis)
        will_push = _RISK_ORDER.get(level, 0) >= _RISK_ORDER.get(threshold, 2)
        logger.info("盘后复盘推送判定 risk_level=%s threshold=%s will_push=%s",
                    level, threshold, will_push)
        log_step("第四步", "给企微的数据 message", message)
        if will_push:
            try:
                send_markdown(message)
                result["pushed"] = True
                logger.info("盘后复盘已推送企微 risk_level=%s", level)
            except WeComUnavailable as e:
                failures.add("第四步", "企微推送", e)
                result["push_skip_reason"] = str(e)
        else:
            result["push_skip_reason"] = f"risk_level={level} 低于阈值 {threshold}，不推送"
            record_event("wecom", "skipped", result["push_skip_reason"], detail={"content": message})
    elif push:
        if result.get("llm_skip_reason") == "--no-llm":
            result["push_skip_reason"] = "AI 分析跳过（--no-llm），只写本地报告"
        else:
            message = _format_degraded_message(tasks, orders, result.get("llm_skip_reason"), shadow=shadow)
            log_step("第四步", "给企微的数据 message（降级告警）", message)
            try:
                send_markdown(message)
                result["pushed"] = True
                logger.error("盘后复盘 AI 不可用，已推送降级复盘告警")
            except WeComUnavailable as e:
                failures.add("第四步", "企微推送（降级告警）", e)
                result["push_skip_reason"] = str(e)

    # 状态栏要能看出复盘结论与降级情况，不要只剩「完成 status=ok」。
    # 最终 status 在六步全部收口后按 failures 统一判定：只要任一步失败就记 error，
    # 失败步骤与原因写进 result["failed_steps"] / error / message / 本地报告。
    level = (analysis or {}).get("risk_level")
    bits = [
        f"报告已生成，AI结论={level or '跳过'}",
        "企微已推送" if result["pushed"]
        else f"企微未推送（{result.get('push_skip_reason') or '未达阈值/AI 跳过'}）",
    ]
    if not orders.get("available"):
        bits.append(f"今日委托读取失败: {str(orders.get('error'))[:80]}")
    if result.get("llm_skipped"):
        bits.append(f"AI跳过原因: {str(result.get('llm_skip_reason'))[:80]}")
    if not shadow.get("available"):
        bits.insert(0, "影子账缺失")
    result["message"] = "，".join(bits)

    summary: Dict[str, Any] = {}
    order_recon: Dict[str, Any] = {}
    try:
        from web.backend.daily_trading_summary import build_daily_summary, write_daily_summary_file

        summary = build_daily_summary(day, tasks=tasks, orders=orders, shadow=shadow)
        summary_path = write_daily_summary_file(day, summary)
        result["daily_summary_path"] = str(summary_path)
        log_step("第五步", "日结摘要 daily_summary", summary)
        tracking = summary.get("shadow_tracking") or {}
        if tracking.get("actual_available") is False:
            reason = tracking.get("actual_error") or "实盘账户不可用（total_value<=0）"
            failures.add("第五步", "实盘账户取数（QMT 桥）", reason)
            # 实盘总资产取不到时 total_value=0、L1 偏离=1 都是伪值，
            # 只阻断组合级对账落库，不影响不依赖实盘账户的订单/调仓回写。
            block_daily_recon = True
            recon_skip_reasons.append("实盘账户取数失败")
    except Exception as e:
        failures.add("第五步", "日结摘要", e)
        block_daily_recon = True
        recon_skip_reasons.append("日结摘要写入失败")

    # 上游前置数据（影子账/今日委托）失败时终止整段对账回写与落库；
    # 实盘取数/摘要失败时只跳过组合级对账落库，其余不依赖它的步骤继续。
    # 无论哪种情况，报告、六步日志与企微告警都照常产出，用于暴露问题。
    if block_all_recon:
        reason = (
            f"复盘前置数据失败（{'、'.join(recon_skip_reasons)}），"
            "跳过订单级回写与日结对账落库"
        )
        result["reconciliation_skipped"] = reason
        logger.error("%s", reason)
        log_step("第五步", "日结对账落库 reconciliation（跳过）", {"available": False, "skipped": reason})
    else:
        # 订单级结论回写 zstock_orders：reconcile_status / limit_block_reason。
        try:
            from web.backend.order_reconciliation import reconcile_today_orders

            order_recon = reconcile_today_orders(day)
            result["order_reconciliation"] = order_recon
            log_step("第五步", "订单级对账回写", order_recon)
        except Exception as e:
            failures.add("第五步", "订单级对账回写", e)

        # 订单扫描完整性自检：全量订单数必须等于收益曲线键集分页实际扫描条数。
        # 两者不一致（或扫描超上限）说明账本存在漏读/截断，收益曲线会静默失真，
        # 记入失败步骤触发告警，不让它只在收益页上表现为「曲线忽然变短」。
        try:
            from web.backend.daily_reconciliation import check_order_ledger_integrity

            integrity = check_order_ledger_integrity()
            result["order_ledger_integrity"] = integrity
            log_step("第五步", "订单扫描完整性自检", integrity)
            if not integrity.get("ok"):
                failures.add(
                    "第五步", "订单扫描完整性自检",
                    integrity.get("error") or "自检未通过",
                )
        except Exception as e:
            failures.add("第五步", "订单扫描完整性自检", e)

        # 影子账调仓结果：按订单终态给每只目标标的生成盘后结果，写回回执的
        # postmarket_by_code。必须在订单对账之后（要读 reconcile_status），
        # 供影子账页展示“有没有真的调到目标”，替代早盘 submitted 的误导展示。
        try:
            from web.backend.shadow_rebalance import reconcile_shadow_rebalance

            shadow_recon = reconcile_shadow_rebalance(day)
            result["shadow_rebalance"] = shadow_recon
            log_step("第五步", "影子账调仓结果回写", shadow_recon)
        except Exception as e:
            failures.add("第五步", "影子账调仓结果回写", e)

        # 组合级结论按 trade_date upsert 进 daily_reconciliation，历史可查、不再只靠
        # 会被同日覆盖的 output/daily_summary/<day>.json。
        if block_daily_recon:
            reason = (
                f"复盘数据不完整（{'、'.join(recon_skip_reasons)}），"
                "跳过日结对账落库"
            )
            result["reconciliation_skipped"] = reason
            logger.error("%s", reason)
            log_step("第五步", "日结对账落库 reconciliation（跳过）", {"available": False, "skipped": reason})
        else:
            try:
                from web.backend.daily_reconciliation import (
                    build_reconciliation_doc,
                    save_daily_reconciliation,
                )

                recon_doc = build_reconciliation_doc(
                    day,
                    summary=summary,
                    analysis=analysis,
                    result=result,
                    order_reconciliation=order_recon,
                )
                saved = save_daily_reconciliation(recon_doc)
                result["reconciliation"] = saved
                if not saved.get("available"):
                    failures.add("第五步", "日结对账落库",
                                 saved.get("error") or saved.get("skipped") or "落库失败")
                log_step("第五步", "日结对账落库 reconciliation", recon_doc)
            except Exception as e:
                failures.add("第五步", "日结对账落库", e)

    # 第六步：确保 stockdb.exe 本地服务已启动（7899 端口就绪）。
    # 服务被关会直接导致后续「数据更新.exe」与日线/资金流同步失败，
    # 因此这一步失败必须阻断第七步，并按统一口径记入 failed_steps。
    block_stockdb_sync = False
    try:
        service_start = start_stockdb_service()
        result["stockdb_service"] = service_start
        log_step(6, "启动 stockdb 本地服务", service_start)
    except Exception as e:
        block_stockdb_sync = True
        failures.add("第六步", "启动 stockdb 本地服务", e)
        result["stockdb_service"] = {"ok": False, "error": str(e)[:300]}
        log_step(6, "启动 stockdb 本地服务", result["stockdb_service"])

    # 第七步：更新 stockdb 本地行情 + 同步当日日线与资金流到 MongoDB（复用 20:00 夜跑）。
    if not block_stockdb_sync:
        stockdb_update = sync_stockdb_data(day)
        result["stockdb_update"] = stockdb_update
        log_step(7, "stockdb 数据同步（本地行情 / 日线 / 资金流）", stockdb_update)
        if not stockdb_update.get("ok"):
            err = stockdb_update.get("error") or "stockdb_update.ok=False"
            failures.add("第七步", "stockdb 数据同步", err)
            result["message"] += f"，stockdb 同步失败: {str(err)[:80]}"
    else:
        result["stockdb_update"] = {
            "available": True, "ok": False, "error": "stockdb 服务未就绪，跳过同步",
        }

    # 统一收口：七步中有任何一步失败，最终 status 一律 error，并把失败步骤与
    # 原因写进 error/message/failed_steps，使调度状态、报告与页面口径完全一致。
    failures.finalize(result)

    _write_report(now, prompt, result)
    return result


def _write_report(now: datetime, prompt: str, result: Dict[str, Any]) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    day = now.strftime("%Y-%m-%d")
    json_path = OUTPUT_DIR / f"{day}.json"
    json_path.write_text(
        json.dumps({**result, "prompt": prompt}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    analysis = result.get("analysis")
    lines = [prompt, "", "---", ""]
    if analysis:
        level = analysis.get("risk_level", "none")
        lines.append(f"## AI 分析结果：{_RISK_LABEL.get(level, level)}")
        lines.append(analysis.get("summary") or "")
        if analysis.get("issues"):
            lines.append("")
            lines.append("问题：")
            for issue in analysis["issues"]:
                lines.append(f"- {issue}")
        if analysis.get("recommendation"):
            lines.append("")
            lines.append(f"建议：{analysis['recommendation']}")
    else:
        lines.append(f"## AI 分析：跳过（{result.get('llm_skip_reason')}）")
    lines.append("")
    lines.append("已推送企微。" if result.get("pushed") else f"未推送企微：{result.get('push_skip_reason')}")
    lines.extend(StepFailures.report_lines(result.get("failed_steps")))
    # md 报告与另外 6 个任务共用 _base.write_task_report，保证读写同源。
    md_path = write_task_report("postmarket", day, "\n".join(lines))
    logger.info("盘后复盘报告已写入 %s / %s", md_path, json_path)


_DEFAULT_HHMM = default_hhmm("postmarket", (18, 0))

scheduler = JobScheduler(
    key="postmarket",
    task_name="ZStockPostmarketReview",
    cn_name="18:00盘后复盘",
    hour=_DEFAULT_HHMM[0], minute=_DEFAULT_HHMM[1],
    log_name="postmarket_review",
    executor=run,
)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="盘后复盘：今日任务执行情况 -> AI 分析 -> 企微")
    p.add_argument("--no-llm", action="store_true", help="跳过 AI 分析，只收集数据写本地报告")
    p.add_argument("--no-push", action="store_true", help="不发企微，只写本地报告")
    # 复用 run_standalone 的通用参数（--time/--run-once/--disable），这里额外加 no-llm/no-push。
    args, rest = p.parse_known_args(argv)
    if args.no_llm or args.no_push:
        # 调试分支不走 run_standalone，单独按同一口径初始化 logs/postmarket_review/<日期>.log
        log_path = _setup_logging("postmarket_review")
        logger.info("日志文件: %s", log_path)
        result = run(use_llm=not args.no_llm, push=not args.no_push)
        logger.info("盘后复盘结束 risk_level=%s pushed=%s",
                    (result.get("analysis") or {}).get("risk_level"), result.get("pushed"))
        return 0
    return run_standalone(scheduler, description="ZStock 18:00 盘后复盘", argv=rest)


if __name__ == "__main__":
    raise SystemExit(main())
