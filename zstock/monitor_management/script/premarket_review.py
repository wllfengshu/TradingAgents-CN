"""盘前体检：读取当天影子账 + 策略摘要 + 前一晚夜跑日志 + 财经快讯，交给 LLM 结合策略与影子仓分析；
分析完成即推送企微（可用 --no-push 关闭）。本地报告每次都会写一份。

用法：
    python -m zstock.monitor_management.script.premarket_review
    python -m zstock.monitor_management.script.premarket_review --no-push   # 只看本地报告，不发企微
    python -m zstock.monitor_management.script.premarket_review --no-llm   # 连 AI 分析也跳过，只收集数据

定时调度（随 Web API 启动，见 web/backend/job_scripts/premarket_0800.py）：
    python -m web.backend.job_scripts.premarket_0800 --run-once
    python -m web.backend.job_scripts.premarket_0800 --time 08:00
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zstock.common.job_context import (
    StepFailures,
    log_payload as _shared_log_payload,
    step_end,
    step_start,
)
from zstock.common.logging_setup import output_dir

logger = logging.getLogger(__name__)

OUTPUT_DIR = output_dir("premarket")

_RISK_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}
_RISK_LABEL = {"none": "正常", "low": "轻微", "medium": "中等", "high": "严重"}

PREMARKET_SYSTEM_PROMPT = """你是量化交易系统「智股 ZStock」的盘前风控官。用户消息里包含：
① 策略核心规则（红黄绿灯、影子账字段含义）；② 今日影子账目标（灯色、持仓）；
③ **§0.5 规则引擎硬结论**（优先）；④ 昨晚夜跑与 Web/QMT 日志摘要；⑤ 财经快讯（仅供参考，勿用盘中快讯时间判断数据是否新鲜）。

你必须**先按策略规则解读影子仓**（例如红灯 defense 应对齐低波债基/黄金，不应重仓个股），再判断系统是否允许 09:25 安全下单。
同一自然日日志文件里可能有白天手动重跑的 ERROR；**以「夜跑调度 last_status=ok + 当天 shadow 文件存在 + signal_trade_date 合理」为更高优先级**。

只输出一个 JSON 对象，不要 Markdown 代码块包裹，字段严格如下：
{
  "risk_level": "none" | "low" | "medium" | "high",
  "summary": "一两句话：策略姿态 + 系统是否可交易",
  "strategy_readout": "结合灯色/regime/持仓，说明今日策略意图与是否自洽（2~4 句）",
  "issues": ["可执行的具体问题，不要空泛"],
  "recommendation": "开盘前给人操作的结论",
  "premarket_actions": ["建议开盘前人工执行的检查项，3~6 条，即使 risk_level=none 也要列关键项"]
}

risk_level：
- none：影子与策略一致，夜跑可信，无阻塞 09:25 的问题
- low：轻微日志噪音或新闻扰动，不阻塞交易
- medium：signal 偏旧、非致命桥错误、需关注但可先人工确认后交易
- high：缺当天 shadow、signal 严重落后、夜跑失败且目标不可信、QMT 桥不可用且无法下单

若用户消息 §0.5 给出 risk_floor，你输出的 risk_level **不得低于** risk_floor（可更高）。
"""


def _setup_logging() -> Path:
    from zstock.common.logging_setup import default_log_path, setup_logging

    path = default_log_path("premarket_review")
    return setup_logging(
        "premarket_review",
        log_file=path,
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )


def _load_config() -> Dict[str, Any]:
    from zstock.common.config.strategy_config import load_strategy_params

    params = load_strategy_params()
    cfg = dict(params.get("premarket_review") or {})
    cfg.setdefault("risk_alert_threshold", "medium")
    cfg.setdefault("news_limit", 20)
    cfg.setdefault("log_lookback_hours", 16)
    return cfg


def _fmt_holdings(holdings: list) -> str:
    if not holdings:
        return "（空仓）"
    return "、".join(f"{h.get('code')} {float(h.get('weight') or 0):.1%}" for h in holdings)


def _log_payload(title: str, payload: Any) -> None:
    """把某一步的完整输入/输出写进日志，统一复用公共序列化格式。"""
    _shared_log_payload(title, payload, log=logger)


def build_prompt(
    targets: Dict[str, Any],
    health: Dict[str, Any],
    news: Dict[str, Any],
    *,
    rules: Optional[Dict[str, Any]] = None,
    as_of: Optional[datetime] = None,
    backfill: bool = False,
) -> str:
    """as_of 为「按结束日期补跑」传入的目标时刻；不传仍是运行时刻。"""
    from zstock.monitor_management.collectors import BACKFILL_STATE_NOTE
    from zstock.monitor_management.premarket_strategy_brief import (
        build_strategy_brief,
        describe_holdings_for_ai,
        expected_posture_hint,
    )
    from zstock.monitor_management.premarket_rules import format_rules_for_prompt

    lines = [f"# 盘前体检 {(as_of or datetime.now()).strftime('%Y-%m-%d %H:%M')}", ""]
    lines.append(build_strategy_brief())
    lines.append("")
    if rules:
        lines.extend(format_rules_for_prompt(rules))

    lines.append("## 1. 当天影子账调仓目标（前一晚 20:00 夜跑写入）")
    if not targets.get("available"):
        lines.append(f"- ⚠️ 拿不到调仓目标: {targets.get('error')}")
    else:
        stale = targets.get("stale_days")
        stale_note = ""
        if stale is not None and stale > 1:
            stale_note = f"（⚠️ 距今 {stale} 天前的旧数据，不是最新交易日算出来的）"
        lines.append(f"- 执行标签 trade_date: {targets.get('trade_date')} {stale_note}")
        lines.append(
            f"- signal_trade_date（行情截止日）: {targets.get('signal_trade_date') or '（JSON 未提供）'}"
        )
        lines.append(
            f"- 市场灯色: {targets.get('market_grade')}  "
            f"仓位状态: {targets.get('book_state')}  "
            f"市场状态: {targets.get('regime')}"
        )
        lines.append(
            f"- 策略一致性提示: {expected_posture_hint(targets.get('market_grade'), targets.get('book_state'), targets.get('holdings') or [])}"
        )
        lines.append("- 目标持仓明细:")
        lines.extend(describe_holdings_for_ai(targets.get("holdings") or []))
    lines.append("")

    log_day = (health.get("log_date") or targets.get("trade_date") or "")
    nightly_log_day = health.get("nightly_log_date") or log_day
    if log_day:
        if nightly_log_day and nightly_log_day != log_day:
            lines.append(
                f"（系统日志仅统计自然日 {log_day}；夜跑日志读执行日 {nightly_log_day}）"
            )
        else:
            lines.append(f"（系统日志仅统计自然日 {log_day}）")
    lines.append("")
    lines.append("## 2. 系统运行状况")
    if backfill:
        lines.append(BACKFILL_STATE_NOTE)
    sched = health.get("nightly_scheduler") or {}
    if not sched.get("available"):
        lines.append(f"- ⚠️ 拿不到夜跑调度状态: {sched.get('error')}")
    else:
        lines.append(
            f"- 夜跑调度: enabled={sched.get('enabled')} last_run={sched.get('last_run')} "
            f"last_status={sched.get('last_status')} last_message={sched.get('last_message')}"
        )

    nightly_log = health.get("nightly_log_errors") or {}
    if not nightly_log.get("available"):
        lines.append(f"- ⚠️ 拿不到夜跑日志: {nightly_log.get('error')}")
    elif nightly_log.get("stale"):
        lines.append(f"- ⚠️ 最新夜跑日志文件 {nightly_log.get('file')} 已经是 {nightly_log.get('mtime')} 的旧文件，今晚可能没跑")
    elif nightly_log.get("lines"):
        if nightly_log.get("filtered_after"):
            lines.append(
                f"- 夜跑日志 {nightly_log.get('file')}（仅 {nightly_log['filtered_after']} 之后，忽略更早的手动重跑噪音）报错/警告："
            )
        else:
            lines.append(f"- 夜跑日志 {nightly_log.get('file')} 里的报错/警告：")
        for line in nightly_log["lines"][-15:]:
            lines.append(f"  - {line}")
    else:
        lines.append(f"- 夜跑日志 {nightly_log.get('file')} 没有报错")

    backend = health.get("web_backend_errors") or {}
    if not backend.get("available"):
        lines.append(f"- ⚠️ 拿不到 Web 后端日志: {backend.get('error')}")
    elif backend.get("lines"):
        lines.append("- Web 后端日志里的报错/警告：")
        for line in backend["lines"][-15:]:
            lines.append(f"  - {line}")
    else:
        lines.append("- Web 后端日志没有报错")

    if rules is not None and rules.get("qmt_ok") is False:
        qmt_fail = next(
            (c for c in (rules.get("checks") or []) if c.get("id") == "qmt_ping"),
            None,
        )
        detail = (qmt_fail or {}).get("detail") or "connect 失败"
        lines.append(f"- ❌ QMT HTTP 桥实时 ping 验证失败: {detail}")
    bridge = health.get("qmt_bridge") or {}
    if not bridge.get("available"):
        lines.append(f"- ⚠️ QMT 下单桥日志拿不到: {bridge.get('error')}")
    elif bridge.get("events"):
        lines.append("- QMT 下单桥最近的异常事件：")
        for ev in bridge["events"][-15:]:
            lines.append(f"  - {json.dumps(ev, ensure_ascii=False)}")
    elif rules is None or rules.get("qmt_ok") is not False:
        lines.append("- QMT 下单桥日志没有异常事件（未做实时 ping 时以此为准）")

    tt = health.get("trading_tasks") or {}
    tasks = (tt.get("tasks") or {}) if tt.get("available") else {}
    lines.append("")
    lines.append("## 2.5 今日定时任务（09:25 早盘等）")
    if not tasks:
        lines.append("- ⚠️ 未读取到交易任务调度状态")
    else:
        for key, st in tasks.items():
            if not isinstance(st, dict):
                continue
            if not st.get("available"):
                lines.append(f"- {key}: ⚠️ {st.get('error')}")
            else:
                lines.append(
                    f"- {key}: enabled={st.get('enabled')} "
                    f"last_run={st.get('last_run')} last_status={st.get('last_status')}"
                )
    lines.append("")

    lines.append("## 3. 国内外财经快讯（背景，勿替代系统/影子账事实）")
    if news.get("skipped"):
        # 补跑历史日主动跳过实时快讯：是口径声明，不要写成「拿不到新闻」故障。
        lines.append(f"- 财经快讯：{news.get('error')}")
    elif not news.get("available"):
        lines.append(f"- ⚠️ 拿不到新闻: {news.get('error')}")
    elif not news.get("items"):
        lines.append("- 没有抓到新闻")
    else:
        for item in news["items"]:
            lines.append(f"- [{item.get('published_at')}] {item.get('title')}：{item.get('summary')}")

    return "\n".join(lines)


def _format_wecom_message(
    analysis: Dict[str, Any],
    prompt_summary: str,
    *,
    rules: Optional[Dict[str, Any]] = None,
) -> str:
    level = analysis.get("risk_level", "none")
    label = _RISK_LABEL.get(level, level)
    lines = [f"### 盘前体检：{label}"]
    if analysis.get("risk_level_ai"):
        ai_label = _RISK_LABEL.get(analysis["risk_level_ai"], analysis["risk_level_ai"])
        floor = (rules or {}).get("risk_floor", "?")
        lines.append(
            f"> AI 原判 {ai_label}，规则下限抬升至 {label}（floor={floor}）"
        )
    if rules:
        lines.append(
            f"**规则引擎：** 通过 {rules.get('pass_count', 0)} / 警告 {rules.get('warn_count', 0)} / "
            f"失败 {rules.get('fail_count', 0)}"
        )
    lines.extend(
        [
            f"**{analysis.get('summary') or ''}**",
            "",
        ]
    )
    if analysis.get("strategy_readout"):
        lines.append(f"**策略解读：** {analysis['strategy_readout']}")
        lines.append("")
    issues = analysis.get("issues") or []
    if issues:
        lines.append("**问题：**")
        for issue in issues:
            lines.append(f"- {issue}")
        lines.append("")
    if analysis.get("recommendation"):
        lines.append(f"**建议：** {analysis['recommendation']}")
    actions = analysis.get("premarket_actions") or []
    if actions:
        lines.append("")
        lines.append("**开盘前检查：**")
        for act in actions:
            lines.append(f"- {act}")
    return "\n".join(lines)


def _format_degraded_message(
    health: Dict[str, Any],
    targets: Dict[str, Any],
    reason: Optional[str],
    *,
    rules: Optional[Dict[str, Any]] = None,
) -> str:
    """AI 不可用时的降级告警：只报采集到的客观事实，不做 AI 判断。

    2026-12-14 新增：之前 analysis 为 None（未配 key / 超时 / 返回非 JSON /
    被截断）时整条告警被跳过——系统真出故障又恰好 AI 不可用，就一条消息
    都发不出去。降级消息不依赖 AI，至少让人知道"体检跑过了但 AI 没结论"。
    """
    lines = [
        "### 盘前体检：AI 不可用（降级告警）",
        f"> 原因：{reason or '未知'}",
        "",
    ]
    if rules:
        lines.append(
            f"- **规则引擎：** 通过 {rules.get('pass_count', 0)} / 警告 {rules.get('warn_count', 0)} / "
            f"失败 {rules.get('fail_count', 0)}，risk_floor={rules.get('risk_floor')}"
        )
        for c in rules.get("checks") or []:
            if c.get("status") in ("warn", "fail"):
                lines.append(f"  - [{c.get('status')}] {c.get('name')}: {c.get('detail')}")
        lines.append("")
    if not targets.get("available"):
        lines.append(f"- ⚠️ 调仓目标不可用：{targets.get('error') or '未知原因'}")
    else:
        stale = targets.get("stale_days")
        lines.append(f"- 调仓目标可用（stale_days={stale}）")

    backend = health.get("web_backend_errors") or {}
    if not backend.get("available"):
        lines.append(f"- ⚠️ 拿不到 Web 后端日志：{backend.get('error')}")
    elif backend.get("lines"):
        lines.append(f"- Web 后端报错/警告 {len(backend['lines'])} 条，最近一条：")
        lines.append(f"  - {backend['lines'][-1]}")

    bridge = health.get("qmt_bridge") or {}
    if not bridge.get("available"):
        lines.append(f"- ⚠️ 拿不到 QMT 下单桥日志：{bridge.get('error')}")
    elif bridge.get("events"):
        lines.append(f"- QMT 下单桥异常事件 {len(bridge['events'])} 条，最近一条：")
        lines.append(f"  - {json.dumps(bridge['events'][-1], ensure_ascii=False)}")

    lines.append("")
    lines.append("建议：人工查看 night.log / logs/web_backend/<日期>.log，并检查 AI key 配置。")
    return "\n".join(lines)


def run(*, use_llm: bool = True, push: bool = True) -> Dict[str, Any]:
    from zstock.common.utils.db_utils import _load_project_env
    from zstock.monitor_management.event_log import event_source

    # llm_client/wecom_sender 直接读 os.environ，但这条流程不碰数据库，不会
    # 像别的脚本那样"连库时顺带把 .env 加载进环境变量"，所以这里手动补一下，
    # 不然 DASHSCOPE_API_KEY/WECOM_WEBHOOK_URL 配在 .env 里也读不到。
    _load_project_env()

    cfg = _load_config()
    now = datetime.now()
    with event_source("premarket_review"):
        return _run_collected(cfg, now, use_llm=use_llm, push=push)


def _run_collected(cfg: Dict[str, Any], now: datetime, *, use_llm: bool,
                   push: bool, backfill: bool = False) -> Dict[str, Any]:
    """backfill=True 为「按结束日期补跑历史交易日」：跳过实时快讯与 QMT
    实时 ping，并在 prompt 里声明调度状态的快照口径。实时体检不传，行为不变。
    """
    from zstock.common.job_context import JobStepError
    from zstock.monitor_management import collectors
    from zstock.monitor_management.event_log import record_event
    from zstock.monitor_management.llm_client import LLMUnavailable, analyze
    from zstock.monitor_management.premarket_rules import failed_validation_checks
    from zstock.monitor_management.wecom_sender import WeComUnavailable, send_markdown

    failures = StepFailures()
    shadow_day = collectors.calendar_today(now)
    log_day = collectors.calendar_yesterday(now)
    # 夜跑日志文件按执行当晚的自然日命名：周一盘前要读上周五的，
    # 不能用自然日前一天（周日）——周末不排夜跑，那样必然误报文件不存在。
    nightly_log_day = collectors.previous_trading_day_before(now)
    logger.info(
        "开始收集数据（影子账要求当天 %s；系统日志要求前一天 %s；夜跑日志读执行日 %s；补跑=%s）",
        shadow_day, log_day, nightly_log_day, backfill,
    )
    step_start(1, "收集数据·调仓目标（影子账/策略摘要）", log=logger)
    targets = collectors.collect_target_positions(required_trade_date=shadow_day)
    if not targets.get("available"):
        err = str(targets.get("error") or "当天影子账不可用")
        logger.error("盘前体检终止: %s", err)
        step_end(1, log=logger, payload={"ok": False, "error": err})
        failures.add("第一步", "收集数据·调仓目标", err)
        raise JobStepError("第一步", "收集数据·调仓目标", err)
    step_end(1, log=logger, payload=targets)

    step_start(2, "收集数据·系统状况（健康/夜跑日志 ERROR）", log=logger)
    health = collectors.collect_system_health(
        log_date=log_day,
        nightly_log_date=nightly_log_day,
        # 2026-12-27 修复 P1-6：QMT 桥只在交易日写当日文件，周末/节后盘前读
        # 自然日前一天必然找不到文件（→ 误报「桥没开」且漏掉上一交易日桥错误）。
        # 与夜跑日志同口径，读上一个工作日（周一盘前=上周五）的桥日志。
        bridge_log_date=nightly_log_day,
    )
    step_end(2, log=logger, payload=health)
    logger.info("调仓目标收集完成 targets.available=%s", targets.get("available"))
    # 第二步失败不影响规则引擎与后续步骤，但必须进入最终 failed_steps。
    # 调仓目标不可用已在上面直接终止（raise），走调度层的统一异常收口。
    if health.get("available") is False:
        failures.add("第二步", "收集数据·系统状况",
                     health.get("error") or "系统状况采集失败")

    import asyncio
    from zstock.monitor_management.premarket_rules import (
        apply_risk_floor,
        evaluate_premarket_rules,
    )

    rules = asyncio.run(
        evaluate_premarket_rules(
            targets, health,
            calendar_shadow_day=shadow_day,
            # 补跑历史日时把「全市场最新行情日」截断到执行日之前，与 09:25
            # 早盘报单的新鲜度校验同口径，否则 signal 必然被误判为过旧；
            # 实时体检不传上界、也不跳过实时 ping，口径完全不变。
            market_day_before=shadow_day if backfill else None,
            backfill=backfill,
        )
    )
    rules["nightly_log_filter"] = health.get("nightly_log_errors") or {}
    step_start(3, "规则引擎评估（rules）", log=logger)
    step_end(3, log=logger, payload=rules)
    for check in failed_validation_checks(rules):
        check_name = str(check.get("name") or check.get("id") or "检查项")
        failures.add("第三步", "规则验证失败",
                     f"{check_name}: {check.get('detail') or '未通过'}")

    step_start(4, "收集财经快讯并交给 AI（prompt → analysis）", log=logger)
    news = collectors.collect_news(limit=int(cfg["news_limit"]), backfill=backfill)
    _log_payload("财经快讯 news", news)
    if news.get("available") is False:
        failures.add("第四步", "收集数据·财经快讯",
                     news.get("error") or "财经快讯抓取失败")
    prompt = build_prompt(targets, health, news, rules=rules, as_of=now, backfill=backfill)
    # 交给 AI 的完整内容（prompt 就是 AI 看到的全部输入）。
    _log_payload("给 AI 的数据 prompt", prompt)

    result: Dict[str, Any] = {
        "generated_at": now.isoformat(sep=" "),
        "targets": targets,
        "health": health,
        "rules": rules,
        "news_count": len(news.get("items") or []),
        "llm_skipped": False,
        "llm_skip_reason": None,
        "analysis": None,
        "pushed": False,
        "push_skip_reason": None,
    }

    analysis: Optional[Dict[str, Any]] = None
    if use_llm:
        try:
            analysis = analyze(prompt, system_prompt=PREMARKET_SYSTEM_PROMPT)
            ai_level = str(analysis.get("risk_level") or "none").lower()
            floor = str(rules.get("risk_floor") or "none").lower()
            final_level = apply_risk_floor(ai_level, floor)
            if final_level != ai_level:
                analysis["risk_level_ai"] = ai_level
                analysis["risk_level"] = final_level
            else:
                analysis["risk_level"] = final_level
            result["analysis"] = analysis
            # AI 返回的完整结构化结果。
            _log_payload("AI 返回的数据 analysis", analysis)
            logger.info(
                "AI 分析完成 risk_level=%s (floor=%s)",
                analysis.get("risk_level"),
                floor,
            )
        except LLMUnavailable as e:
            failures.add("第四步", "AI 分析", e)
            result["llm_skipped"] = True
            result["llm_skip_reason"] = str(e)
            logger.error("AI 分析跳过: %s", e)
        if not analysis and result.get("llm_skip_reason") != "--no-llm":
            # LLMUnavailable 已记过具体原因，这里只补「返回空对象」的情况
            if not any(
                item["step"] == "第四步" and item["name"] == "AI 分析"
                for item in failures.items
            ):
                failures.add("第四步", "AI 分析",
                             result.get("llm_skip_reason") or "AI 未返回分析结论")
    else:
        result["llm_skipped"] = True
        result["llm_skip_reason"] = "--no-llm"
        record_event(
            "ai",
            "skipped",
            "未调用 AI（--no-llm）",
            detail={"error": "--no-llm", "prompt_chars": len(prompt)},
        )
    step_end(4, log=logger, payload={"analysis": analysis,
                                     "llm_skipped": result["llm_skipped"],
                                     "llm_skip_reason": result["llm_skip_reason"]})

    step_start(5, "企微推送（message）", log=logger)
    if push and analysis:
        level = analysis.get("risk_level", "none")
        message = _format_wecom_message(analysis, prompt, rules=rules)
        _log_payload("给企微推送的数据 message", message)
        try:
            send_markdown(message)
            result["pushed"] = True
            logger.info("已推送企微 risk_level=%s（全量推送）", level)
        except WeComUnavailable as e:
            failures.add("第五步", "企微推送", e)
            result["push_skip_reason"] = str(e)
            logger.error("推送跳过: %s", e)
    elif push:
        # 这里同时覆盖 analysis is None 和 analysis == {}（模型返回空对象/
        # 非 dict 被兜成空）：两种都等于"AI 没有给出结论"，都按降级告警处理。
        # 2026-12-14 修复：这里原来只记一条本地事件、完全不推送。AI 不可用
        # （超时/非 JSON/未配 key）往往和"系统真出故障"同时发生，恰恰是最
        # 需要告警的时候，却被静默跳过。现在退化成只推客观数据的降级告警；
        # 只有显式 --no-llm（明确表示不想调 AI）才保持不推送。
        if result.get("llm_skip_reason") == "--no-llm":
            result["push_skip_reason"] = "AI 分析跳过（--no-llm），只写本地报告"
            record_event(
                "wecom",
                "skipped",
                result["push_skip_reason"],
                detail={"error": result["push_skip_reason"]},
            )
        else:
            message = _format_degraded_message(
                health, targets, result.get("llm_skip_reason"), rules=rules
            )
            # 降级推送的内容同样要留痕（AI 不可用时唯一的对外输出）。
            _log_payload("给企微推送的数据 message（降级）", message)
            try:
                send_markdown(message)
                result["pushed"] = True
                logger.error(
                    "AI 不可用（%s），已推送降级体检告警", result.get("llm_skip_reason")
                )
            except WeComUnavailable as e:
                failures.add("第五步", "企微推送（降级告警）", e)
                result["push_skip_reason"] = str(e)
                logger.error("降级告警推送跳过: %s", e)
    elif not push:
        result["push_skip_reason"] = "--no-push"
        record_event(
            "wecom",
            "skipped",
            "未推送企微（--no-push）",
            detail={"error": "--no-push"},
        )
    step_end(5, log=logger, payload={"pushed": result["pushed"],
                                     "push_skip_reason": result["push_skip_reason"]})

    # 统一收口：任一步失败最终都记 error 并附失败步骤/原因（与另三个定时任务同口径）。
    failures.finalize(result)
    _write_report(now, prompt, result)
    return result


def _write_report(now: datetime, prompt: str, result: Dict[str, Any]) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    day = now.strftime("%Y-%m-%d")
    json_path = OUTPUT_DIR / f"{day}.json"
    md_path = OUTPUT_DIR / f"{day}.md"

    json_path.write_text(
        json.dumps({**result, "prompt": prompt}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    analysis = result.get("analysis")
    rules = result.get("rules")
    lines = [prompt, "", "---", ""]
    if rules:
        lines.append("## 规则引擎汇总（代码）")
        lines.append(
            f"通过 {rules.get('pass_count', 0)} / 警告 {rules.get('warn_count', 0)} / "
            f"失败 {rules.get('fail_count', 0)}；risk_floor={rules.get('risk_floor')}"
        )
        for c in rules.get("checks") or []:
            lines.append(f"- [{c.get('status')}] {c.get('name')}: {c.get('detail')}")
        lines.append("")
    if analysis:
        level = analysis.get("risk_level", "none")
        lines.append(f"## AI 分析结果：{_RISK_LABEL.get(level, level)}")
        lines.append(analysis.get("summary") or "")
        if analysis.get("strategy_readout"):
            lines.append("")
            lines.append(f"策略解读：{analysis['strategy_readout']}")
        if analysis.get("issues"):
            lines.append("")
            lines.append("问题：")
            for issue in analysis["issues"]:
                lines.append(f"- {issue}")
        if analysis.get("recommendation"):
            lines.append("")
            lines.append(f"建议：{analysis['recommendation']}")
        if analysis.get("premarket_actions"):
            lines.append("")
            lines.append("开盘前检查：")
            for act in analysis["premarket_actions"]:
                lines.append(f"- {act}")
    else:
        lines.append(f"## AI 分析：跳过（{result.get('llm_skip_reason')}）")
    lines.append("")
    if result.get("pushed"):
        lines.append("已推送企微。")
    else:
        lines.append(f"未推送企微：{result.get('push_skip_reason')}")
    lines.extend(StepFailures.report_lines(result.get("failed_steps")))

    md_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("本地报告已写入 %s / %s", md_path, json_path)


def _parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="盘前体检：调仓目标 + 系统日志 + 新闻 -> AI 分析 -> 企微告警")
    p.add_argument("--no-llm", action="store_true", help="跳过 AI 分析，只收集数据写本地报告")
    p.add_argument("--no-push", action="store_true", help="不发企微，只写本地报告")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    log_path = _setup_logging()
    logger.info("日志文件: %s", log_path)
    result = run(use_llm=not args.no_llm, push=not args.no_push)
    logger.info(
        "盘前体检结束 risk_level=%s pushed=%s",
        (result.get("analysis") or {}).get("risk_level"),
        result.get("pushed"),
    )
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    raise SystemExit(main())
