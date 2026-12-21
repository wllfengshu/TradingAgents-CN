"""盘前规则引擎：代码判定硬约束，AI 只做解读；并对 AI risk_level 设下限。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple

from zstock.monitor_management.premarket_strategy_brief import expected_posture_hint

logger = logging.getLogger(__name__)

_RISK_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3}


def bump_risk(current: str, minimum: str) -> str:
    cur = str(current or "none").lower()
    mini = str(minimum or "none").lower()
    if _RISK_ORDER.get(mini, 0) > _RISK_ORDER.get(cur, 0):
        return mini
    return cur if cur in _RISK_ORDER else "none"


def apply_risk_floor(ai_level: str, floor: str) -> str:
    return bump_risk(ai_level, floor)


def failed_validation_checks(rules: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """规则引擎 status=fail 的硬性验证项（如 QMT 桥不可用）。"""
    if not rules:
        return []
    return [c for c in (rules.get("checks") or []) if c.get("status") == "fail"]


def has_validation_failure(rules: Optional[Dict[str, Any]]) -> bool:
    return bool(failed_validation_checks(rules))


async def latest_market_trade_date(before: Optional[str] = None) -> str:
    """全市场最新行情日；before 给定则只取严格早于该日的行情。

    补跑历史交易日时行情库通常已有执行日当天乃至之后的行情，若仍取全库最大值，
    signal_trade_date 必然被判成「落后于最新行情日」，risk_floor 抬到 high 并
    推出假的严重告警。before 语义是「执行日开盘前可得的最新行情日」，与
    morning_0927._latest_market_day 的口径一致。实时运行不传 before，口径不变。
    """
    def _query() -> str:
        # 必须用同步 pymongo：盘前体检在工作线程里 asyncio.run 本函数，Motor
        # 全局客户端绑定 Web 后端主循环，跨 loop 查询会抛 "attached to a
        # different loop"，此前被 except 吞掉后固定误报「无法查询行情日」。
        from zstock.data_management.shadow_store import get_sync_database

        query: Dict[str, Any] = {"period": "D"}
        if before:
            query["trade_date"] = {"$lt": str(before)[:10]}
        doc = get_sync_database()["zstock_ohlcv"].find_one(
            query, {"trade_date": 1}, sort=[("trade_date", -1)]
        )
        return str(doc.get("trade_date") or "")[:10] if doc else ""

    try:
        return await asyncio.to_thread(_query)
    except Exception as e:
        logger.warning("查询全市场最新行情日失败: %s", e)
        return ""


def check_qmt_ping_sync() -> Tuple[bool, str]:
    try:
        from zstock.common.utils.qmt_util import QMTUtil

        q = QMTUtil()
        if not q.token:
            return False, "未配置 QMT_BRIDGE_TOKEN"
        ok = q.connect()
        q.disconnect()
        return (bool(ok), "ping 成功" if ok else "connect 返回 False")
    except Exception as e:
        return False, str(e)[:240]


def _add_check(
    checks: List[Dict[str, Any]],
    *,
    check_id: str,
    name: str,
    status: str,
    detail: str,
    risk_floor: str,
    current_floor: str,
) -> str:
    checks.append(
        {
            "id": check_id,
            "name": name,
            "status": status,
            "detail": detail,
        }
    )
    if status == "fail":
        return bump_risk(current_floor, risk_floor)
    if status == "warn":
        return bump_risk(current_floor, "medium")
    return current_floor


async def evaluate_premarket_rules(
    targets: Dict[str, Any],
    health: Dict[str, Any],
    *,
    calendar_shadow_day: str,
    market_day_before: Optional[str] = None,
    backfill: bool = False,
) -> Dict[str, Any]:
    """返回 checks、pass/warn/fail 计数、risk_floor（AI 不得低于此级别）。

    market_day_before 为「按结束日期补跑」传入的目标交易日，把最新行情日
    截断到执行日之前；实时体检不传，仍按全库最大行情日判断。
    backfill=True 时不做 QMT 实时 ping：桥状态属于运行时刻、不可回溯，
    不能拿来给历史日定 risk_floor。
    """
    checks: List[Dict[str, Any]] = []
    floor = "none"
    market_day = await latest_market_trade_date(before=market_day_before)
    if backfill:
        qmt_ok, qmt_msg = None, "补跑历史日跳过实时 ping（桥状态不可回溯）"
    else:
        qmt_ok, qmt_msg = await asyncio.to_thread(check_qmt_ping_sync)

    # 1 影子账（盘前入口已强制存在，这里记录规则项）
    if targets.get("available"):
        floor = _add_check(
            checks,
            check_id="shadow_file",
            name="当天影子账文件",
            status="pass",
            detail=f"MongoDB 中影子账快照 {calendar_shadow_day} 可读",
            risk_floor="high",
            current_floor=floor,
        )
    else:
        floor = _add_check(
            checks,
            check_id="shadow_file",
            name="当天影子账文件",
            status="fail",
            detail=str(targets.get("error") or "不可用"),
            risk_floor="high",
            current_floor=floor,
        )

    # 2 signal 新鲜度（与 09:25 拒单一致）
    signal_day = str(targets.get("signal_trade_date") or "").strip()[:10]
    if not market_day:
        floor = _add_check(
            checks,
            check_id="signal_fresh",
            name="signal_trade_date 新鲜度",
            status="warn",
            detail="无法查询全市场最新行情日（Mongo），请人工确认",
            risk_floor="medium",
            current_floor=floor,
        )
    elif not signal_day:
        floor = _add_check(
            checks,
            check_id="signal_fresh",
            name="signal_trade_date 新鲜度",
            status="warn",
            detail="影子账缺少 signal_trade_date",
            risk_floor="medium",
            current_floor=floor,
        )
    elif signal_day < market_day:
        floor = _add_check(
            checks,
            check_id="signal_fresh",
            name="signal_trade_date 新鲜度",
            status="fail",
            detail=(
                f"signal_trade_date={signal_day} 落后于全市场最新行情日 {market_day}，"
                "09:25 将拒绝真实下单"
            ),
            risk_floor="high",
            current_floor=floor,
        )
    else:
        floor = _add_check(
            checks,
            check_id="signal_fresh",
            name="signal_trade_date 新鲜度",
            status="pass",
            detail=f"signal_trade_date={signal_day}，全市场最新行情日={market_day}",
            risk_floor="high",
            current_floor=floor,
        )

    # 3 夜跑调度
    sched = health.get("nightly_scheduler") or {}
    if not sched.get("available"):
        floor = _add_check(
            checks,
            check_id="nightly_scheduler",
            name="夜跑调度状态",
            status="warn",
            detail=str(sched.get("error") or "读不到 nightly state"),
            risk_floor="medium",
            current_floor=floor,
        )
    elif str(sched.get("last_status") or "").lower() == "ok":
        floor = _add_check(
            checks,
            check_id="nightly_scheduler",
            name="夜跑调度状态",
            status="pass",
            detail=(
                f"last_run={sched.get('last_run')} last_status=ok "
                f"msg={sched.get('last_message') or ''}"
            )[:240],
            risk_floor="high",
            current_floor=floor,
        )
    else:
        floor = _add_check(
            checks,
            check_id="nightly_scheduler",
            name="夜跑调度状态",
            status="fail",
            detail=(
                f"last_status={sched.get('last_status')} last_run={sched.get('last_run')} "
                f"msg={sched.get('last_message') or ''}"
            )[:240],
            risk_floor="high",
            current_floor=floor,
        )

    # 4 灯色与持仓自洽
    hint = expected_posture_hint(
        targets.get("market_grade"),
        targets.get("book_state"),
        targets.get("holdings") or [],
    )
    if hint.startswith("⚠️"):
        floor = _add_check(
            checks,
            check_id="posture",
            name="灯色/持仓策略一致性",
            status="fail",
            detail=hint,
            risk_floor="high",
            current_floor=floor,
        )
    else:
        floor = _add_check(
            checks,
            check_id="posture",
            name="灯色/持仓策略一致性",
            status="pass",
            detail=hint,
            risk_floor="medium",
            current_floor=floor,
        )

    # 5 QMT 桥（补跑历史日跳过实时 ping，不生成检查项也不抬 risk_floor）
    if not backfill:
        floor = _add_check(
            checks,
            check_id="qmt_ping",
            name="QMT HTTP 桥 ping",
            status="pass" if qmt_ok else "fail",
            detail=qmt_msg,
            risk_floor="high",
            current_floor=floor,
        )

    # 6 早盘任务启用
    morning = ((health.get("trading_tasks") or {}).get("tasks") or {}).get("morning") or {}
    if morning.get("available") and morning.get("enabled") is False:
        floor = _add_check(
            checks,
            check_id="morning_sched",
            name="9:25 早盘任务启用",
            status="warn",
            detail="调度器 enabled=False，不会自动下单",
            risk_floor="medium",
            current_floor=floor,
        )
    elif morning.get("available"):
        floor = _add_check(
            checks,
            check_id="morning_sched",
            name="9:25 早盘任务启用",
            status="pass",
            detail=f"enabled={morning.get('enabled')}",
            risk_floor="low",
            current_floor=floor,
        )
    else:
        floor = _add_check(
            checks,
            check_id="morning_sched",
            name="9:25 早盘任务启用",
            status="warn",
            detail=str(morning.get("error") or "未知"),
            risk_floor="low",
            current_floor=floor,
        )

    passed = sum(1 for c in checks if c["status"] == "pass")
    warned = sum(1 for c in checks if c["status"] == "warn")
    failed = sum(1 for c in checks if c["status"] == "fail")
    return {
        "checks": checks,
        "pass_count": passed,
        "warn_count": warned,
        "fail_count": failed,
        "risk_floor": floor,
        "market_day": market_day,
        "market_day_before": market_day_before,
        "qmt_ok": qmt_ok,
    }


def format_rules_for_prompt(rules: Dict[str, Any]) -> List[str]:
    lines = [
        "## 0.5 规则引擎结论（代码判定，优先于日志噪音）",
        f"- 汇总：通过 {rules.get('pass_count', 0)} / 警告 {rules.get('warn_count', 0)} / "
        f"失败 {rules.get('fail_count', 0)}；**risk_floor={rules.get('risk_floor')}**（AI 的 risk_level 不得低于此值）",
    ]
    if rules.get("market_day"):
        bound = rules.get("market_day_before")
        suffix = f"，截至 {bound} 之前" if bound else ""
        lines.append(f"- 全市场最新行情日（Mongo{suffix}）: {rules['market_day']}")
    for c in rules.get("checks") or []:
        icon = {"pass": "✓", "warn": "△", "fail": "✗"}.get(c.get("status"), "?")
        lines.append(f"- [{icon}] {c.get('name')}: {c.get('detail')}")
    nightly = rules.get("nightly_log_filter")  # optional attach from health
    if isinstance(nightly, dict) and nightly.get("filtered_after"):
        lines.append(
            f"- 夜跑日志仅展示 {nightly.get('filtered_after')} 之后的 ERROR/WARNING（见 §2）"
        )
    lines.append("")
    return lines
