"""盘前体检要用的三块原始数据：昨晚调仓目标、系统运行日志、财经快讯。

每个 collect_* 函数只管"尽量拿到数据，拿不到就说清楚拿不到"，不在这里判断
"有没有问题"——那是 llm_client 的事。所有函数在数据源缺失/异常时返回一个
带 error 字段的结构，而不是抛异常，保证盘前体检脚本本身永远能跑完、写出报告。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
NIGHTLY_STATE_PATH = (
    PROJECT_ROOT / "output" / "nightly" / "scheduler_state.json"
)
LOGS_DIR = PROJECT_ROOT / "logs"
# Web 服务日志目录：logs/web_backend/<YYYY-MM-DD>.log（每脚本一个文件夹、每天一个文件）
WEB_BACKEND_LOG_DIR = LOGS_DIR / "web_backend"

# QMT 桥的日志目录：和 D:\GJZQqmt\1-脚本\HTTP桥_API.py 里 LOG_DIR 常量保持一致。
# 桥按自然日每天写一个文件：<LOG_DIR>\<YYYY-MM-DD>.log（JSON Lines）。
# 桥和这个监控脚本是两个独立进程，没有办法互相 import 常量，这里只能手动对齐，
# 桥那边改了路径记得同步改这里。
QMT_BRIDGE_LOG_DIR = Path(r"D:\GJZQqmt\logs\http_bridge")


def _resolve_bridge_log(date_prefix: Optional[str] = None) -> Optional[Path]:
    """挑出要读的桥日志文件：给了日期（YYYY-MM-DD）只认当天的 <日期>.log；
    没给日期就读目录里按文件名排序最新的一个（文件名是日期，排序即时间顺序）。
    目录不存在 / 当天文件不存在 / 目录里没有日志时返回 None。"""
    if not QMT_BRIDGE_LOG_DIR.is_dir():
        return None
    day = str(date_prefix or "").strip()[:10]
    if day:
        candidate = QMT_BRIDGE_LOG_DIR / f"{day}.log"
        return candidate if candidate.is_file() else None
    files = sorted(QMT_BRIDGE_LOG_DIR.glob("*.log"), key=lambda p: p.name)
    return files[-1] if files else None

# 桥日志里代表"出错/需要人看"的 event 名称。
_BRIDGE_ERROR_EVENTS = {
    "BIND_FAIL",
    "ORDER_SUBMIT_FAILED",
    "CANCEL_FAILED",
    "POLL_ERR",
    "HTTP_TIMER_FAIL",
    "FILE_LOG_PROBE_FAIL",
    "LOG_ENCODE_FAIL",
}


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def calendar_today(ref: Optional[datetime] = None) -> str:
    """自然日「当天」YYYY-MM-DD（盘前/早盘读取影子账用：夜跑已按下一交易日落盘）。"""
    return (ref or datetime.now()).date().strftime("%Y-%m-%d")


def calendar_yesterday(ref: Optional[datetime] = None) -> str:
    """自然日「前一天」YYYY-MM-DD（盘前 8:00 收集系统日志用）。"""
    base = (ref or datetime.now()).date()
    return (base - timedelta(days=1)).strftime("%Y-%m-%d")


def next_weekday_after(ref: Optional[datetime] = None) -> str:
    """兼容旧名：下一个交易日，只从 trade_calendar 取。"""
    return next_trading_day_after(ref)


def next_trading_day_after(ref: Optional[datetime] = None) -> str:
    """ref 之后的下一个 A 股交易日。日历未同步时直接失败，不再只跳周末。"""
    base = (ref or datetime.now()).date()
    from zstock.data_management.stores import calendar_store

    found = calendar_store.next_trading_day_after(base.isoformat())
    if not found:
        raise RuntimeError(f"交易日历未覆盖 {base.isoformat()} 之后的交易日")
    return found


def previous_weekday_before(ref: Optional[datetime] = None) -> str:
    """兼容旧名：上一个交易日，只从 trade_calendar 取。"""
    return previous_trading_day_before(ref)


def previous_trading_day_before(ref: Optional[datetime] = None) -> str:
    """ref 之前的上一个 A 股交易日。日历未同步时直接失败。

    夜跑日志按执行当晚的自然日命名。节后首个交易日盘前应读上一个交易日的
    夜跑日志，不能只跳周末，否则会去读假期当天并不存在的日志。
    """
    base = (ref or datetime.now()).date()
    from zstock.data_management.stores import calendar_store

    found = calendar_store.previous_trading_day_before(base.isoformat())
    if not found:
        raise RuntimeError(f"交易日历未覆盖 {base.isoformat()} 之前的交易日")
    return found


def label_day_after_signal_day(signal_day: str) -> str:
    """行情截止日 signal_day 对应的影子账标签日（下一交易日）。"""
    from zstock.common.utils.common_utils import normalize_date

    d = datetime.strptime(normalize_date(signal_day)[:10], "%Y-%m-%d").date()
    return next_trading_day_after(datetime.combine(d, datetime.min.time()))


def load_shadow_payload_for_date(trade_date: str) -> Dict[str, Any]:
    """按交易日从 PostgreSQL 读影子账快照；不存在或异常返回空 dict。"""
    from zstock.data_management import shadow_store

    return shadow_store.load_snapshot(trade_date)


def collect_target_positions(
    *, required_trade_date: Optional[str] = None,
) -> Dict[str, Any]:
    """影子账快照。盘前/早盘传 required_trade_date=当天（与夜跑落库标签一致），缺快照则失败。

    未指定 required 时仍读 PostgreSQL 里「最新」的一份（兼容其它调用方），并给出 stale_days。
    """
    out: Dict[str, Any] = {
        "available": False,
        "trade_date": None,
        "signal_trade_date": None,
        "market_grade": None,
        "book_state": None,
        "volatility_regime": None,
        "holdings": [],
        "stale_days": None,
        "error": None,
        "required_trade_date": required_trade_date,
    }
    from zstock.data_management import shadow_store

    if required_trade_date:
        day = str(required_trade_date).strip()[:10]
        try:
            payload = load_shadow_payload_for_date(day)
        except Exception as exc:  # noqa: BLE001
            out["error"] = f"影子账读库失败（{day}）：{exc}"
            return out
        if not payload:
            out["error"] = f"缺少 {day} 的影子账快照（PostgreSQL，需先成功跑 20:00 夜跑）"
            return out
        trade_date = str(payload.get("trade_date") or day)[:10]
        if trade_date != day:
            out["error"] = (
                f"影子账快照 {day} 内 trade_date={trade_date}，与要求的 {day} 不一致"
            )
            return out
        out.update(
            {
                "available": True,
                "trade_date": trade_date,
                "signal_trade_date": str(payload.get("signal_trade_date") or "")[:10] or None,
                "market_grade": payload.get("market_grade"),
                "book_state": payload.get("book_state"),
                "volatility_regime": payload.get("volatility_regime"),
                "holdings": payload.get("holdings") or [],
                "stale_days": 1,
            }
        )
        return out

    payload = shadow_store.latest_snapshot()
    if not payload:
        out["error"] = "影子账（PostgreSQL）里没有任何快照"
        return out

    trade_date = str(payload.get("trade_date") or "")
    try:
        d = datetime.strptime(trade_date[:10], "%Y-%m-%d")
        stale_days = (datetime.now().date() - d.date()).days
    except ValueError:
        stale_days = None

    out.update(
        {
            "available": True,
            "trade_date": trade_date,
            "signal_trade_date": str(payload.get("signal_trade_date") or "")[:10] or None,
            "market_grade": payload.get("market_grade"),
            "book_state": payload.get("book_state"),
            "volatility_regime": payload.get("volatility_regime"),
            "holdings": payload.get("holdings") or [],
            "stale_days": stale_days,
        }
    )
    return out


def _read_trading_scheduler_state(key: str) -> Dict[str, Any]:
    path = (
        PROJECT_ROOT
        / "web"
        / "backend"
        / "job_scripts"
        / "output"
        / key
        / "scheduler_state.json"
    )
    if not path.is_file():
        return {"available": False, "error": f"无调度状态: {path.name}"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        return {"available": False, "error": str(e)[:200]}
    return {
        "available": True,
        "enabled": data.get("enabled"),
        "schedule": data.get("schedule"),
        "last_run": data.get("last_run"),
        "last_status": data.get("last_status"),
        "last_message": data.get("last_message"),
        "next_run": data.get("next_run"),
    }


def collect_trading_task_states() -> Dict[str, Any]:
    """盘前关注 9:25 早盘等定时任务是否启用。"""
    tasks = {k: _read_trading_scheduler_state(k) for k in ("morning", "intraday", "noon", "tail", "postmarket")}
    return {"available": True, "tasks": tasks}


_NIGHTLY_SUCCESS_MARKER = "每晚流水线结束  ok=True"
_NIGHTLY_END_MARKER = "每晚流水线结束"


def _log_line_timestamp(line: str) -> Optional[str]:
    """logging_setup file_fmt：行首 YYYY-MM-DD HH:MM:SS。"""
    if len(line) < 19:
        return None
    prefix = line[:19]
    try:
        datetime.strptime(prefix, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return prefix


def _normalize_scheduler_last_run(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    if len(text) >= 19 and text[4] == "-" and text[10] == " ":
        return text[:19]
    return None


def nightly_log_filter_anchor(
    log_path: Path,
    nightly_scheduler: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """盘前日志截断锚点：优先「最后一次成功夜跑」时间戳，避免白天手搓失败混入。"""
    if log_path.is_file():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            lines = []
        for line in reversed(lines):
            if _NIGHTLY_SUCCESS_MARKER in line:
                ts = _log_line_timestamp(line)
                if ts:
                    return ts
        for line in reversed(lines):
            if _NIGHTLY_END_MARKER in line:
                ts = _log_line_timestamp(line)
                if ts:
                    return ts
    sched = nightly_scheduler or {}
    if sched.get("available") and str(sched.get("last_status") or "").lower() == "ok":
        return _normalize_scheduler_last_run(sched.get("last_run"))
    return None


def _nightly_log_dir() -> Path:
    """夜跑日志目录：web 调度器 nightly_2000 优先，兼容 zstock 流水线与旧调度器。"""
    for sub in ("nightly_2000", "nightly_pipeline", "nightly_scheduler"):
        d = LOGS_DIR / sub
        if d.is_dir() and any(d.glob("*.log")):
            return d
    return LOGS_DIR / "nightly_2000"


def collect_system_health(
    lookback_hours: int = 16,
    *,
    log_date: Optional[str] = None,
    nightly_log_date: Optional[str] = None,
    bridge_log_date: Optional[str] = None,
) -> Dict[str, Any]:
    """夜跑调度状态 + 错误日志。

    log_date 指定时（盘前：自然日前一天）web 日志只保留该自然日的 ERROR 行；
    夜跑日志另按 nightly_log_date 读 logs/nightly_pipeline/{nightly_log_date}.log
    ——文件名是夜跑**执行当晚**的日期，与影子账落盘的下一工作日无关，周一盘前
    应传上一交易日（周五），否则按自然日读周日必然报「文件不存在」。
    bridge_log_date 同理：QMT 桥只在交易日写 <YYYY-MM-DD>.log，周一/节后盘前
    若沿用自然日前一天会读不到文件而误报「桥没开」并漏掉上一交易日的桥错误；
    不传时沿用 log_date（兼容旧调用与单测）。三者都不传时用 lookback_hours 窗口。
    """
    day = str(log_date or "").strip()[:10] if log_date else None
    nightly_day = (
        str(nightly_log_date).strip()[:10]
        if nightly_log_date else day
    )
    bridge_day = (
        str(bridge_log_date).strip()[:10]
        if bridge_log_date else day
    )
    nightly_scheduler = _read_nightly_scheduler_state()
    cutoff = datetime.now() - timedelta(hours=lookback_hours)
    if day or bridge_day:
        nightly_candidates = [
            LOGS_DIR / sub / f"{nightly_day}.log"
            for sub in ("nightly_2000", "nightly_pipeline", "nightly_scheduler")
        ]
        log_path = next((p for p in nightly_candidates if p.is_file()), nightly_candidates[0])
        anchor = nightly_log_filter_anchor(log_path, nightly_scheduler)
        nightly_log = _tail_errors_in_file(
            log_path, None, max_lines=80, min_time_str=anchor
        )
        if anchor:
            nightly_log["filtered_after"] = anchor
        if day:
            web_backend = _tail_errors_in_file(
                WEB_BACKEND_LOG_DIR / f"{day}.log", None, max_lines=80, date_prefix=day
            )
        else:
            web_backend = _tail_errors_in_latest(WEB_BACKEND_LOG_DIR, "*.log", cutoff)
        if bridge_day:
            # 2026-12-27：桥日志按 bridge_log_date（盘前传上一交易日）读，
            # 不再跟着 log_date=自然日前一天走。
            bridge = _tail_bridge_errors(None, date_prefix=bridge_day)
        else:
            bridge = _tail_bridge_errors(cutoff)
    else:
        nightly_log = _tail_errors_in_latest(_nightly_log_dir(), "*.log", cutoff)
        web_backend = _tail_errors_in_latest(WEB_BACKEND_LOG_DIR, "*.log", cutoff)
        bridge = _tail_bridge_errors(cutoff)
    out: Dict[str, Any] = {
        "nightly_scheduler": nightly_scheduler,
        "nightly_log_errors": nightly_log,
        "web_backend_errors": web_backend,
        "qmt_bridge": bridge,
        "trading_tasks": collect_trading_task_states(),
        "log_date": day,
        "nightly_log_date": nightly_day,
        "bridge_log_date": bridge_day,
    }
    return out


def _read_nightly_scheduler_state() -> Dict[str, Any]:
    if not NIGHTLY_STATE_PATH.is_file():
        return {"available": False, "error": f"找不到夜跑状态文件: {NIGHTLY_STATE_PATH}"}
    try:
        data = json.loads(NIGHTLY_STATE_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        return {"available": False, "error": f"读取夜跑状态失败: {e}"}
    data["available"] = True
    return data


def _tail_errors_in_latest(
    log_dir: Path, pattern: str, cutoff: datetime, max_lines: int = 50
) -> Dict[str, Any]:
    """按文件名排序取最新一个日志文件（子文件夹里 <YYYY-MM-DD>.log 这种
    一天一个文件的命名，文件名本身按日期排序刚好是时间顺序），抓里面的
    ERROR 行。"""
    if not log_dir.is_dir():
        return {"available": False, "error": f"日志目录不存在: {log_dir}", "lines": []}
    files = sorted(log_dir.glob(pattern), key=lambda p: p.name)
    if not files:
        return {"available": False, "error": f"没有匹配 {pattern} 的日志文件", "lines": []}
    latest = files[-1]
    try:
        mtime = datetime.fromtimestamp(latest.stat().st_mtime)
    except OSError:
        mtime = None
    if mtime is not None and mtime < cutoff:
        return {
            "available": True,
            "file": latest.name,
            "stale": True,
            "mtime": mtime.isoformat(sep=" "),
            "lines": [],
        }
    lines = _grep_error_lines(latest, max_lines)
    return {"available": True, "file": latest.name, "stale": False, "lines": lines}


def _tail_errors_in_file(
    path: Path,
    cutoff: Optional[datetime],
    max_lines: int = 50,
    *,
    date_prefix: Optional[str] = None,
    min_time_str: Optional[str] = None,
) -> Dict[str, Any]:
    if not path.is_file():
        return {"available": False, "error": f"日志文件不存在: {path}", "lines": []}
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        mtime = None
    lines = _grep_error_lines(
        path,
        max_lines,
        cutoff=cutoff,
        date_prefix=date_prefix,
        min_time_str=min_time_str,
    )
    out = {
        "available": True,
        "file": path.name,
        "mtime": mtime.isoformat(sep=" ") if mtime else None,
        "lines": lines,
    }
    if min_time_str:
        out["filtered_after"] = min_time_str
    return out


def _grep_error_lines(
    path: Path,
    max_lines: int,
    cutoff: Optional[datetime] = None,
    *,
    date_prefix: Optional[str] = None,
    min_time_str: Optional[str] = None,
) -> List[str]:
    """日志行格式固定是 "<asctime>  <levelname>  <message>"（logging_setup.py
    的 file_fmt），asctime 现在带完整日期，所以能直接按时间字符串比较，不用
    解析每一行。拿不到就退化成"不按时间过滤，只看末尾"。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return [f"（读取失败: {e}）"]
    cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S") if cutoff else None
    day = str(date_prefix or "").strip()[:10]
    hits: List[str] = []
    for line in text.splitlines():
        if " ERROR " not in line and "Traceback" not in line:
            continue
        if day and len(line) >= 10 and not line.startswith(day):
            continue
        if cutoff_str and len(line) >= 19 and line[:19] < cutoff_str:
            continue
        if min_time_str and len(line) >= 19:
            if line[:19] < min_time_str[:19]:
                continue
        elif min_time_str:
            continue
        hits.append(line.strip())
    return hits[-max_lines:]


def _tail_bridge_errors(
    cutoff: Optional[datetime],
    max_lines: int = 50,
    *,
    date_prefix: Optional[str] = None,
) -> Dict[str, Any]:
    """QMT 桥是 JSON Lines，一行一个事件，按 event 名称筛错误，按 ts 字段筛时间。

    桥日志按自然日一天一个文件（<QMT_BRIDGE_LOG_DIR>/<YYYY-MM-DD>.log）：
    传了 date_prefix 只读当天的文件；没传就读目录里最新的那个文件，再按 cutoff 过滤。
    """
    day = str(date_prefix or "").strip()[:10]
    path = _resolve_bridge_log(day or None)
    if path is None:
        expected = QMT_BRIDGE_LOG_DIR / f"{day}.log" if day else QMT_BRIDGE_LOG_DIR
        return {
            "available": False,
            "error": f"找不到桥日志: {expected}（桥没开，或路径变了）",
            "events": [],
        }
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        mtime = None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return {"available": True, "error": f"读取失败: {e}", "events": [], "mtime": None}

    cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S") if cutoff else None
    events: List[Dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("event") not in _BRIDGE_ERROR_EVENTS:
            continue
        ts = str(rec.get("ts") or "")
        if day and ts and not ts.startswith(day):
            continue
        if cutoff_str and ts and ts[:19] < cutoff_str:
            continue
        events.append(rec)
    return {
        "available": True,
        "file": path.name,
        "mtime": mtime.isoformat(sep=" ") if mtime else None,
        "events": events[-max_lines:],
    }


# 按结束日期补跑历史交易日时，调度状态文件是「单份最新快照」，不能当成
# 目标日的历史事实；盘前/盘后 prompt 都显式声明这一点，避免 AI 用它下结论。
BACKFILL_STATE_NOTE = (
    "- 注：调度状态文件为单份最新快照，last_run 可能晚于目标交易日，"
    "仅作参考，不用于判断目标日是否执行。"
)


def collect_news(limit: int = 20, *, backfill: bool = False) -> Dict[str, Any]:
    """财经快讯：用 akshare 东方财富全球财经快讯（免费、不用 key，国内外都有）。

    这是国际国内新闻局势这块最省事的免费来源；以后要换更专业的新闻/搜索 API
    （比如 Tavily/博查），只用换这个函数的实现，调用方不用动。

    backfill=True（补跑历史交易日）时直接跳过：该数据源只有「最新」快讯，
    把运行当天的快讯塞进历史日复盘属于前视偏差，比缺这块数据更坏。
    """
    if backfill:
        return {
            "available": False,
            "skipped": True,
            "error": "补跑历史日不采集实时快讯（akshare 仅提供最新快讯，避免前视偏差）",
            "items": [],
        }
    try:
        import akshare as ak
    except ImportError as e:
        return {"available": False, "error": f"akshare 未安装: {e}", "items": []}

    try:
        df = ak.stock_info_global_em()
    except Exception as e:
        logger.error("抓取财经快讯失败: %s", e)
        return {"available": False, "error": f"抓取失败: {e}", "items": []}

    if df is None or df.empty:
        return {"available": True, "items": []}

    items: List[Dict[str, str]] = []
    for _, row in df.head(limit).iterrows():
        items.append(
            {
                "title": str(row.get("标题") or ""),
                "summary": str(row.get("摘要") or "")[:300],
                "published_at": str(row.get("发布时间") or ""),
                "url": str(row.get("链接") or ""),
            }
        )
    return {"available": True, "items": items}
