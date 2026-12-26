"""证券代码 → 展示名称（订单列表、影子页等 Web 展示共用）。"""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List

from zstock.common.utils.common_utils import normalize_code

logger = logging.getLogger(__name__)

# 常见 ETF / 债券基金；Mongo / 现货里没有时用固定名。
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
    """Mongo / akshare 里代码格式不统一时用多个键查询。"""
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
    """批量解析 6 位代码的展示名：已知表 → Mongo zstock_stock_info → akshare 现货缓存。"""
    uniq = _unique_codes(codes)
    if not uniq:
        return {}

    out: Dict[str, str] = {c: KNOWN_DISPLAY_NAMES.get(c, "") for c in uniq}
    missing = [c for c in uniq if not out[c]]

    if missing and db is not None:
        try:
            query_codes: List[str] = []
            for c in missing:
                query_codes.extend(_code_variants(c))
            cursor = db["zstock_stock_info"].find(
                {"code": {"$in": list(set(query_codes))}},
                {"_id": 0, "code": 1, "name": 1},
            )
            async for doc in cursor:
                code = _code_key(doc.get("code"))
                name = str(doc.get("name") or "").strip()
                if code and name:
                    out[code] = name
        except Exception as e:
            logger.error("resolve_stock_names Mongo stock_info 查询失败: %s", e)

        still = [c for c in uniq if not out.get(c) or out.get(c) == c]
        if still:
            try:
                ohclv_codes = list({c for c in still})
                cursor = db["zstock_ohlcv"].find(
                    {"code": {"$in": ohclv_codes}, "name": {"$type": "string"}},
                    {"_id": 0, "code": 1, "name": 1},
                ).sort("trade_date", -1)
                seen: Dict[str, None] = {}
                async for doc in cursor:
                    code = _code_key(doc.get("code"))
                    if not code or code in seen:
                        continue
                    name = str(doc.get("name") or "").strip()
                    if name:
                        seen[code] = None
                        out[code] = name
            except Exception as e:
                logger.debug("resolve_stock_names Mongo ohlcv.name 降级失败: %s", e)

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

