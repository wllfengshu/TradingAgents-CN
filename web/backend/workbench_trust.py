"""工作台「今日能否信任」汇总。

只读：交易日与日历、应有影子账、当日订单真实结果、库/桥/磁盘/调度、
备份是否存在、各表最新交易日。读库失败与「记录不存在」必须分开，
不能沿用 shadow_store.load_snapshot 失败返回空字典的口径。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SHANGHAI = timezone(timedelta(hours=8))

_FAIL_FINAL = {
    "rejected",
    "failed",
    "error",
    "unfilled",
    "cancel_failed",
    "limit_blocked",
}
_PARTIAL = {"partial", "partial_filled"}
_OPEN = {"created", "submitting", "submitted", "pending", "deferred", "cancel_pending"}
_OK = {"filled", "success", "done", "completed", "cancelled"}

_DISK_WARN_GB = 15.0
_DISK_BAD_GB = 8.0
_BRIDGE_TTL_SEC = 30.0
_BRIDGE_TIMEOUT_SEC = 2.0

_bridge_cache: Dict[str, Any] = {"at": 0.0, "value": None}


def shanghai_now() -> datetime:
    return datetime.now(_SHANGHAI)


def _level_rank(level: str) -> int:
    return {"bad": 2, "warn": 1, "ok": 0}.get(level, 0)


def _worst(levels: List[str]) -> str:
    if any(x == "bad" for x in levels):
        return "bad"
    if any(x == "warn" for x in levels):
        return "warn"
    return "ok"


def _action(level: str, title: str, detail: str, href: str) -> Dict[str, str]:
    return {"level": level, "title": title, "detail": detail, "href": href}


def classify_order(doc: Dict[str, Any], *, after_close: bool) -> Tuple[str, str]:
    """返回 (级别, 采用的状态)。盘后优先 reconcile_status（对账终态）。"""
    reconcile = str(doc.get("reconcile_status") or "").strip().lower()
    status = str(doc.get("status") or doc.get("order_status") or "").strip().lower()
    key = reconcile if reconcile and reconcile != "unknown" else status
    if key in _FAIL_FINAL or key in _PARTIAL:
        if key in _PARTIAL and not after_close and not reconcile:
            return "warn", key or status
        return "bad", key or status
    if key in _OPEN:
        return ("warn" if after_close else "ok"), key
    if key in _OK or not key:
        return "ok", key or status or "unknown"
    return "warn", key


def order_reason(doc: Dict[str, Any]) -> str:
    for key in ("rejection_reason", "limit_block_reason", "message", "error"):
        text = str(doc.get(key) or "").strip()
        if text:
            return text[:160]
    return ""


def expected_market_day(
    *,
    today: str,
    trading: Optional[bool],
    previous_day: Optional[str],
    nightly_done_today: bool,
    hour: int,
) -> Optional[str]:
    """行情/因子应有的最新交易日。日历未知时返回 None。"""
    if trading is None:
        return None
    if trading and nightly_done_today and hour >= 20:
        return today
    if trading:
        return previous_day
    return previous_day


def disk_level(free_gb: Optional[float]) -> str:
    if free_gb is None:
        return "warn"
    if free_gb < _DISK_BAD_GB:
        return "bad"
    if free_gb < _DISK_WARN_GB:
        return "warn"
    return "ok"


def _disk_one(label: str, path: Path) -> Dict[str, Any]:
    try:
        usage = shutil.disk_usage(path)
        free_gb = round(usage.free / (1024 ** 3), 1)
        return {
            "label": label,
            "path": str(path),
            "free_gb": free_gb,
            "level": disk_level(free_gb),
            "error": None,
        }
    except OSError as exc:
        return {
            "label": label,
            "path": str(path),
            "free_gb": None,
            "level": "warn",
            "error": str(exc)[:160],
        }


def _live_switch() -> Dict[str, Any]:
    from zstock.order_management.live_switch import read_live_switch

    return read_live_switch()


def scan_backup(root: Path = PROJECT_ROOT) -> Dict[str, Any]:
    """只判断有没有备份产物，不创建备份。"""
    candidates = [
        root / "output" / "db_backup",
        root / "output" / "backup",
        root / "logs",
        Path("D:/zstock_backups"),
    ]
    newest: Optional[Tuple[float, str]] = None
    found = 0
    backup_suffixes = {".gz", ".dump", ".sql", ".zip", ".backup"}
    for folder in candidates:
        if not folder.is_dir():
            continue
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for item in entries:
            name = item.name.lower()
            # 单表修补留下的 json 不算库备份，避免把一次手工导出显示成已配置备份。
            if item.is_file():
                suffix_ok = item.suffix.lower() in backup_suffixes or name.endswith(".sql.gz")
                name_ok = "backup" in name or "pg_dump" in name or name.startswith("zstock")
                if not (suffix_ok and name_ok):
                    continue
            elif item.is_dir():
                if "backup" not in name and "pg_dump" not in name:
                    continue
            else:
                continue
            found += 1
            try:
                mtime = item.stat().st_mtime
            except OSError:
                continue
            if newest is None or mtime > newest[0]:
                newest = (mtime, str(item))
    if not found:
        return {
            "configured": False,
            "latest_path": None,
            "latest_at": None,
            "level": "warn",
            "detail": "未配置自动备份",
        }
    latest_at = None
    if newest:
        latest_at = datetime.fromtimestamp(newest[0], _SHANGHAI).isoformat(timespec="seconds")
    verified = None
    latest_path = Path(newest[1]) if newest else None
    if latest_path is not None and latest_path.suffix.lower() == ".dump":
        meta_path = latest_path.with_suffix(".json")
        verified = False
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                verified = bool(meta.get("verified"))
            except (OSError, json.JSONDecodeError):
                verified = False
    if verified is True:
        detail = f"最近备份 {latest_at or '时间未知'}，已校验"
        level = "ok"
    elif verified is False:
        detail = f"最近备份 {latest_at or '时间未知'}，未通过校验"
        level = "warn"
    else:
        detail = f"最近备份产物 {latest_at or '时间未知'}"
        level = "ok"
    return {
        "configured": True,
        "latest_path": newest[1] if newest else None,
        "latest_at": latest_at,
        "verified": verified,
        "level": level,
        "detail": detail,
    }


def _bridge_probe() -> Dict[str, Any]:
    from web.backend.routers.sources import _test_qmt

    return _test_qmt()


def check_bridge(*, force: bool = False) -> Dict[str, Any]:
    # 单测不连券商桥；专门测桥的用例自行替换 _bridge_probe。
    if os.environ.get("PYTEST_CURRENT_TEST") and not force:
        return {"ok": True, "status": "测试跳过", "message": "pytest"}
    now = time.monotonic()
    cached = _bridge_cache.get("value")
    if (
        not force
        and cached is not None
        and now - float(_bridge_cache.get("at") or 0.0) < _BRIDGE_TTL_SEC
    ):
        return dict(cached)
    try:
        result = _bridge_probe()
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "status": "异常", "message": str(exc)[:160]}
    value = {
        "ok": bool(result.get("ok")),
        "status": result.get("status") or ("正常" if result.get("ok") else "异常"),
        "message": str(result.get("message") or "")[:160],
    }
    _bridge_cache["at"] = now
    _bridge_cache["value"] = value
    return dict(value)


def reset_bridge_cache() -> None:
    _bridge_cache["at"] = 0.0
    _bridge_cache["value"] = None


async def _call(fn: Callable[..., Any], *args: Any, timeout: float = 4.0) -> Any:
    return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=timeout)


def _ping_db() -> None:
    from zstock.data_management.db.connection import fetch_one

    row = fetch_one("SELECT 1 AS ok")
    if not row:
        raise RuntimeError("数据库探测无返回")


def _load_snapshot_strict(day: str) -> Optional[Dict[str, Any]]:
    from zstock.data_management.stores.shadow_store import load_snapshot_sync

    return load_snapshot_sync(day)


def _orders_on_day(day: str) -> List[Dict[str, Any]]:
    from zstock.data_management.stores.order_store import orders_on_day_sync

    return orders_on_day_sync(day)


def _calendar_years() -> List[int]:
    from zstock.data_management.stores.calendar_store import synced_years

    return synced_years()


def _next_day(day: str) -> Optional[str]:
    from zstock.data_management.stores.calendar_store import next_trading_day_after

    return next_trading_day_after(day)


def _prev_day(day: str) -> Optional[str]:
    from zstock.data_management.stores.calendar_store import previous_trading_day_before

    return previous_trading_day_before(day)


def _scheduler_rows() -> List[Dict[str, Any]]:
    from web.backend.job_scripts import ALL_SCHEDULERS

    rows = []
    for key, sched in ALL_SCHEDULERS.items():
        info = sched.status()
        rows.append({
            "key": key,
            "name": info.get("cn_name") or key,
            "enabled": bool(info.get("enabled")),
            "status": info.get("status"),
            "last_status": info.get("last_status"),
            "last_run": info.get("last_run"),
            "next_run": info.get("next_run"),
            "last_message": info.get("last_message") or "",
        })
    return rows


def _nightly_done_today(schedulers: List[Dict[str, Any]], today: str) -> bool:
    for row in schedulers:
        if row.get("key") != "nightly":
            continue
        last_run = str(row.get("last_run") or "")
        last_status = str(row.get("last_status") or "").lower()
        return last_run.startswith(today) and last_status in {"ok", "success", "done"}
    return False


def _in_auction_window(now: datetime, trading: Optional[bool]) -> bool:
    if trading is not True:
        return False
    minutes = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= minutes <= 15 * 60


def _after_close(now: datetime, trading: Optional[bool]) -> bool:
    if trading is not True:
        return True
    return (now.hour * 60 + now.minute) >= 15 * 60 + 10


async def build_trust(
    *,
    data_health: Optional[List[Dict[str, Any]]] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """组装工作台新增字段。任何一步失败都降级成可见状态，不抛给页面。"""
    now = now or shanghai_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=_SHANGHAI)
    today = now.date().isoformat()
    actions: List[Dict[str, str]] = []
    levels: List[str] = []

    db_ok = True
    db_error = None
    try:
        await _call(_ping_db, timeout=3.0)
    except Exception as exc:  # noqa: BLE001
        db_ok = False
        db_error = str(exc)[:200]
        levels.append("bad")
        actions.append(_action("bad", "数据库不可用", db_error, "/ops/data"))

    trading: Optional[bool] = None
    calendar_error = None
    years: List[int] = []
    next_day = None
    prev_day = None
    if db_ok:
        try:
            from zstock.common.utils.common_utils import trading_day_status_async

            trading = await trading_day_status_async(today)
            years = await _call(_calendar_years)
            next_day = await _call(_next_day, today)
            prev_day = await _call(_prev_day, today)
        except Exception as exc:  # noqa: BLE001
            calendar_error = str(exc)[:200]
            trading = None
    if trading is None:
        levels.append("bad")
        actions.append(_action(
            "bad",
            "交易日历未知",
            calendar_error or f"{today[:4]} 年日历未同步，不能判断今天是否开市",
            "/ops/jobs",
        ))
    calendar_through = max(years) if years else None
    next_year = now.year + 1
    next_year_ready = next_year in years
    if db_ok and calendar_through is not None and calendar_through < now.year:
        levels.append("bad")
        actions.append(_action(
            "bad",
            "交易日历未覆盖今年",
            f"日历只到 {calendar_through} 年",
            "/ops/jobs",
        ))
    elif db_ok and now.month >= 11 and not next_year_ready:
        levels.append("warn")
        actions.append(_action(
            "warn",
            "下一年交易日历未同步",
            f"{next_year} 年日历还没有，年底调度可能退回只跳周末",
            "/ops/jobs",
        ))

    if trading is True:
        expected_shadow = today
        execution_day = today
        session_label = "交易日"
    elif trading is False:
        expected_shadow = next_day
        execution_day = prev_day
        session_label = "休市"
    else:
        expected_shadow = None
        execution_day = today
        session_label = "日历未知"

    shadow: Dict[str, Any] = {
        "expected_trade_date": expected_shadow,
        "read_error": None,
        "exists": False,
        "trade_date": None,
        "signal_trade_date": None,
        "market_grade": None,
        "book_state": None,
        "volatility_regime": None,
        "holding_count": 0,
    }
    if db_ok and expected_shadow:
        try:
            payload = await _call(_load_snapshot_strict, expected_shadow)
        except Exception as exc:  # noqa: BLE001
            shadow["read_error"] = str(exc)[:200]
            levels.append("bad")
            actions.append(_action(
                "bad",
                "影子账读库失败",
                shadow["read_error"],
                "/trade/shadow",
            ))
            payload = None
        else:
            if not payload:
                levels.append("bad")
                actions.append(_action(
                    "bad",
                    "应有影子账不存在",
                    f"缺少 trade_date={expected_shadow} 的快照",
                    "/trade/shadow",
                ))
            else:
                holdings = payload.get("holdings") or []
                shadow.update({
                    "exists": True,
                    "trade_date": payload.get("trade_date") or expected_shadow,
                    "signal_trade_date": payload.get("signal_trade_date"),
                    "market_grade": payload.get("market_grade"),
                    "book_state": payload.get("book_state"),
                    "volatility_regime": payload.get("volatility_regime"),
                    "holding_count": len(holdings) if isinstance(holdings, list) else 0,
                })
                if str(shadow["trade_date"]) != str(expected_shadow):
                    levels.append("bad")
                    actions.append(_action(
                        "bad",
                        "影子账日期不符",
                        f"读到 {shadow['trade_date']}，应为 {expected_shadow}",
                        f"/trade/shadow?trade_date={expected_shadow}",
                    ))

    execution: Dict[str, Any] = {
        "trade_date": execution_day,
        "read_error": None,
        "order_count": 0,
        "failed_count": 0,
        "open_count": 0,
        "level": "ok",
        "failures": [],
        "note": "",
    }
    if db_ok and execution_day:
        try:
            orders = await _call(_orders_on_day, execution_day)
        except Exception as exc:  # noqa: BLE001
            execution["read_error"] = str(exc)[:200]
            execution["level"] = "bad"
            levels.append("bad")
            actions.append(_action("bad", "订单读库失败", execution["read_error"], "/trade/orders"))
            orders = []
        else:
            after_close = _after_close(now, trading if execution_day == today else False)
            failures = []
            open_count = 0
            worst = "ok"
            for doc in orders:
                level, key = classify_order(doc, after_close=after_close)
                if level == "bad":
                    failures.append({
                        "order_id": doc.get("order_id"),
                        "code": doc.get("stock_code") or doc.get("code"),
                        "status": key,
                        "reason": order_reason(doc),
                    })
                elif key in _OPEN or (key in _PARTIAL and level == "warn"):
                    open_count += 1
                if _level_rank(level) > _level_rank(worst):
                    worst = level
            execution.update({
                "order_count": len(orders),
                "failed_count": len(failures),
                "open_count": open_count,
                "level": worst,
                "failures": failures[:8],
            })
            if failures:
                levels.append("bad")
                sample = failures[0]
                actions.append(_action(
                    "bad",
                    "当日委托未完成",
                    f"{execution_day} 有 {len(failures)} 笔失败或未成交，例如 {sample.get('code') or ''} {sample.get('status') or ''}".strip(),
                    f"/trade/orders",
                ))
            elif open_count and after_close:
                levels.append("warn")
                actions.append(_action(
                    "warn",
                    "仍有未完结委托",
                    f"{execution_day} 有 {open_count} 笔尚未到终态",
                    "/trade/orders",
                ))
            elif trading is True and not orders and (now.hour * 60 + now.minute) < 9 * 60 + 15:
                execution["note"] = "尚未到早盘，今日还没有订单"
            elif trading is True and not orders:
                execution["note"] = "今日暂无订单，可能无需调仓"
            elif trading is False:
                execution["note"] = f"休市，展示上一交易日 {execution_day} 的订单结果"
    elif trading is False and not execution_day:
        execution["note"] = "无法确定上一交易日"

    schedulers: List[Dict[str, Any]] = []
    scheduler_error = None
    try:
        schedulers = await _call(_scheduler_rows, timeout=3.0)
    except Exception as exc:  # noqa: BLE001
        scheduler_error = str(exc)[:200]
        levels.append("warn")
        actions.append(_action("warn", "调度状态读不到", scheduler_error, "/ops/jobs"))
    for row in schedulers:
        last_status = str(row.get("last_status") or "").lower()
        if not row.get("enabled"):
            levels.append("warn")
            actions.append(_action(
                "warn",
                f"{row.get('name') or row.get('key')} 已停用",
                "调度未启用",
                "/ops/jobs",
            ))
        elif last_status in {"error", "failed"}:
            level = "bad" if row.get("key") == "intraday" and trading is True else "warn"
            levels.append(level)
            actions.append(_action(
                level,
                f"{row.get('name') or row.get('key')} 上次失败",
                str(row.get("last_message") or last_status)[:160],
                "/ops/jobs",
            ))

    bridge = {"ok": None, "status": "未检测", "message": "", "level": "warn"}
    try:
        probed = await asyncio.wait_for(
            asyncio.to_thread(check_bridge),
            timeout=_BRIDGE_TIMEOUT_SEC + 0.5,
        )
        bridge.update(probed)
        if not probed.get("ok"):
            level = "bad" if _in_auction_window(now, trading) else "warn"
            bridge["level"] = level
            levels.append(level)
            actions.append(_action(
                level,
                "QMT 桥不可用",
                str(probed.get("message") or probed.get("status") or "连接失败"),
                "/ops/sources",
            ))
        else:
            bridge["level"] = "ok"
    except Exception as exc:  # noqa: BLE001
        bridge = {
            "ok": False,
            "status": "异常",
            "message": str(exc)[:160],
            "level": "bad" if _in_auction_window(now, trading) else "warn",
        }
        levels.append(bridge["level"])
        actions.append(_action(bridge["level"], "QMT 桥检测超时或失败", bridge["message"], "/ops/sources"))

    disks = [
        _disk_one("项目盘", PROJECT_ROOT),
        _disk_one("D 盘", Path("D:/")),
    ]
    for disk in disks:
        if disk["level"] != "ok":
            levels.append(disk["level"])
            detail = disk.get("error") or f"剩余 {disk.get('free_gb')} GB"
            actions.append(_action(disk["level"], f"{disk['label']}空间不足", str(detail), "/ops/data"))

    backup = scan_backup()
    if backup["level"] != "ok":
        levels.append("warn")
        title = "未配置自动备份" if not backup.get("configured") else "备份未通过校验"
        actions.append(_action("warn", title, backup["detail"], "/ops/data"))

    nightly_done = _nightly_done_today(schedulers, today)
    expected_day = expected_market_day(
        today=today,
        trading=trading,
        previous_day=prev_day,
        nightly_done_today=nightly_done,
        hour=now.hour,
    )
    freshness = []
    for row in data_health or []:
        latest = row.get("latest_trade_date")
        lagging = bool(expected_day and (not latest or str(latest) < str(expected_day)))
        item = {
            "collection": row.get("collection"),
            "count": row.get("count"),
            "latest_trade_date": latest,
            "expected_trade_date": expected_day,
            "lagging": lagging,
        }
        freshness.append(item)
        if lagging:
            levels.append("warn")
            actions.append(_action(
                "warn",
                f"{row.get('collection')} 数据落后",
                f"最新 {latest or '无'}，应有 {expected_day}",
                "/ops/data",
            ))

    # 去重：同一标题只留最严重的一条
    dedup: Dict[str, Dict[str, str]] = {}
    for item in actions:
        prev = dedup.get(item["title"])
        if prev is None or _level_rank(item["level"]) > _level_rank(prev["level"]):
            dedup[item["title"]] = item
    actions = sorted(dedup.values(), key=lambda x: -_level_rank(x["level"]))

    trust_level = _worst(levels)
    if trust_level == "bad":
        summary = "今天有异常，先处理标红事项"
    elif trust_level == "warn":
        summary = "可以查看，但有事项需要处理"
    else:
        summary = "今天没有发现阻断项"
    if not actions and trust_level == "ok":
        actions = []

    return {
        "trust": {"level": trust_level, "summary": summary},
        "session": {
            "today": today,
            "trading": trading,
            "label": session_label,
            "calendar_through": calendar_through,
            "next_year_ready": next_year_ready,
            "next_trading_day": next_day,
            "previous_trading_day": prev_day,
            "expected_shadow_date": expected_shadow,
            "expected_market_day": expected_day,
        },
        "shadow": shadow,
        "execution": execution,
        "runtime": {
            "database": {"ok": db_ok, "error": db_error},
            "bridge": bridge,
            "disks": disks,
            "schedulers": schedulers,
            "scheduler_error": scheduler_error,
            "backup": backup,
            "live_switch": _live_switch(),
        },
        "freshness": freshness,
        "actions": actions,
    }
