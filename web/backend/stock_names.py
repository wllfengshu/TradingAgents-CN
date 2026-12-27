"""证券代码 → 展示名称（订单列表、影子页等 Web 展示共用）。"""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List

from zstock.common.utils.common_utils import normalize_code

logger = logging.getLogger(__name__)

# 常见 ETF / 债券基金；库里 / 现货里没有时用固定名。
KNOWN_DISPLAY_NAMES: Dict[str, str] = {
    "511090": "30年国债 ETF",
    "511260": "10年国债 ETF",
    "511520": "政金债 ETF",
    "512800": "银行 ETF",
    "512880": "证券 ETF",
    "518880": "黄金 ETF",
    "159509": "纳指科技 ETF",
    "510300": "沪深300 ETF",
}


def _code_key(raw: Any) -> str:
    c = normalize_code(str(raw or ""))
    if not c:
        return ""
    c = c.split(".")[0]
    if c.isdigit() and len(c) <= 6:
        return c.zfill(6)
    return c


def _code_variants(code: str) -> List[str]:
    """代码格式不统一时（去零/补零）用多个键查询。"""
    if not code:
        return []
    base = _code_key(code)
    if not base:
        return []
    out = {base}
    if base.isdigit():
        out.add(base.lstrip("0") or "0")
        out.add(base.zfill(6))
    return list(out)


def _lookup_spot_name(cache: Dict[str, str], code: str) -> str:
    for key in _code_variants(code):
        hit = cache.get(key)
        if hit:
            return str(hit).strip()
    norm = _code_key(code)
    for k, v in cache.items():
        if _code_key(k) == norm:
            return str(v).strip()
    return ""


def _unique_codes(codes: Iterable[Any]) -> List[str]:
    seen: Dict[str, None] = {}
    for raw in codes:
        key = _code_key(raw)
        if key:
            seen[key] = None
    return list(seen.keys())


async def resolve_stock_names(db: Any, codes: Iterable[Any]) -> Dict[str, str]:
    """批量解析 6 位代码的展示名：已知表 → PG stock_info / ohlcv.name → akshare 现货缓存。

    ``db`` 参数仅为兼容旧调用签名，已不使用。
    """
    uniq = _unique_codes(codes)
    if not uniq:
        return {}

    out: Dict[str, str] = {c: KNOWN_DISPLAY_NAMES.get(c, "") for c in uniq}
    missing = [c for c in uniq if not out[c]]

    if missing:
        try:
            from zstock.data_management.stores import market_store

            found = await market_store.stock_names(missing)
            for c in missing:
                name = str(found.get(c) or "").strip()
                if name:
                    out[c] = name
        except Exception as e:
            logger.error("resolve_stock_names 查询 stock_info/ohlcv 名称失败: %s", e)

    missing = [c for c in uniq if not out.get(c) or out.get(c) == c]
    if missing:
        try:
            import asyncio

            from zstock.common.utils.akshare_utils import _build_name_cache, _get_ak

            # 全市场现货快照是同步网络 IO，必须下沉线程池，避免阻塞主事件循环与调度循环
            cache = await asyncio.to_thread(lambda: _build_name_cache(_get_ak()))
            for c in missing:
                hit = _lookup_spot_name(cache, c)
                if hit:
                    out[c] = hit
        except Exception as e:
            logger.debug("resolve_stock_names akshare 降级失败: %s", e)

    for c in uniq:
        if not out.get(c):
            out[c] = c
    return out

