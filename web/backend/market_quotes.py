"""工作台行情：上证/深证/创业板/沪深300 + 国际金价。

仅供 web 层使用；不进入 strategy / factor。优先 akshare，失败回退 Mongo OHLCV。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_CACHE: Dict[str, Any] = {"ts": 0.0, "payload": None}
_CACHE_TTL_SEC = 60.0

# 首页指数：统一用纯数字代码；新浪现货带 sh/sz 前缀，Mongo 用 6 位码。
_INDEX_SPECS: Tuple[Tuple[str, str, str], ...] = (
    # code, 展示名, 新浪代码
    ("000001", "上证指数", "sh000001"),
    ("399001", "深证成指", "sz399001"),
    ("399006", "创业板指", "sz399006"),
    ("000300", "沪深300", "sh000300"),
)


def _f(val: Any) -> Optional[float]:
    if val is None:
        return None
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    if x != x:  # NaN
        return None
    return x


def _quote(
    *,
    code: str,
    name: str,
    price: Optional[float],
    change_pct: Optional[float] = None,
    currency: str = "CNY",
    asof: Optional[str] = None,
    source: str = "",
    message: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "code": code,
        "name": name,
        "price": price,
        "change_pct": change_pct,
        "currency": currency,
        "asof": asof,
        "source": source,
        "message": message,
    }
    if extra:
        out.update(extra)
    return out


def _fetch_index_spot() -> List[Dict[str, Any]]:
    """新浪指数现货（含深证/创业板）；东财接口缺深市宽基。"""
    from zstock.common.utils.akshare_utils import _get_ak

    ak = _get_ak()
    spot = ak.stock_zh_index_spot_sina()
    if spot is None or getattr(spot, "empty", True):
        raise RuntimeError("指数现货为空")
    code_col = "代码" if "代码" in spot.columns else spot.columns[0]
    name_col = "名称" if "名称" in spot.columns else None
    price_col = "最新价" if "最新价" in spot.columns else None
    pct_col = "涨跌幅" if "涨跌幅" in spot.columns else None
    out: List[Dict[str, Any]] = []
    sina_codes = {sina for _, _, sina in _INDEX_SPECS}
    subset = spot[spot[code_col].astype(str).isin(sina_codes)]
    by_sina = {str(r[code_col]): r for _, r in subset.iterrows()}
    for code, fallback_name, sina in _INDEX_SPECS:
        r = by_sina.get(sina)
        if r is None:
            out.append(
                _quote(
                    code=code,
                    name=fallback_name,
                    price=None,
                    message="指数现货无此代码",
                )
            )
            continue
        name = (
            str(r[name_col])
            if name_col and r.get(name_col) is not None
            else fallback_name
        )
        out.append(
            _quote(
                code=code,
                name=name,
                price=_f(r[price_col]) if price_col else None,
                change_pct=_f(r[pct_col]) if pct_col else None,
                currency="CNY",
                source="akshare:stock_zh_index_spot_sina",
            )
        )
    return out


def _fetch_comex_gold() -> Dict[str, Any]:
    from zstock.common.utils.akshare_utils import _get_ak

    ak = _get_ak()
    df = ak.futures_foreign_commodity_realtime(symbol="GC")
    if df is None or getattr(df, "empty", True):
        raise RuntimeError("COMEX 金价为空")
    r = df.iloc[0]
    name = str(r.get("名称") or "COMEX黄金")
    return _quote(
        code="GC",
        name=name,
        price=_f(r.get("最新价")),
        change_pct=_f(r.get("涨跌幅")),
        currency="USD",
        asof=str(r.get("日期") or r.get("行情时间") or "") or None,
        source="akshare:futures_foreign_commodity_realtime",
        extra={"cny_per_gram": _f(r.get("人民币报价"))},
    )


def _fetch_sge_gold() -> Dict[str, Any]:
    """上海金交所基准价（元/克），作国内金价补充。"""
    from zstock.common.utils.akshare_utils import _get_ak

    ak = _get_ak()
    df = ak.spot_golden_benchmark_sge()
    if df is None or getattr(df, "empty", True):
        raise RuntimeError("SGE 金价为空")
    r = df.iloc[-1]
    # 优先晚盘，其次早盘
    price = _f(r.get("晚盘价"))
    session = "晚盘"
    if price is None:
        price = _f(r.get("早盘价"))
        session = "早盘"
    prev = None
    if len(df) >= 2:
        prev_r = df.iloc[-2]
        prev = _f(prev_r.get("晚盘价")) or _f(prev_r.get("早盘价"))
    change_pct = None
    if price is not None and prev not in (None, 0):
        change_pct = (price - prev) / prev * 100.0
    return _quote(
        code="SGE",
        name="上海金基准价",
        price=price,
        change_pct=change_pct,
        currency="CNY/g",
        asof=str(r.get("交易时间") or "") or None,
        source="akshare:spot_golden_benchmark_sge",
        extra={"session": session},
    )


async def _mongo_index_fallback(code: str, name: str) -> Dict[str, Any]:
    """从 Mongo 日线取最近两根，估涨跌幅。"""
    try:
        from zstock.data_management.query_service import get_data_query_service

        qs = get_data_query_service()
        # 取一段足够覆盖最近交易日
        from datetime import datetime, timedelta, timezone

        now_sh = datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
        end = now_sh.strftime("%Y-%m-%d")
        start = (now_sh - timedelta(days=20)).strftime("%Y-%m-%d")
        # 沪深300 库内常见 399300
        candidates = [code]
        if code == "000300":
            candidates.append("399300")
        df = None
        for c in candidates:
            df, _ = await qs.get_ohlcv(c, start, end, period="daily")
            if df is not None and not getattr(df, "empty", True):
                break
        if df is None or getattr(df, "empty", True) or "close" not in df.columns:
            return _quote(
                code=code,
                name=name,
                price=None,
                message="Mongo 无日线",
                source="mongo",
            )
        closes = [float(x) for x in df["close"].tolist() if x is not None]
        if not closes:
            return _quote(code=code, name=name, price=None, message="Mongo close 空", source="mongo")
        price = closes[-1]
        change_pct = None
        if len(closes) >= 2 and closes[-2]:
            change_pct = (closes[-1] - closes[-2]) / closes[-2] * 100.0
        asof = None
        if "trade_date" in df.columns:
            asof = str(df["trade_date"].iloc[-1])
        return _quote(
            code=code,
            name=name,
            price=price,
            change_pct=change_pct,
            currency="CNY",
            asof=asof,
            source="mongo:ohlcv",
            message="akshare 失败，已回退 Mongo",
        )
    except Exception as e:
        return _quote(
            code=code,
            name=name,
            price=None,
            message=str(e)[:120],
            source="mongo",
        )


def _sync_live_bundle() -> Dict[str, Any]:
    """同步拉取：指数现货 + COMEX + SGE。"""
    indexes: List[Dict[str, Any]] = []
    index_err = ""
    try:
        indexes = _fetch_index_spot()
    except Exception as e:
        index_err = str(e)[:160]
        logger.error("工作台指数现货失败: %s", e)
        indexes = [
            _quote(code=c, name=n, price=None, message=index_err)
            for c, n, _ in _INDEX_SPECS
        ]

    gold_intl: Dict[str, Any]
    try:
        gold_intl = _fetch_comex_gold()
    except Exception as e:
        logger.error("工作台 COMEX 金价失败: %s", e)
        gold_intl = _quote(
            code="GC",
            name="COMEX黄金",
            price=None,
            currency="USD",
            message=str(e)[:120],
        )

    gold_sge: Dict[str, Any]
    try:
        gold_sge = _fetch_sge_gold()
    except Exception as e:
        logger.error("工作台 SGE 金价失败: %s", e)
        gold_sge = _quote(
            code="SGE",
            name="上海金基准价",
            price=None,
            currency="CNY/g",
            message=str(e)[:120],
        )

    quotes = list(indexes) + [gold_intl, gold_sge]
    sh = next((q for q in indexes if q.get("code") == "000001"), indexes[0] if indexes else None)
    return {
        "quotes": quotes,
        "index": sh
        or _quote(code="000001", name="上证指数", price=None, message=index_err),
        "gold": gold_intl,
        "gold_sge": gold_sge,
        "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


async def get_market_bundle(*, force: bool = False) -> Dict[str, Any]:
    """带短缓存的行情包；指数全空时用 Mongo 回退补齐。"""
    now = time.time()
    cached = _CACHE.get("payload")
    if (
        not force
        and cached is not None
        and (now - float(_CACHE.get("ts") or 0)) < _CACHE_TTL_SEC
    ):
        return cached

    try:
        bundle = await asyncio.wait_for(
            asyncio.to_thread(_sync_live_bundle),
            timeout=12.0,
        )
    except Exception as e:
        logger.error("工作台行情超时/失败: %s", e)
        bundle = {
            "quotes": [
                _quote(code=c, name=n, price=None, message=str(e)[:120])
                for c, n, _ in _INDEX_SPECS
            ]
            + [
                _quote(code="GC", name="COMEX黄金", price=None, currency="USD", message=str(e)[:120]),
                _quote(
                    code="SGE",
                    name="上海金基准价",
                    price=None,
                    currency="CNY/g",
                    message=str(e)[:120],
                ),
            ],
            "index": _quote(code="000001", name="上证指数", price=None, message=str(e)[:120]),
            "gold": _quote(code="GC", name="COMEX黄金", price=None, currency="USD", message=str(e)[:120]),
            "gold_sge": _quote(
                code="SGE", name="上海金基准价", price=None, currency="CNY/g", message=str(e)[:120]
            ),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }

    # 指数价全空 → Mongo 回退
    quotes = list(bundle.get("quotes") or [])
    need_mongo = [
        q
        for q in quotes
        if q.get("code") in {c for c, _, _ in _INDEX_SPECS} and q.get("price") is None
    ]
    if need_mongo:
        filled = await asyncio.gather(
            *[_mongo_index_fallback(str(q["code"]), str(q["name"])) for q in need_mongo]
        )
        by_code = {f["code"]: f for f in filled}
        quotes = [by_code.get(str(q["code"]), q) if q.get("price") is None and str(q.get("code")) in by_code else q for q in quotes]
        bundle["quotes"] = quotes
        sh = next((q for q in quotes if q.get("code") == "000001"), None)
        if sh:
            bundle["index"] = sh

    # 以写入时刻为缓存起点：同步拉取最多耗时 12s，若用进入函数的 now，
    # 实际缓存有效期会被无声缩短。
    _CACHE["ts"] = time.time()
    _CACHE["payload"] = bundle
    return bundle
