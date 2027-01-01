"""数据查询服务（PostgreSQL 门面）。

2026-12-27 起底层为 PostgreSQL（``stores/market_store.py`` / ``stores/factor_store.py``），
对外方法签名与返回结构保持稳定（历史调用方按此口径消费）：
- 返回 ``(数据, "postgresql")`` 二元组的方法保持二元组（第二值是来源标签，仅供日志）；
- 行数据仍是旧文档形态的 dict：``trade_date`` 为 ``"YYYY-MM-DD"`` 字符串（分钟线带时分秒）、
  ``updated_at`` 为 naive UTC ``datetime``、缺失值为 ``None``；
- 无数据时抛 ``ValueError`` 或返回空容器，与旧实现逐一对应。

表：``stock_info`` / ``ohlcv`` / ``capital_flow`` / ``sector`` + ``sector_members`` /
``lhb`` / ``factor_market`` / ``factor_sector`` / ``factor_dragon`` / ``factor_force`` /
``fundamental_pershare`` / ``fundamental_holder``（DDL 见 ``db/schema/001_init.sql``）。

日期约定：库内 ``trade_date`` 为 ``date``/``timestamp``；入参可用 ``YYYYMMDD``，内部
``normalize_date`` 归一。
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Callable, ClassVar, Dict, List, Optional, Tuple

import pandas as pd

from zstock.common.utils.common_utils import normalize_code, normalize_date
from zstock.data_management.db.errors import StorageUnavailableError
from zstock.data_management.stores import factor_store, market_store


def _default_query_concurrency() -> int:
    return max(4, min(12, (os.cpu_count() or 8) // 2))


logger = logging.getLogger(__name__)

# 资金流默认周期：通达信 L2 历史；东财快照为 today/3day/5day/10day
PERIOD_L2_DAILY = "L2_daily"

# period 映射：公开 API → 落库 period
_PERIOD_MAP = {
    "daily": "D",
    "1d": "D",
    "D": "D",
    "weekly": "W",
    "W": "W",
    "monthly": "M",
    "M": "M",
    "5m": "5m",
    "5min": "5m",
    "1m": "1m",
    "1min": "1m",
}

SOURCE_LABEL = "postgresql"


class DataQueryService:
    """统一数据查询服务（只读；未命中抛 ValueError 或返回空容器）。"""

    @staticmethod
    def _iter_date_windows(
        start_date: str,
        end_date: str,
        chunk_days: int,
    ) -> List[Tuple[str, str]]:
        """将日期区间切分为若干窗口（控制单次查询扫描量）。"""
        if chunk_days <= 0:
            return [(normalize_date(start_date), normalize_date(end_date))]

        start_str = normalize_date(start_date)
        end_str = normalize_date(end_date)
        if start_str > end_str:
            return []

        start_dt = datetime.strptime(start_str, "%Y-%m-%d")
        end_dt = datetime.strptime(end_str, "%Y-%m-%d")
        windows: List[Tuple[str, str]] = []
        cur = start_dt
        while cur <= end_dt:
            chunk_end = min(cur + timedelta(days=chunk_days - 1), end_dt)
            windows.append((cur.strftime("%Y-%m-%d"), chunk_end.strftime("%Y-%m-%d")))
            cur = chunk_end + timedelta(days=1)
        return windows

    _instance: ClassVar[Optional["DataQueryService"]] = None

    @classmethod
    def get_data_query_service(cls) -> "DataQueryService":
        """进程内单例。"""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        """清空单例，使下次 get_data_query_service 重新初始化。"""
        cls._instance = None

    @staticmethod
    def _finite_float(val: Any) -> Optional[float]:
        try:
            num = float(val)
        except (TypeError, ValueError):
            return None
        if num != num or num in (float("inf"), float("-inf")):
            return None
        return num

    @staticmethod
    def _fundamental_asof_map(
        pershare_docs: List[Dict],
        holder_docs: List[Dict],
    ) -> Dict[str, Dict[str, float]]:
        """把已按公告日截断的文档收成每股最新 BPS 与股东户数环比。"""
        out: Dict[str, Dict[str, float]] = {}
        bps_ann: Dict[str, str] = {}
        for doc in pershare_docs:
            code = doc.get("code")
            ann = doc.get("ann_date")
            bps = DataQueryService._finite_float(doc.get("bps"))
            if not code or not ann or bps is None or bps == 0:
                continue
            ann_s = str(ann)
            prev = bps_ann.get(code)
            if prev is not None and ann_s < prev:
                continue
            bps_ann[code] = ann_s
            out.setdefault(code, {})["bps"] = bps

        by_code: Dict[str, List[Tuple[str, str, float]]] = defaultdict(list)
        for doc in holder_docs:
            code = doc.get("code")
            ann = doc.get("ann_date")
            end = doc.get("end_date")
            sh = DataQueryService._finite_float(doc.get("shareholder"))
            if not code or not ann or not end or sh is None or sh <= 0:
                continue
            by_code[code].append((str(end), str(ann), sh))

        for code, records in by_code.items():
            records.sort(key=lambda item: item[0])
            chosen_ann: Optional[str] = None
            chosen_rate: Optional[float] = None
            for i in range(1, len(records)):
                prev_sh = records[i - 1][2]
                curr_sh = records[i][2]
                ann = records[i][1]
                rate = (curr_sh - prev_sh) / prev_sh
                if rate != rate or rate in (float("inf"), float("-inf")):
                    continue
                if chosen_ann is None or ann >= chosen_ann:
                    chosen_ann = ann
                    chosen_rate = rate
            if chosen_rate is not None:
                out.setdefault(code, {})["holder_change"] = chosen_rate
        return out

    def __init__(self):
        logger.info("查询服务初始化成功（PostgreSQL）")

    # =========================== OHLCV 行情 ===========================

    async def get_ohlcv(
        self,
        symbol: str,
        start_date: str,
        end_date: str,
        period: str = "daily",
    ) -> Tuple[pd.DataFrame, str]:
        """获取单只股票行情（日/周/月线）。无数据抛 ValueError。"""
        code = normalize_code(symbol)
        p = _PERIOD_MAP.get(period, "D")
        norm_start = normalize_date(start_date)
        norm_end = normalize_date(end_date)

        docs = await market_store.ohlcv_rows(code, p, norm_start, norm_end)
        if not docs:
            raise ValueError(f"无数据: {symbol} ({start_date} - {end_date})")

        return pd.DataFrame(docs), SOURCE_LABEL

    async def get_ohlcv_batch(
        self,
        codes: List[str],
        start_date: str,
        end_date: str,
        period: str = "daily",
        batch_size: int = 50,
        date_chunk_days: int = 90,
        query_concurrency: Optional[int] = None,
    ) -> Dict[str, pd.DataFrame]:
        """一次性查多只股票的 OHLCV，返回 {code: DataFrame}。无数据返回 {}。

        内部按「股票批次 × 日期窗口」分批查询，子查询 asyncio 并发执行。
        """
        if not codes:
            return {}
        pure_codes = [normalize_code(c) for c in codes]
        p = _PERIOD_MAP.get(period, "D")
        norm_start = normalize_date(start_date)
        norm_end = normalize_date(end_date)
        date_windows = self._iter_date_windows(norm_start, norm_end, date_chunk_days)

        parts_by_code: Dict[str, List[pd.DataFrame]] = defaultdict(list)
        chunks: List[Tuple[List[str], str, str]] = []
        for win_start, win_end in date_windows:
            for i in range(0, len(pure_codes), batch_size):
                chunks.append((pure_codes[i : i + batch_size], win_start, win_end))

        total_queries = len(chunks)
        if total_queries == 0:
            return {}

        if query_concurrency is None:
            query_concurrency = _default_query_concurrency()
        sem = asyncio.Semaphore(max(1, query_concurrency))
        done_queries = 0
        progress_lock = asyncio.Lock()

        async def _fetch_chunk(
            chunk: List[str], win_start: str, win_end: str
        ) -> List[Tuple[str, pd.DataFrame]]:
            nonlocal done_queries
            async with sem:
                try:
                    docs = await market_store.ohlcv_batch_chunk(
                        chunk, p, win_start, win_end, market_store.OHLCV_BATCH_COLUMNS
                    )
                except Exception as e:
                    logger.error(
                        "OHLCV batch 查询失败 (codes=%d, %s~%s): %s",
                        len(chunk),
                        win_start,
                        win_end,
                        e,
                    )
                    raise ValueError(
                        f"get_ohlcv_batch无法获取数据: codes={len(chunk)} "
                        f"({win_start} - {win_end})"
                    ) from e

                parts: List[Tuple[str, pd.DataFrame]] = []
                if docs:
                    df = pd.DataFrame(docs)
                    for code, g in df.groupby("code"):
                        parts.append((str(code), g))
                async with progress_lock:
                    done_queries += 1
                    if done_queries % 20 == 0 or done_queries == total_queries:
                        logger.info(
                            "  OHLCV 子查询进度 %d/%d (并发=%d, 窗口 %s~%s, 本批 %d 只)",
                            done_queries,
                            total_queries,
                            query_concurrency,
                            win_start,
                            win_end,
                            len(chunk),
                        )
                return parts

        for parts in await asyncio.gather(
            *[_fetch_chunk(chunk, ws, we) for chunk, ws, we in chunks]
        ):
            for code, g in parts:
                parts_by_code[code].append(g)

        if not parts_by_code:
            return {}

        out: Dict[str, pd.DataFrame] = {}
        for code, parts in parts_by_code.items():
            df = pd.concat(parts, ignore_index=True)
            if "trade_date" in df.columns:
                df = df.sort_values("trade_date").drop_duplicates(
                    subset=["trade_date"], keep="last"
                )
            out[code] = df.reset_index(drop=True)
        return out

    # =========================== 股票元数据 ===========================

    async def get_stock_info(self, symbol: str) -> Tuple[Dict, str]:
        """获取股票基本信息。无数据抛 ValueError。"""
        doc = await market_store.stock_info(normalize_code(symbol))
        if doc is not None:
            return doc, SOURCE_LABEL
        raise ValueError(f"get_stock_info无法获取数据: {symbol}")

    async def _fetch_traded_codes(
        self,
        start_date: str,
        end_date: Optional[str],
        period: str = "daily",
    ) -> List[str]:
        """直接查库取有行情的代码；异常上抛（不做吞错处理，交给调用方决定语义）。"""
        period_key = _PERIOD_MAP.get(period, period)
        codes = await market_store.traded_codes(start_date, end_date, period_key)
        return [normalize_code(c) for c in (codes or []) if c]

    async def get_traded_codes_on(
        self,
        trade_date: str,
        period: str = "daily",
    ) -> List[str]:
        """指定交易日有日线 bar 的代码（PIT 宇宙交集用）；失败返回空列表。"""
        td = normalize_date(trade_date)
        try:
            return await self._fetch_traded_codes(td, None, period)
        except Exception as e:
            logger.error("get_traded_codes_on(%s) 失败: %s", td, e)
            return []

    async def get_traded_codes_between(
        self,
        start_date: str,
        end_date: str,
        period: str = "daily",
    ) -> List[str]:
        """区间内任意交易日有行情的代码（回测加载宇宙，减轻幸存者偏差）；失败返回空列表。"""
        start = normalize_date(start_date)
        end = normalize_date(end_date)
        try:
            return await self._fetch_traded_codes(start, end, period)
        except Exception as e:
            logger.error("get_traded_codes_between(%s~%s) 失败: %s", start, end, e)
            return []

    async def get_all_stocks(
        self, as_of: Optional[str] = None
    ) -> Tuple[List[Dict], str]:
        """获取全 A 股信息列表（含创业板/科创板/北交所，含 ST）。

        as_of 非空时做 Point-in-Time 过滤：
        1) 若有 list_date / delist_date 字段则按上市/退市截断；
        2) 与当日有 OHLCV 的代码求交（排除尚未上市/已无行情的票）。

        第 2 步是 fail-closed：查询失败或当日返回空（非交易日/日线未同步）时
        直接抛 ValueError，绝不跳过交集返回全市场——跳过交集等于把未上市、
        已退市、当日停牌无行情的票都算进宇宙，会静默引入未来数据/幸存者偏差，
        且调用方只看到「一切正常」。
        """
        try:
            docs = await market_store.all_stocks()
            if not docs:
                raise ValueError("get_all_stocks无法获取数据")
            out = [d for d in docs if d.get("code")]
            if as_of:
                td = normalize_date(as_of)
                filtered: List[Dict] = []
                for d in out:
                    code = normalize_code(d.get("code"))
                    d = {**d, "code": code}
                    ld = d.get("list_date")
                    dd = d.get("delist_date")
                    try:
                        if ld and normalize_date(str(ld)) > td:
                            continue
                    except (TypeError, ValueError):
                        pass
                    try:
                        if dd and normalize_date(str(dd)) <= td:
                            continue
                    except (TypeError, ValueError):
                        pass
                    filtered.append(d)
                try:
                    traded = await self._fetch_traded_codes(td, None, "daily")
                except Exception as e:
                    logger.error("get_all_stocks(as_of=%s) PIT 交集查询失败: %s", td, e)
                    raise ValueError(
                        f"get_all_stocks(as_of={td}) 无法确认当日有行情的代码"
                        "（traded_codes 查询失败），拒绝跳过 PIT 交集返回全市场"
                    ) from e
                if not traded:
                    logger.error(
                        "get_all_stocks(as_of=%s) 当日无任何行情数据，PIT 交集为空", td
                    )
                    raise ValueError(
                        f"get_all_stocks(as_of={td}) 当日无行情数据"
                        "（非交易日或日线尚未同步），拒绝跳过 PIT 交集返回全市场"
                    )
                traded_set = set(traded)
                filtered = [d for d in filtered if d.get("code") in traded_set]
                out = filtered
            return out, SOURCE_LABEL
        except ValueError:
            raise
        except Exception as e:
            logger.error("从 PostgreSQL 获取全市场股票列表失败: %s", e)
            raise ValueError("get_all_stocks无法获取数据") from e

    # =========================== 资金流 ===========================

    async def get_capital_flow(
        self,
        symbol: str,
        trade_date: str,
        period: str = PERIOD_L2_DAILY,
    ) -> Tuple[Dict, str]:
        """获取股票资金流向。trade_date 接受 YYYY-MM-DD / YYYYMMDD。"""
        code = normalize_code(symbol)
        td_norm = normalize_date(trade_date)

        try:
            doc = await market_store.capital_flow_one(code, td_norm, period)
            if doc:
                return doc, SOURCE_LABEL
        except Exception as e:
            logger.error("从 PostgreSQL 获取资金流数据失败: %s", e)
            raise ValueError(
                f"get_capital_flow无数据: {symbol} ({trade_date})"
            ) from e

        raise ValueError(f"get_capital_flow无数据: {symbol} ({trade_date})")

    async def get_capital_flow_recent_days(
        self,
        codes: List[str],
        end_date: str,
        days: int = 5,
        period: str = PERIOD_L2_DAILY,
    ) -> Dict[str, List[Dict]]:
        """查询多只股票近 N 个交易日的资金流（每只各取最近 days 条，升序返回）。"""
        if not codes or days <= 0:
            return {}

        pure_codes = [normalize_code(c) for c in codes]
        td_norm = normalize_date(end_date)
        # 用日历窗口收窄扫描范围（交易日 ≈ 日历日 * 2/3，留足节假日缓冲）
        try:
            end_dt = datetime.strptime(td_norm, "%Y-%m-%d")
        except ValueError as e:
            raise ValueError(f"非法 end_date: {end_date}") from e
        lookback_calendar = max(days * 4, 21)
        start_bound = (end_dt - timedelta(days=lookback_calendar)).strftime("%Y-%m-%d")

        try:
            docs = await market_store.capital_flow_rows(
                pure_codes, period, start_bound, td_norm, descending=True
            )
        except Exception as e:
            logger.error("capital_flow recent_days 查询失败: %s", e)
            raise

        grouped: Dict[str, List[Dict]] = defaultdict(list)
        seen_dates: Dict[str, set] = defaultdict(set)
        for doc in docs or []:
            code = doc.get("code")
            if not code or len(grouped[code]) >= days:
                continue
            td = doc.get("trade_date")
            if td in seen_dates[code]:
                continue
            seen_dates[code].add(td)
            grouped[code].append(doc)

        # 反转为升序
        return {code: list(reversed(rows)) for code, rows in grouped.items()}

    async def get_capital_flow_range(
        self,
        codes: List[str],
        start_date: str,
        end_date: str,
        period: str = PERIOD_L2_DAILY,
        projection: Optional[Dict[str, int]] = None,
        batch_size: int = 50,
        date_chunk_days: int = 90,
        query_concurrency: Optional[int] = None,
    ) -> Dict[str, List[Dict]]:
        """查询多只股票在日期区间内的资金流，按 code 分组并按日期升序返回。

        projection 沿用旧投影写法（``{"main_net": 1, "_id": 0}``）；键名是
        capital_flow 的列名即生效，不认识的键（如 ``_id``）自动忽略。
        """
        if not codes:
            return {}

        pure_codes = [normalize_code(c) for c in codes]
        start_norm = normalize_date(start_date)
        end_norm = normalize_date(end_date)
        date_windows = self._iter_date_windows(start_norm, end_norm, date_chunk_days)
        grouped: Dict[str, List[Dict]] = defaultdict(list)

        if projection:
            columns = [k for k, v in projection.items() if v and k != "_id"]
        else:
            columns = ["code", "trade_date", "period", "main_net", "l_net", "m_net", "s_net", "xl_net", "turnover"]
        # 分组/排序依赖 code、trade_date，投影里必须带上
        for required in ("code", "trade_date"):
            if required not in columns:
                columns.append(required)

        chunks: List[Tuple[List[str], str, str]] = []
        for win_start, win_end in date_windows:
            for i in range(0, len(pure_codes), batch_size):
                chunks.append((pure_codes[i : i + batch_size], win_start, win_end))

        if not chunks:
            return {}

        if query_concurrency is None:
            query_concurrency = _default_query_concurrency()
        sem = asyncio.Semaphore(max(1, query_concurrency))

        async def _fetch_chunk(chunk: List[str], win_start: str, win_end: str) -> List[Dict]:
            async with sem:
                try:
                    return await market_store.capital_flow_rows(
                        chunk, period, win_start, win_end, columns=columns
                    )
                except Exception as e:
                    logger.error(
                        "capital_flow range 查询失败 (codes=%d, %s~%s): %s",
                        len(chunk),
                        win_start,
                        win_end,
                        e,
                    )
                    raise

        for docs in await asyncio.gather(
            *[_fetch_chunk(chunk, ws, we) for chunk, ws, we in chunks]
        ):
            for doc in docs or []:
                code = doc.get("code")
                if code:
                    grouped[code].append(doc)

        # 去重 + 升序
        out: Dict[str, List[Dict]] = {}
        for code, rows in grouped.items():
            seen = set()
            deduped = []
            for row in sorted(rows, key=lambda x: x.get("trade_date", "")):
                td = row.get("trade_date")
                if td in seen:
                    continue
                seen.add(td)
                deduped.append(row)
            out[code] = deduped
        return out

    # =========================== 龙虎榜 ===========================

    async def get_lhb(self, code: str, trade_date: str) -> Optional[Dict]:
        """获取单只股票单日龙虎榜数据。无数据返回 None。"""
        code_norm = normalize_code(code)
        td_norm = normalize_date(trade_date)
        try:
            return await market_store.lhb_one(code_norm, td_norm)
        except Exception as e:
            logger.debug("get_lhb 查询失败: %s (%s): %s", code, trade_date, e)
            return None

    async def _lhb_recent_window_start(self, end_date: str, days: int) -> Optional[str]:
        """含 end_date 在内、向前 days 个交易日的窗口起始日。无法确定时返回 None。"""
        try:
            end_dt = datetime.strptime(end_date, "%Y-%m-%d")
        except ValueError:
            return None
        lookback_calendar = max(days * 4, 21)
        start_bound = (end_dt - timedelta(days=lookback_calendar)).strftime("%Y-%m-%d")
        dates: List[str] = []
        try:
            dates = [
                str(d)[:10]
                for d in (await market_store.trade_dates(start_bound, end_date) or [])
                if str(d)[:10] <= end_date
            ]
        except Exception as e:
            logger.debug("龙虎榜交易日查询失败: %s", e)
        if not dates:
            try:
                from zstock.data_management.stores import calendar_store

                dates = calendar_store.days_between(start_bound, end_date) or []
            except Exception as e:
                logger.debug("龙虎榜交易日历查询失败: %s", e)
                dates = []
        if not dates:
            return None
        dates = sorted(set(dates))
        if len(dates) >= days:
            return dates[-days]
        return dates[0]

    async def get_lhb_recent(self, code: str, end_date: str, days: int = 10) -> List[Dict]:
        """获取近 N 个交易日的龙虎榜数据（升序）。无数据返回 []。

        days 是交易日窗口，不是上榜记录条数。窗口外的旧上榜不返回。
        """
        code_norm = normalize_code(code)
        td_norm = normalize_date(end_date)
        if days <= 0:
            return []

        window_start = await self._lhb_recent_window_start(td_norm, days)
        if not window_start:
            return []

        try:
            docs = await market_store.lhb_rows(
                [code_norm], window_start, td_norm, descending=False
            )
        except Exception as e:
            logger.debug("get_lhb_recent 查询失败: %s: %s", code, e)
            return []

        return list(docs or [])

    async def batch_get_lhb(self, codes: List[str], trade_date: str) -> Dict[str, Optional[Dict]]:
        """批量查询多只股票单日龙虎榜。返回 {code: lhb_doc or None}。"""
        if not codes:
            return {}

        codes_norm = [normalize_code(c) for c in codes]
        td_norm = normalize_date(trade_date)

        try:
            docs = await market_store.lhb_rows(codes_norm, td_norm, td_norm)
        except Exception as e:
            logger.debug("batch_get_lhb 查询失败: %s", e)
            return {c: None for c in codes_norm}

        result: Dict[str, Optional[Dict]] = {c: None for c in codes_norm}
        for doc in docs or []:
            code = doc.get("code")
            if code:
                result[code] = doc
        return result

    async def batch_get_lhb_recent(
        self,
        codes: List[str],
        end_date: str,
        days: int = 10,
    ) -> Dict[str, List[Dict]]:
        """批量查询多只股票近 N 个交易日的龙虎榜。返回 {code: [docs 升序]}。

        days 是交易日窗口，不是每只股票最近 N 条上榜记录。
        """
        if not codes or days <= 0:
            return {}

        codes_norm = [normalize_code(c) for c in codes]
        td_norm = normalize_date(end_date)
        empty: Dict[str, List[Dict]] = {c: [] for c in codes_norm}
        window_start = await self._lhb_recent_window_start(td_norm, days)
        if not window_start:
            return empty
        try:
            docs = await market_store.lhb_rows(codes_norm, window_start, td_norm)
        except Exception as e:
            logger.debug("batch_get_lhb_recent 查询失败: %s", e)
            return empty

        by_code: Dict[str, List[Dict]] = {c: [] for c in codes_norm}
        for doc in docs or []:
            code = doc.get("code")
            if code in by_code:
                by_code[code].append(doc)
        for code, rows in by_code.items():
            rows.sort(key=lambda d: str(d.get("trade_date", "")))
            by_code[code] = rows
        return by_code

    # =========================== 板块 ===========================

    async def get_sector_list(
        self, prefix: Optional[str] = "SW2"
    ) -> Tuple[List[Dict], str]:
        """获取板块列表（元数据：sector_code / sector_name / sector_type / stocks）。

        Args:
            prefix: 板块前缀过滤，默认 'SW2'。传 None 或 '' 返回全部。
        """
        try:
            docs = await market_store.sector_list(prefix, source="xtquant", limit=10000)
            return docs, SOURCE_LABEL
        except Exception as e:
            logger.error("从 PostgreSQL 获取板块列表失败: %s", e)
            raise ValueError("get_sector_list无法获取数据") from e

    async def get_sector_stocks(self, sector_code: str) -> Tuple[List[str], str]:
        """获取板块成分股代码列表（纯 6 位代码字符串）。"""
        try:
            codes = await market_store.sector_members(sector_code, source="xtquant")
            if codes:
                return codes, SOURCE_LABEL
        except Exception as e:
            logger.error("从 PostgreSQL 获取板块成分股失败: %s", e)
            raise ValueError("get_sector_stocks无法获取数据") from e

        raise ValueError("get_sector_stocks无法获取数据")

    async def get_sector_stocks_batch(
        self, sector_codes: List[str]
    ) -> Dict[str, List[str]]:
        """一次性查多个板块的成分股，返回 {sector_code: [codes]}。"""
        if not sector_codes:
            return {}
        try:
            return await market_store.sector_members_batch(sector_codes, source="xtquant")
        except Exception as e:
            logger.error("sector_stocks batch 查询失败: %s", e)
            raise ValueError("get_sector_stocks_batch无法获取数据") from e

    # =========================== 因子预计算查询 ===========================

    async def get_factor_market(self, trade_date: str) -> Optional[Dict]:
        """获取 M1 市场因子原始值。无数据返回 None。"""
        return await factor_store.factor_market_one(normalize_date(trade_date))

    async def get_factor_sectors(self, trade_date: str) -> List[Dict]:
        """获取 M2 板块因子原始值（全板块，按 sector_code 升序）。"""
        return await factor_store.factor_sector_rows(normalize_date(trade_date))

    async def get_factor_dragons(
        self,
        trade_date: str,
        sector_codes: Optional[List[str]] = None,
    ) -> List[Dict]:
        """获取 M3 龙头因子原始值。sector_codes=None → 返回全部。"""
        return await factor_store.factor_dragon_rows(
            normalize_date(trade_date), sector_codes or None
        )

    async def get_factor_forces(self, trade_date: str) -> List[Dict]:
        """获取 M4 合力因子原始值（全部候选）。"""
        return await factor_store.factor_force_rows(normalize_date(trade_date))

    # =========================== 因子预计算区间查询 ===========================

    @staticmethod
    def _factor_range_concurrency(cap: int = 8) -> int:
        """因子区间查询的窗口并发上限（优先读环境变量，缺省保守取小）。"""
        raw = os.environ.get("ZSTOCK_FACTOR_CONCURRENCY") or os.environ.get("ZSTOCK_OHLCV_CONCURRENCY")
        if raw:
            try:
                n = int(raw)
            except ValueError:
                n = min(4, _default_query_concurrency())
        else:
            n = min(4, _default_query_concurrency())
        return max(1, min(cap, n))

    async def _window_with_retry(
        self,
        kind: str,
        win_start: str,
        win_end: str,
        *,
        attempts: int = 5,
    ) -> List[Dict]:
        """单窗口取数，连接类故障退避重试（最多 attempts 次）。"""
        last_err: Optional[BaseException] = None
        for attempt in range(1, attempts + 1):
            try:
                return await factor_store.factor_range(kind, win_start, win_end)
            except Exception as e:
                last_err = e
                msg = str(e).lower()
                retryable = isinstance(e, StorageUnavailableError) or any(
                    tok in msg for tok in ("timed out", "timeout", "connection", "server closed")
                )
                if not retryable or attempt >= attempts:
                    raise
                wait = min(45, 2 ** (attempt - 1))
                logger.error(
                    "  factor_%s 窗口 %s~%s 失败，%ds 后重试 (%d/%d): %s",
                    kind,
                    win_start,
                    win_end,
                    wait,
                    attempt,
                    attempts,
                    e,
                )
                await asyncio.sleep(wait)
        raise last_err or RuntimeError(f"factor_{kind} 窗口查询失败")

    async def _fetch_factor_range(
        self,
        kind: str,
        start_date: str,
        end_date: str,
        *,
        date_chunk_days: int = 60,
        query_concurrency: Optional[int] = None,
        sink: Optional[Callable[[List[Dict]], None]] = None,
    ) -> List[Dict]:
        """按日期窗口并发拉取某类因子；sink 用于流式消费，避免长区间结果在 list 里翻倍占内存。"""
        start = normalize_date(start_date)
        end = normalize_date(end_date)
        windows = self._iter_date_windows(start, end, date_chunk_days)
        if not windows:
            return []
        if query_concurrency is None:
            query_concurrency = self._factor_range_concurrency()
        sem = asyncio.Semaphore(max(1, query_concurrency))
        total = len(windows)
        done = 0
        n_docs = 0
        progress_lock = asyncio.Lock()

        async def _fetch(win_start: str, win_end: str) -> List[Dict]:
            nonlocal done, n_docs
            async with sem:
                docs = await self._window_with_retry(kind, win_start, win_end)
                async with progress_lock:
                    done += 1
                    n_docs += len(docs)
                    if sink is not None and docs:
                        sink(docs)
                    if done == 1 or done == total or done % 10 == 0:
                        logger.info(
                            "  factor_%s 窗口进度 %d/%d (并发=%d, %s~%s, 本窗 %d 条)",
                            kind,
                            done,
                            total,
                            query_concurrency,
                            win_start,
                            win_end,
                            len(docs),
                        )
                return [] if sink is not None else docs

        parts = await asyncio.gather(*[_fetch(ws, we) for ws, we in windows])
        out: List[Dict] = []
        if sink is None:
            for part in parts:
                out.extend(part)
            n_docs = len(out)
        logger.info(
            "factor_%s 区间 %s~%s: %d 条 (%d 窗口, 并发=%d)",
            kind,
            start,
            end,
            n_docs,
            total,
            query_concurrency,
        )
        return out

    async def get_factor_market_range(
        self,
        start_date: str,
        end_date: str,
        *,
        sink: Optional[Callable[[List[Dict]], None]] = None,
    ) -> List[Dict]:
        """获取 M1 市场因子（区间）。"""
        return await self._fetch_factor_range(
            "market",
            start_date,
            end_date,
            date_chunk_days=180,
            query_concurrency=self._factor_range_concurrency(8),
            sink=sink,
        )

    async def get_factor_sectors_range(
        self,
        start_date: str,
        end_date: str,
        *,
        sink: Optional[Callable[[List[Dict]], None]] = None,
    ) -> List[Dict]:
        """获取 M2 板块因子（区间）。"""
        return await self._fetch_factor_range(
            "sector",
            start_date,
            end_date,
            date_chunk_days=90,
            query_concurrency=self._factor_range_concurrency(8),
            sink=sink,
        )

    async def get_factor_dragons_range(
        self,
        start_date: str,
        end_date: str,
        *,
        sink: Optional[Callable[[List[Dict]], None]] = None,
    ) -> List[Dict]:
        """获取 M3 龙头因子（区间）。默认单窗口串行 + 7 日切片，控制峰值内存。"""
        return await self._fetch_factor_range(
            "dragon",
            start_date,
            end_date,
            date_chunk_days=7,
            query_concurrency=self._factor_range_concurrency(1),
            sink=sink,
        )

    async def get_factor_forces_range(
        self,
        start_date: str,
        end_date: str,
        *,
        sink: Optional[Callable[[List[Dict]], None]] = None,
    ) -> List[Dict]:
        """获取 M4 合力因子（区间）。同 M3，默认串行低峰值。"""
        return await self._fetch_factor_range(
            "force",
            start_date,
            end_date,
            date_chunk_days=7,
            query_concurrency=self._factor_range_concurrency(1),
            sink=sink,
        )

    # =========================== 基本面财务数据查询 ===========================

    async def get_all_fundamental_pershare(self) -> List[Dict]:
        """获取全量每股指标文档（包含 bps 字段）。"""
        return await market_store.pershare_rows()

    async def get_all_fundamental_holder(self) -> List[Dict]:
        """获取全量股东数历史文档。"""
        return await market_store.holder_rows()

    async def get_fundamental_asof(self, asof_date: str) -> Dict[str, Dict[str, float]]:
        """截至公告日 asof_date（含）的最新 BPS 与股东户数环比。

        返回 ``{code: {"bps": float, "holder_change": float}}``，缺哪项就不写哪项。
        """
        asof = normalize_date(asof_date)
        pershare = await market_store.pershare_rows(asof)
        holder = await market_store.holder_rows(asof)
        return self._fundamental_asof_map(pershare or [], holder or [])


get_data_query_service = DataQueryService.get_data_query_service
