from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal

from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api/sources", tags=["sources"])

SourceName = Literal["akshare", "qmt_bridge", "stockdb", "all"]


class TestBody(BaseModel):
    source: SourceName = "all"


def _now() -> str:
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None).isoformat(timespec="seconds")


def _akshare_meta() -> Dict[str, Any]:
    try:
        import akshare  # noqa: F401

        installed = True
        version = getattr(akshare, "__version__", None)
    except Exception:
        installed = False
        version = None
    return {
        "id": "akshare",
        "name": "akshare",
        "endpoint": f"package akshare{f'@{version}' if version else ''}",
        "configured": installed,
    }


def _qmt_meta() -> Dict[str, Any]:
    host = os.environ.get("QMT_BRIDGE_HOST", "127.0.0.1")
    port = os.environ.get("QMT_BRIDGE_PORT", "18766")
    script = os.environ.get("QMT_BRIDGE_SCRIPT", r"D:\GJZQqmt\1-脚本\HTTP桥_API.py")
    token = os.environ.get("QMT_BRIDGE_TOKEN")
    if not token:
        try:
            from zstock.common.utils.qmt_util import _read_bridge_setting

            token = _read_bridge_setting("TOKEN")
        except Exception:
            token = ""
    return {
        "id": "qmt_bridge",
        "name": "QMT 桥",
        "endpoint": f"http://{host}:{port}/rpc · script={script}",
        "configured": bool(token),
    }


def _stockdb_meta() -> Dict[str, Any]:
    host = os.environ.get("STOCKDB_HOST", "127.0.0.1")
    port = os.environ.get("STOCKDB_PORT", "7899")
    pybao = os.environ.get("STOCKDB_PYBAO", r"D:\stockdb\pybao")
    sdk_ok = Path(pybao).joinpath("stock_sdk.py").is_file() or Path(pybao).exists()
    return {
        "id": "stockdb",
        "name": "stockdb",
        "endpoint": f"{host}:{port} · sdk={pybao}",
        "configured": sdk_ok,
    }


def _test_akshare() -> Dict[str, Any]:
    t0 = time.perf_counter()
    meta = _akshare_meta()
    if not meta["configured"]:
        return {
            **meta,
            "ok": False,
            "status": "未配置",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "message": "akshare 未安装",
            "checked_at": _now(),
        }
    try:
        from zstock.common.utils.akshare_utils import _get_ak

        ak = _get_ak()
        # 轻量样本：交易日历前几行
        fn = getattr(ak, "tool_trade_date_hist_sina", None) or getattr(
            ak, "stock_zh_index_daily", None
        )
        if fn is None:
            sample = "import ok"
        else:
            try:
                df = fn()
                sample = f"rows={len(df)}" if hasattr(df, "__len__") else "ok"
            except TypeError:
                df = ak.stock_zh_index_spot_em()
                sample = f"rows={len(df)}"
        return {
            **meta,
            "ok": True,
            "status": "正常",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "message": sample,
            "checked_at": _now(),
        }
    except Exception as e:
        return {
            **meta,
            "ok": False,
            "status": "异常",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "message": str(e)[:240],
            "checked_at": _now(),
        }


def _test_qmt() -> Dict[str, Any]:
    t0 = time.perf_counter()
    meta = _qmt_meta()
    if not meta["configured"]:
        return {
            **meta,
            "ok": False,
            "status": "未配置",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "message": "缺少桥 Token",
            "checked_at": _now(),
        }
    try:
        from zstock.common.utils.qmt_util import QMTUtil

        util = QMTUtil()
        ok = util.connect()
        return {
            **meta,
            "ok": bool(ok),
            "status": "正常" if ok else "异常",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "message": "ping=ok" if ok else "connect 失败",
            "checked_at": _now(),
        }
    except Exception as e:
        return {
            **meta,
            "ok": False,
            "status": "异常",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "message": str(e)[:240],
            "checked_at": _now(),
        }


def _test_stockdb() -> Dict[str, Any]:
    t0 = time.perf_counter()
    meta = _stockdb_meta()
    if not meta["configured"]:
        return {
            **meta,
            "ok": False,
            "status": "未配置",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "message": "stock_sdk 路径不可用",
            "checked_at": _now(),
        }
    try:
        from zstock.common.utils.stockdb_utils import StockDbClient

        client = StockDbClient()
        client.connect()
        # 极少样本：单代码近端日线（失败也不阻断 connect 成功语义，但优先读到样本）
        end = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        start = end
        try:
            bars = client.get_bars(["000001"], start=start, end=end, frequency="1d")
            n = len(next(iter(bars.values()))) if bars else 0
            msg = f"sample bars={n}"
        except Exception as e:
            msg = f"connected; sample skip: {e}"[:200]
        return {
            **meta,
            "ok": True,
            "status": "正常",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "message": msg,
            "checked_at": _now(),
        }
    except Exception as e:
        return {
            **meta,
            "ok": False,
            "status": "异常",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "message": str(e)[:240],
            "checked_at": _now(),
        }


_LAST: Dict[str, Dict[str, Any]] = {}
_LAST_LOCK = threading.Lock()


def _run_one(source: str) -> Dict[str, Any]:
    if source == "akshare":
        result = _test_akshare()
    elif source == "qmt_bridge":
        result = _test_qmt()
    elif source == "stockdb":
        result = _test_stockdb()
    else:
        raise ValueError(source)
    with _LAST_LOCK:
        _LAST[source] = result
    return result


@router.get("/status")
async def sources_status():
    items: List[Dict[str, Any]] = []
    for meta_fn, sid in (
        (_akshare_meta, "akshare"),
        (_qmt_meta, "qmt_bridge"),
        (_stockdb_meta, "stockdb"),
    ):
        meta = meta_fn()
        with _LAST_LOCK:
            last = dict(_LAST.get(sid) or {})
        if last:
            items.append(last)
        else:
            items.append(
                {
                    **meta,
                    "ok": None,
                    "status": "未知",
                    "latency_ms": None,
                    "message": "",
                    "checked_at": None,
                }
            )
    return {"items": items}


@router.post("/test")
async def sources_test(body: TestBody):
    import asyncio

    targets = ["akshare", "qmt_bridge", "stockdb"] if body.source == "all" else [body.source]
    results = []
    for sid in targets:
        results.append(await asyncio.to_thread(_run_one, sid))
    return {"items": results}
