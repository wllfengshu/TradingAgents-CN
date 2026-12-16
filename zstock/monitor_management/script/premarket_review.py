"""盘前体检：读取当天影子账 + 前一晚夜跑日志（按执行日命名）+ 财经快讯，交给 LLM 判断有没有问题，
达到阈值才发企微。不管 AI/企微能不能用，本地报告每次都会写一份。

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

logger = logging.getLogger(__name__)

OUTPUT_DIR = Path(__file__).resolve().parent / "output" / "premarket"

_RISK_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}
_RISK_LABEL = {"none": "正常", "low": "轻微", "medium": "中等", "high": "严重"}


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
    """把某一步的完整输入/输出写进日志，便于事后还原每一步的数据。

    盘前体检的四步（采集 → 给 AI → AI 返回 → 给企微）都要留痕，否则日志里
    只有"收集完成/分析完成/已推送"这种概要，出问题时没法判断是哪一步的数据
    出了问题。dict/list 用缩进 JSON 打印，字符串原样打印；序列化失败也不能
    影响主流程，兜底用 repr。
    """
    if isinstance(payload, str):
        body = payload
    else:
        try:
            body = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        except Exception as e:  # pragma: no cover - 仅极端不可序列化对象
            body = f"<序列化失败: {e}> {payload!r}"
    logger.info("\n----- %s -----\n%s\n----- %s 结束 -----", title, body, title)


def build_prompt(targets: Dict[str, Any], health: Dict[str, Any], news: Dict[str, Any]) -> str:
    lines = [f"# 盘前体检 {datetime.now().strftime('%Y-%m-%d %H:%M')}", ""]

    lines.append("## 1. 当天影子账调仓目标（前一晚 20:00 夜跑写入）")
    if not targets.get("available"):
        lines.append(f"- ⚠️ 拿不到调仓目标: {targets.get('error')}")
    else:
        stale = targets.get("stale_days")
        stale_note = ""
        if stale is not None and stale > 1:
            stale_note = f"（⚠️ 距今 {stale} 天前的旧数据，不是最新交易日算出来的）"
        lines.append(f"- 交易日: {targets.get('trade_date')} {stale_note}")
        lines.append(f"- 市场灯色: {targets.get('market_grade')}  仓位状态: {targets.get('book_state')}  市场状态: {targets.get('regime')}")
        lines.append(f"- 目标持仓: {_fmt_holdings(targets.get('holdings') or [])}")
    lines.append("")

    log_day = (health.get("log_date") or targets.get("trade_date") or "")
    if log_day:
        lines.append(f"（系统日志仅统计自然日 {log_day}）")
    lines.append("")
    lines.append("## 2. 系统运行状况")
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

    bridge = health.get("qmt_bridge") or {}
    if not bridge.get("available"):
        lines.append(f"- ⚠️ QMT 下单桥日志拿不到: {bridge.get('error')}")
    elif bridge.get("events"):
        lines.append("- QMT 下单桥最近的异常事件：")
        for ev in bridge["events"][-15:]:
            lines.append(f"  - {json.dumps(ev, ensure_ascii=False)}")
    else:
        lines.append("- QMT 下单桥没有异常事件")
    lines.append("")

    lines.append("## 3. 国内外财经快讯")
    if not news.get("available"):
        lines.append(f"- ⚠️ 拿不到新闻: {news.get('error')}")
    elif not news.get("items"):
        lines.append("- 没有抓到新闻")
    else:
        for item in news["items"]:
            lines.append(f"- [{item.get('published_at')}] {item.get('title')}：{item.get('summary')}")

    return "\n".join(lines)


def _format_wecom_message(analysis: Dict[str, Any], prompt_summary: str) -> str:
    level = analysis.get("risk_level", "none")
    label = _RISK_LABEL.get(level, level)
    lines = [
        f"### 盘前体检：{label}",
        f"**{analysis.get('summary') or ''}**",
        "",
    ]
    issues = analysis.get("issues") or []
    if issues:
        lines.append("**问题：**")
        for issue in issues:
            lines.append(f"- {issue}")
        lines.append("")
    if analysis.get("recommendation"):
        lines.append(f"**建议：** {analysis['recommendation']}")
    return "\n".join(lines)


def _format_degraded_message(
    health: Dict[str, Any],
    targets: Dict[str, Any],
    reason: Optional[str],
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
    lines.append("建议：人工查看 night.log / web_backend.log，并检查 AI key 配置。")
    return "\n".join(lines)


def run(*, use_llm: bool = True, push: bool = True) -> Dict[str, Any]:
    from zstock.common.utils.db_utils import _load_project_env
    from zstock.monitor_management.event_log import event_source

    # llm_client/wecom_sender 直接读 os.environ，但这条流程不碰 Mongo，不会
    # 像别的脚本那样"连库时顺带把 .env 加载进环境变量"，所以这里手动补一下，
    # 不然 DASHSCOPE_API_KEY/WECOM_WEBHOOK_URL 配在 .env 里也读不到。
    _load_project_env()

    cfg = _load_config()
    now = datetime.now()
    with event_source("premarket_review"):
        return _run_collected(cfg, now, use_llm=use_llm, push=push)


def _run_collected(cfg: Dict[str, Any], now: datetime, *, use_llm: bool, push: bool) -> Dict[str, Any]:
    from zstock.monitor_management import collectors
    from zstock.monitor_management.event_log import record_event
    from zstock.monitor_management.llm_client import LLMUnavailable, analyze
    from zstock.monitor_management.wecom_sender import WeComUnavailable, send_markdown

    shadow_day = collectors.calendar_today(now)
    log_day = collectors.calendar_yesterday(now)
    logger.info(
        "开始收集数据（影子账要求当天 %s；系统日志要求前一天 %s）",
        shadow_day,
        log_day,
    )
    targets = collectors.collect_target_positions(required_trade_date=shadow_day)
    if not targets.get("available"):
        err = str(targets.get("error") or "当天影子账不可用")
        logger.error("盘前体检终止: %s", err)
        raise RuntimeError(err)
    health = collectors.collect_system_health(log_date=log_day)
    news = collectors.collect_news(limit=int(cfg["news_limit"]))
    # 每一步的原始数据全部落日志：调仓目标、系统状况、财经快讯。
    _log_payload("步骤1 收集数据·调仓目标 targets", targets)
    _log_payload("步骤1 收集数据·系统状况 health", health)
    _log_payload("步骤1 收集数据·财经快讯 news", news)
    logger.info(
        "数据收集完成 targets.available=%s news.available=%s",
        targets.get("available"), news.get("available"),
    )

    prompt = build_prompt(targets, health, news)
    # 交给 AI 的完整内容（prompt 就是 AI 看到的全部输入）。
    _log_payload("步骤2 给AI的数据 prompt", prompt)

    result: Dict[str, Any] = {
        "generated_at": now.isoformat(sep=" "),
        "targets": targets,
        "health": health,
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
            analysis = analyze(prompt)
            result["analysis"] = analysis
            # AI 返回的完整结构化结果。
            _log_payload("步骤3 AI返回的数据 analysis", analysis)
            logger.info("AI 分析完成 risk_level=%s", analysis.get("risk_level"))
        except LLMUnavailable as e:
            result["llm_skipped"] = True
            result["llm_skip_reason"] = str(e)
            logger.warning("AI 分析跳过: %s", e)
    else:
        result["llm_skipped"] = True
        result["llm_skip_reason"] = "--no-llm"
        record_event(
            "ai",
            "skipped",
            "未调用 AI（--no-llm）",
            detail={"error": "--no-llm", "prompt_chars": len(prompt)},
        )

    if push and analysis:
        threshold = str(cfg["risk_alert_threshold"])
        level = analysis.get("risk_level", "none")
        message = _format_wecom_message(analysis, prompt)
        logger.info("企微推送阈值判断 risk_level=%s threshold=%s will_push=%s",
                    level, threshold,
                    _RISK_ORDER.get(level, 0) >= _RISK_ORDER.get(threshold, 2))
        if _RISK_ORDER.get(level, 0) >= _RISK_ORDER.get(threshold, 2):
            # 真正推送给企微的 Markdown 原文（阈值判断通过后）。
            _log_payload("步骤4 给企微推送的数据 message", message)
            try:
                send_markdown(message)
                result["pushed"] = True
                logger.info("已推送企微 risk_level=%s", level)
            except WeComUnavailable as e:
                result["push_skip_reason"] = str(e)
                logger.warning("推送跳过: %s", e)
        else:
            result["push_skip_reason"] = f"risk_level={level} 低于阈值 {threshold}，不推送"
            record_event(
                "wecom",
                "skipped",
                result["push_skip_reason"],
                detail={"content": message, "error": result["push_skip_reason"]},
            )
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
                health, targets, result.get("llm_skip_reason")
            )
            # 降级推送的内容同样要留痕（AI 不可用时唯一的对外输出）。
            _log_payload("步骤4 给企微推送的数据 message（降级）", message)
            try:
                send_markdown(message)
                result["pushed"] = True
                logger.warning(
                    "AI 不可用（%s），已推送降级体检告警", result.get("llm_skip_reason")
                )
            except WeComUnavailable as e:
                result["push_skip_reason"] = str(e)
                logger.warning("降级告警推送跳过: %s", e)
    elif not push:
        result["push_skip_reason"] = "--no-push"
        record_event(
            "wecom",
            "skipped",
            "未推送企微（--no-push）",
            detail={"error": "--no-push"},
        )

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
    if result.get("pushed"):
        lines.append("已推送企微。")
    else:
        lines.append(f"未推送企微：{result.get('push_skip_reason')}")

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
