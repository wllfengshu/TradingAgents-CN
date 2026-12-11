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
SHADOW_DIR = PROJECT_ROOT / "zstock" / "strategy_management" / "script" / "output" / "shadow"
NIGHTLY_STATE_PATH = (
    PROJECT_ROOT / "zstock" / "data_management" / "script" / "output" / "nightly" / "scheduler_state.json"
)
LOGS_DIR = PROJECT_ROOT / "logs"
WEB_BACKEND_LOG = LOGS_DIR / "web_backend.log"

# QMT 桥的日志路径：和 D:\GJZQqmt\1-脚本\HTTP桥_API.py 里 LOG_FILES 常量保持一致。
# 桥和这个监控脚本是两个独立进程，没有办法互相 import 常量，这里只能手动对齐，
# 桥那边改了路径记得同步改这里。
QMT_BRIDGE_LOG = Path(r"D:\GJZQqmt\http_bridge.log")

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


def collect_target_positions() -> Dict[str, Any]:
    """最新的影子账快照（昨晚调仓目标），以及它是不是"新鲜"的。

    影子账只在 nightly_pipeline 四步全部成功时才写（见 nightly_pipeline.py
    `_run_shadow`），所以文件可能是好几天前的——这本身就是系统健康信号，
    不能假装它是"今晚"的目标直接喂给 AI。
    """
    out: Dict[str, Any] = {
        "available": False,
        "trade_date": None,
        "market_grade": None,
        "book_state": None,
        "regime": None,
        "holdings": [],
        "stale_days": None,
        "error": None,
    }
    if not SHADOW_DIR.is_dir():
        out["error"] = f"影子账目录不存在: {SHADOW_DIR}"
        return out
    files = sorted(SHADOW_DIR.glob("*.json"), key=lambda p: p.name)
    if not files:
        out["error"] = "影子账目录里没有任何快照文件"
        return out
    latest = files[-1]
    try:
        payload = json.loads(latest.read_text(encoding="utf-8"))
    except Exception as e:
        out["error"] = f"读取 {latest.name} 失败: {e}"
        return out

    trade_date = str(payload.get("trade_date") or latest.stem)
    try:
        d = datetime.strptime(trade_date[:10], "%Y-%m-%d")
        stale_days = (datetime.now().date() - d.date()).days
    except ValueError:
        stale_days = None

    out.update(
        {
            "available": True,
            "trade_date": trade_date,
            "market_grade": payload.get("market_grade"),
            "book_state": payload.get("book_state"),
            "regime": payload.get("regime"),
            "holdings": payload.get("holdings") or [],
            "stale_days": stale_days,
        }
    )
    return out


def collect_system_health(lookback_hours: int = 16) -> Dict[str, Any]:
    """夜跑调度状态 + 最近 N 小时的错误日志（nightly/web_backend/QMT 桥）。

    lookback_hours 默认 16：覆盖"昨晚夜跑开始"到"今天盘前体检运行"之间的
    整段时间，不需要精确对齐夜跑的具体开始时间。
    """
    cutoff = datetime.now() - timedelta(hours=lookback_hours)
    out: Dict[str, Any] = {
        "nightly_scheduler": _read_nightly_scheduler_state(),
        # 2026-12-10 起 nightly_pipeline 日志按天分文件夹存放（见
        # zstock/common/logging_setup.py::default_log_path），不再是
        # logs/ 根目录下的 nightly_pipeline_<时间戳>.log 平铺文件。
        "nightly_log_errors": _tail_errors_in_latest(
            LOGS_DIR / "nightly_pipeline", "*.log", cutoff
        ),
        "web_backend_errors": _tail_errors_in_file(WEB_BACKEND_LOG, cutoff),
        "qmt_bridge": _tail_bridge_errors(cutoff),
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
    ERROR/WARNING 行。"""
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


def _tail_errors_in_file(path: Path, cutoff: datetime, max_lines: int = 50) -> Dict[str, Any]:
    if not path.is_file():
        return {"available": False, "error": f"日志文件不存在: {path}", "lines": []}
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError:
        mtime = None
    lines = _grep_error_lines(path, max_lines, cutoff=cutoff)
    return {
        "available": True,
        "file": path.name,
        "mtime": mtime.isoformat(sep=" ") if mtime else None,
        "lines": lines,
    }


def _grep_error_lines(path: Path, max_lines: int, cutoff: Optional[datetime] = None) -> List[str]:
    """日志行格式固定是 "<asctime>  <levelname>  <message>"（logging_setup.py
    的 file_fmt），asctime 现在带完整日期，所以能直接按时间字符串比较，不用
    解析每一行。拿不到就退化成"不按时间过滤，只看末尾"。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return [f"（读取失败: {e}）"]
    cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S") if cutoff else None
    hits: List[str] = []
    for line in text.splitlines():
        if " ERROR " not in line and " WARNING " not in line and "Traceback" not in line:
            continue
        if cutoff_str and len(line) >= 19 and line[:19] < cutoff_str:
            continue
        hits.append(line.strip())
    return hits[-max_lines:]


def _tail_bridge_errors(cutoff: datetime, max_lines: int = 50) -> Dict[str, Any]:
    """QMT 桥是 JSON Lines，一行一个事件，按 event 名称筛错误，按 ts 字段筛时间。"""
    if not QMT_BRIDGE_LOG.is_file():
        return {
            "available": False,
            "error": f"找不到桥日志: {QMT_BRIDGE_LOG}（桥没开，或路径变了）",
            "events": [],
        }
    try:
        mtime = datetime.fromtimestamp(QMT_BRIDGE_LOG.stat().st_mtime)
    except OSError:
        mtime = None
    try:
        text = QMT_BRIDGE_LOG.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return {"available": True, "error": f"读取失败: {e}", "events": [], "mtime": None}

    cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")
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
        if ts and ts[:19] < cutoff_str:
            continue
        events.append(rec)
    return {
        "available": True,
        "mtime": mtime.isoformat(sep=" ") if mtime else None,
        "events": events[-max_lines:],
    }


def collect_news(limit: int = 20) -> Dict[str, Any]:
    """财经快讯：用 akshare 东方财富全球财经快讯（免费、不用 key，国内外都有）。

    这是国际国内新闻局势这块最省事的免费来源；以后要换更专业的新闻/搜索 API
    （比如 Tavily/博查），只用换这个函数的实现，调用方不用动。
    """
    try:
        import akshare as ak
    except ImportError as e:
        return {"available": False, "error": f"akshare 未安装: {e}", "items": []}

    try:
        df = ak.stock_info_global_em()
    except Exception as e:
        logger.warning("抓取财经快讯失败: %s", e)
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
