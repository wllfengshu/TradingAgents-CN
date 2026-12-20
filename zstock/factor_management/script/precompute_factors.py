"""
因子预计算脚本（手动批处理，不属于在线策略流程）

职责：
1. 从 MongoDB 加载全部个股 OHLCV / 资金流（不主板/ST/黑名单过滤）
2. 对各层（M1~M4）按各自宇宙独立算 raw（层间无过滤、无编排漏斗）
3. 写入 zstock_factor_* 集合

用法：
    python -m zstock.factor_management.script.precompute_factors --start 2026-01-01 --end 2026-06-30
    python -m zstock.factor_management.script.precompute_factors --date 2026-05-15 --lookback 90
    python -m zstock.factor_management.script.precompute_factors --start 2024-01-01 --end 2024-12-31 --workers 16 --load-workers 8

并发（默认最多占用约一半 CPU/内存，见 ZSTOCK_RESOURCE_FRACTION）：
    环境变量 ZSTOCK_RESOURCE_FRACTION=0.5（默认）
    ZSTOCK_PRECOMPUTE_WORKERS / ZSTOCK_PRECOMPUTE_LOAD_WORKERS / ZSTOCK_PRECOMPUTE_QUERY_WORKERS

打分 / 漏斗过滤在策略层（StrategyPipeline / signal_funnel），不要走本脚本。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import sys
from bisect import bisect_left, bisect_right
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd
import numpy as np

from zstock.common.utils.common_utils import (
    ensure_ohlcv_sorted,
    is_index_code,
    normalize_code,
)
from zstock.factor_management.factors_dragon import DragonFactors
from zstock.factor_management.factors_force import ForceFactors
from zstock.factor_management.factors_market import MarketFactors
from zstock.factor_management.factors_sector import SectorFactors

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger(__name__)

# 北证50 与 sync_ohlcv.INDEX_CODES 对齐；399xxx 由 is_index_code 排除。
_EXTRA_INDEX_CODES = frozenset({"899050"})
# 无板块归属的个股仍写入龙头/合力，保证覆盖对齐 OHLCV。
_UNASSIGNED_SECTOR = "_UNASSIGNED"


def _is_stock_code(code: Any) -> bool:
    if not code:
        return False
    c = normalize_code(str(code))
    if not c or c in _EXTRA_INDEX_CODES:
        return False
    return not is_index_code(c)


def _cpu_default_workers() -> int:
    return max(1, (os.cpu_count() or 8) // 2)


def _resolve_worker_count(
    env_key: str,
    default_value: int,
    *,
    name: str,
) -> int:
    raw = os.environ.get(env_key)
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            logger.warning("忽略无效环境变量 %s=%r，使用默认 %s=%d", env_key, raw, name, default_value)
    return max(1, default_value)


def _apply_resource_budget(
    *,
    resource_fraction: Optional[float] = None,
    compute_workers: Optional[int],
    load_workers: Optional[int],
    query_workers: Optional[int],
) -> Tuple[int, int, int]:
    """按显式参数 / 环境变量 / CPU 半数给出并发；resource_fraction 已废弃忽略。"""
    del resource_fraction  # 兼容旧调用签名
    cpu_half = _cpu_default_workers()
    compute = (
        max(1, int(compute_workers))
        if compute_workers is not None
        else _resolve_worker_count("ZSTOCK_PRECOMPUTE_WORKERS", cpu_half, name="workers")
    )
    load_default = max(2, min(8, max(1, compute // 2)))
    load = (
        max(1, int(load_workers))
        if load_workers is not None
        else _resolve_worker_count(
            "ZSTOCK_PRECOMPUTE_LOAD_WORKERS", load_default, name="load-workers"
        )
    )
    query_default = max(4, min(12, cpu_half))
    query = (
        max(1, int(query_workers))
        if query_workers is not None
        else _resolve_worker_count(
            "ZSTOCK_PRECOMPUTE_QUERY_WORKERS",
            query_default,
            name="query-workers",
        )
    )
    return compute, load, query


def _sort_ohlcv_frame(code: str, df: pd.DataFrame) -> Tuple[str, pd.DataFrame]:
    if df is None or df.empty:
        return code, df
    if "trade_date" not in df.columns:
        return code, df
    df = ensure_ohlcv_sorted(df)
    df = df.copy()
    df["trade_date"] = df["trade_date"].astype(str)
    return code, df


def _sort_ohlcv_item(item: Tuple[str, pd.DataFrame]) -> Tuple[str, pd.DataFrame]:
    code, df = item
    return _sort_ohlcv_frame(code, df)


def _compute_sliced_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """进程池 worker（旧路径，payload 自带切片数据）：接收当日切片，绕过 GIL 真正多核计算。

    lookback 变长（400 天）后每日切片本身就很大，每次都 pickle 一份切片给 worker
    会让子进程反复反序列化大对象、容易撞上 BrokenProcessPool。新代码走
    _compute_day_from_shared_preload（worker 常驻一份 preload，只传 trade_date），
    这个函数保留给没有预加载常驻时的调用方（如有）。
    """
    return compute_day_factor_raws(
        **payload["data"],
        assume_sorted=True,
        compute_sectors=payload["compute_sectors"],
        compute_universe=payload["compute_universe"],
        quiet=True,
        fund_provider=payload.get("fund_provider"),
    )


# 子进程常驻的预加载数据：由 _init_worker_preload 在每个 worker 进程启动时设置一次，
# 之后同一 worker 处理的每个交易日都直接复用，不再重复 pickle 传输。
_WORKER_PRELOAD: Optional[Dict[str, Any]] = None
_WORKER_LOOKBACK_DAYS: int = 400


def _init_worker_preload(preload: Dict[str, Any], lookback_days: int) -> None:
    """ProcessPoolExecutor(initializer=...) 回调：每个子进程启动时跑一次。

    preload 在进程 spawn 时作为 initargs 传入，和普通 payload 一样要走一次 pickle，
    但只传一次（worker 存活期间复用），不是每天都传，这才是省掉重复序列化的关键。
    """
    global _WORKER_PRELOAD, _WORKER_LOOKBACK_DAYS
    _WORKER_PRELOAD = preload
    _WORKER_LOOKBACK_DAYS = lookback_days


def _fund_provider_for_trade_date(
    preload: Dict[str, Any], trade_date: str
) -> Optional[Dict[str, Any]]:
    """区间预计算：从预载 fundamental_cache 取当日；与逐日 get_fundamental_asof 等价。"""
    from zstock.common.utils.common_utils import normalize_date

    cache = preload.get("fundamental_cache")
    if isinstance(cache, dict) and cache:
        return cache.get(normalize_date(trade_date))
    fp = preload.get("fund_provider")
    return fp if isinstance(fp, dict) else None


_SLICE_OHLCV_PARALLEL_MIN = 400
_SLICE_OHLCV_CHUNK = 256


def _slice_ohlcv_one(
    code: str,
    df: pd.DataFrame,
    dates: List[str],
    start: str,
    td: str,
) -> Tuple[str, Optional[pd.DataFrame]]:
    if df is None or df.empty or not dates:
        return code, None
    left = bisect_left(dates, start)
    right = bisect_right(dates, td)
    if right <= left:
        return code, None
    return code, df.iloc[left:right]


def _slice_ohlcv_dict(
    stock_ohlcv_full: Dict[str, pd.DataFrame],
    ohlcv_dates_index: Dict[str, List[str]],
    codes: List[str],
    start: str,
    td: str,
    *,
    parallel: bool = False,
    max_workers: int = 4,
) -> Dict[str, pd.DataFrame]:
    stock_ohlcv: Dict[str, pd.DataFrame] = {}
    if not codes:
        return stock_ohlcv
    use_parallel = parallel and len(codes) >= _SLICE_OHLCV_PARALLEL_MIN
    if not use_parallel:
        for code in codes:
            df = stock_ohlcv_full.get(code)
            dates = ohlcv_dates_index.get(code, [])
            _, part = _slice_ohlcv_one(code, df, dates, start, td)
            if part is not None:
                stock_ohlcv[code] = part
        return stock_ohlcv
    chunks = [
        codes[i : i + _SLICE_OHLCV_CHUNK]
        for i in range(0, len(codes), _SLICE_OHLCV_CHUNK)
    ]
    workers = max(1, min(max_workers, len(chunks)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="zstock_slice") as pool:
        for chunk in chunks:
            for code, part in pool.map(
                lambda c: _slice_ohlcv_one(
                    c,
                    stock_ohlcv_full.get(c),
                    ohlcv_dates_index.get(c, []),
                    start,
                    td,
                ),
                chunk,
            ):
                if part is not None:
                    stock_ohlcv[code] = part
    return stock_ohlcv


def _compute_day_from_shared_preload(
    trade_date: str,
    fund_provider: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """进程池 worker：用常驻的 _WORKER_PRELOAD 现场切片。"""
    if _WORKER_PRELOAD is None:
        raise RuntimeError("worker 未初始化 preload，_init_worker_preload 未被调用")
    if fund_provider is None:
        fund_provider = _fund_provider_for_trade_date(_WORKER_PRELOAD, trade_date)
    data = FactorPrecomputeService.slice_preloaded_data(
        _WORKER_PRELOAD, trade_date, _WORKER_LOOKBACK_DAYS
    )
    return compute_day_factor_raws(
        **data,
        assume_sorted=True,
        compute_sectors=_WORKER_PRELOAD["compute_sectors"],
        compute_universe=_WORKER_PRELOAD["compute_universe"],
        quiet=True,
        fund_provider=fund_provider,
    )


def _compute_day_sync(
    preload: Dict[str, Any],
    trade_date: str,
    lookback_days: int,
    *,
    quiet: bool = True,
) -> Dict[str, Any]:
    data = FactorPrecomputeService.slice_preloaded_data(
        preload, trade_date, lookback_days
    )
    return compute_day_factor_raws(
        **data,
        assume_sorted=True,
        compute_sectors=preload["compute_sectors"],
        compute_universe=preload["compute_universe"],
        quiet=quiet,
        fund_provider=preload.get("fund_provider"),
    )


def _compute_day_sync_for_thread(
    preload: Dict[str, Any],
    trade_date: str,
    lookback_days: int,
    fund_provider: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """线程池降级路径：preload 是闭包/参数直接引用主进程内存，不走 pickle。

    与 _compute_day_sync 的区别只是 fund_provider 作为独立参数传入（区间模式下
    每天单独查询，不像单日模式那样塞进 preload 字典里）。
    """
    data = FactorPrecomputeService.slice_preloaded_data(
        preload, trade_date, lookback_days
    )
    return compute_day_factor_raws(
        **data,
        assume_sorted=True,
        compute_sectors=preload["compute_sectors"],
        compute_universe=preload["compute_universe"],
        quiet=True,
        fund_provider=fund_provider,
    )


@contextlib.contextmanager
def _error_handler(context: str, critical: bool = False):
    """统一异常处理上下文管理器"""
    try:
        yield
    except Exception as e:
        if critical:
            logger.error(f"[CRITICAL] {context}: {type(e).__name__}: {e}", exc_info=True)
            raise
        else:
            logger.warning(f"[WARNING] {context}: {type(e).__name__}: {e}", exc_info=True)


def _primary_sector_by_code(
    sector_stocks: Dict[str, List[str]],
    universe: Set[str],
) -> Dict[str, str]:
    """个股 → 主板块（首次命中的 membership）；仅作 M4 文档标注，不作过滤。"""
    out: Dict[str, str] = {}
    for sector_code, codes in (sector_stocks or {}).items():
        for code in codes or []:
            if code in universe and code not in out:
                out[code] = sector_code
    return out


def compute_day_factor_raws(
    trade_date: str,
    all_stocks: List[str],
    stock_infos: Dict[str, Dict],
    stock_ohlcv: Dict[str, pd.DataFrame],
    stock_flow_recent: Dict[str, List[Dict]],
    sectors: List[Dict],
    sector_stocks: Dict[str, List[str]],
    index_ohlcv: Dict[str, pd.DataFrame],
    index_name: str = "沪深 300",
    *,
    stock_lhb_recent: Optional[Dict[str, List[Dict]]] = None,
    assume_sorted: bool = False,
    compute_sectors: Optional[List[Dict]] = None,
    compute_universe: Optional[Set[str]] = None,
    sector_ohlcv: Optional[Dict[str, pd.DataFrame]] = None,
    quiet: bool = False,
    fund_provider: Optional[Any] = None,
) -> Dict[str, Any]:
    """同一交易日对各层独立算 raw，仅打包结果；层间无过滤、无漏斗。

    - M1：指数全量算子
    - M2：全部板块按定义计算（eligible 仅限有行情的个股宇宙）
    - M3：全部板块成分 + 无板块归属个股，按定义计算
    - M4：同一股票宇宙独立计算（不吃 M3 输出、不做 topK）

    策略层的 M2→M3→M4 过滤见 ``signal_funnel``，与本函数无关。
    """
    log = logger.debug if quiet else logger.info
    log(f"全市场因子 raw（层独立）: trade_date={trade_date}")

    if not assume_sorted:
        stock_ohlcv = {
            c: ensure_ohlcv_sorted(df) for c, df in (stock_ohlcv or {}).items()
        }
        index_ohlcv = {
            c: ensure_ohlcv_sorted(df) for c, df in (index_ohlcv or {}).items()
        }
        assume_sorted = True

    if compute_sectors is None:
        compute_sectors = list(sectors or [])
    if compute_universe is None:
        compute_universe = {
            c for c in (all_stocks or []) if _is_stock_code(c)
        }
        compute_universe.update(
            c for c in (stock_ohlcv or {}) if _is_stock_code(c)
        )

    log(f"股票宇宙: {len(compute_universe)} 只（各层共用输入，互不裁剪）")

    # ----- M1：与个股/板块结果无关 -----
    from zstock.common.utils.common_utils import get_index_code_from_ohlcv_dict

    idx_df = list(index_ohlcv.values())[0] if index_ohlcv else None
    index_code = get_index_code_from_ohlcv_dict(index_ohlcv)
    market_raw = MarketFactors.compute_market_raw(
        idx_df, index_name=index_name, trade_date=trade_date
    )
    log(f"M1 完成: trend_gap={market_raw.get('trend_gap', market_raw.get('reason'))}")

    # ----- M2：板块定义全量 -----
    if sector_ohlcv is not None:
        market_sector_ohlcv = sector_ohlcv
    else:
        market_sector_ohlcv, _ = SectorFactors.aggregate_sector_ohlcv(
            sector_stocks,
            stock_ohlcv,
            stock_flow_recent or {},
        )

    sector_raw = SectorFactors.calculate_all_sector_factors_raw(
        compute_sectors,
        sector_stocks,
        stock_ohlcv,
        stock_flow_recent,
        sector_ohlcv=sector_ohlcv,
        market_sector_ohlcv=market_sector_ohlcv,
        trade_date=trade_date,
        eligible_codes=compute_universe,
    )
    log(f"M2 完成: {len(sector_raw.get('f21_rps', {}))} 个板块")

    # ----- M3：按板块成分独立算（不读 M2 得分）-----
    sector_jobs: List[Tuple[str, List[str]]] = []
    covered: Set[str] = set()
    for sector in compute_sectors:
        sector_code = sector.get("sector_code")
        if not sector_code:
            continue
        members = [
            s
            for s in sector_stocks.get(sector_code, [])
            if s in compute_universe
        ]
        if members:
            sector_jobs.append((sector_code, members))
            covered.update(members)

    leftover = [
        c
        for c in sorted(compute_universe)
        if c not in covered and c in (stock_ohlcv or {})
    ]
    if leftover:
        sector_jobs.append((_UNASSIGNED_SECTOR, leftover))
        log(f"M3 无板块归属: {len(leftover)} 只")

    dragon_raw_by_sector = DragonFactors.calculate_all_dragon_factors_raw(
        sector_jobs,
        stock_ohlcv,
        assume_sorted=True,
        trade_date=trade_date,
        fund_provider=fund_provider,
        sector_ohlcv_map=market_sector_ohlcv,
    )
    log(
        f"M3 完成: {len(dragon_raw_by_sector)} 个板块, "
        f"{sum(len(v) for v in dragon_raw_by_sector.values())} 条"
    )

    # ----- M4：同一股票宇宙独立算（不读 M3 输出）-----
    sector_of = _primary_sector_by_code(sector_stocks, compute_universe)
    force_inputs: List[Dict] = []
    for code in sorted(compute_universe):
        if code not in (stock_ohlcv or {}):
            continue
        force_inputs.append(
            {
                "code": code,
                "sector_code": sector_of.get(code, _UNASSIGNED_SECTOR),
            }
        )

    force_raw = ForceFactors.apply_cooperative_force_raw(
        force_inputs,
        stock_flow_recent=stock_flow_recent,
        stock_ohlcv=stock_ohlcv,
        stock_lhb_recent=stock_lhb_recent or {},
        assume_sorted=assume_sorted,
        trade_date=trade_date,
    )
    log(f"M4 完成: {len(force_raw)} 只（独立宇宙，非 M3 过滤）")

    stock_last_close: Dict[str, float] = {}
    for code, df in stock_ohlcv.items():
        if df is None or len(df) == 0:
            continue
        try:
            last_close = float(df["close"].iloc[-1])
            if np.isfinite(last_close) and last_close > 0:
                stock_last_close[code] = last_close
        except (IndexError, TypeError, ValueError):
            pass

    return {
        "trade_date": trade_date,
        "market_raw": market_raw,
        "index_code": index_code,
        "index_name": index_name,
        "sector_raw": sector_raw,
        "compute_sectors": compute_sectors,
        "dragon_raw_by_sector": dragon_raw_by_sector,
        "force_raw": force_raw,
        "stock_infos": stock_infos,
        "stock_last_close": stock_last_close,
    }


class FactorPrecomputeService:
    """因子预计算：全市场原始值入库（仅供本脚本使用）。"""

    def __init__(
        self,
        load_fundamentals: bool = True,
        *,
        compute_workers: Optional[int] = None,
        load_workers: Optional[int] = None,
        query_workers: Optional[int] = None,
        resource_fraction: Optional[float] = None,
    ) -> None:
        from zstock.data_management.query_service import get_data_query_service

        self.query_service = get_data_query_service()
        (
            self.compute_workers,
            self.load_workers,
            self.query_workers,
        ) = _apply_resource_budget(
            resource_fraction=resource_fraction,
            compute_workers=compute_workers,
            load_workers=load_workers,
            query_workers=query_workers,
        )
        self._load_fundamentals = load_fundamentals
        self.fund_provider: Optional[Any] = None
        logger.info(
            "FactorPrecomputeService 初始化完成 "
            f"(CPU={os.cpu_count() or 0}核, "
            f"compute={self.compute_workers}, load={self.load_workers}, "
            f"query={self.query_workers})"
        )

    async def _fundamental_for_date(
        self, trade_date: str
    ) -> Optional[Dict[str, Dict[str, float]]]:
        """按公告日从 query_service 取当日基本面，不在进程内缓存。"""
        if not self._load_fundamentals:
            return None
        try:
            data = await self.query_service.get_fundamental_asof(trade_date)
            return data or None
        except Exception as e:
            logger.warning("基本面查询失败，f39/f40 将为空: %s", e)
            return None

    async def _build_fundamental_cache(
        self, trade_dates: List[str]
    ) -> Dict[str, Dict[str, Dict[str, float]]]:
        """区间一次拉基本面，按交易日增量切片，结果与逐日 get_fundamental_asof 一致。"""
        from zstock.common.utils.common_utils import normalize_date
        from zstock.data_management.query_service import (
            COL_FUNDAMENTAL_HOLDER,
            COL_FUNDAMENTAL_PERSHARE,
            DataQueryService,
        )

        if not self._load_fundamentals or not trade_dates:
            return {}
        asof = normalize_date(max(trade_dates))
        try:
            pershare, holder = await asyncio.gather(
                self.query_service.query(
                    COL_FUNDAMENTAL_PERSHARE,
                    {"ann_date": {"$lte": asof}, "bps": {"$ne": None}},
                    projection={"_id": 0, "code": 1, "ann_date": 1, "bps": 1},
                    sort=[("ann_date", 1)],
                ),
                self.query_service.query(
                    COL_FUNDAMENTAL_HOLDER,
                    {"ann_date": {"$lte": asof}},
                    projection={
                        "_id": 0,
                        "code": 1,
                        "ann_date": 1,
                        "end_date": 1,
                        "shareholder": 1,
                    },
                    sort=[("end_date", 1)],
                ),
            )
        except Exception as e:
            logger.warning("基本面区间预载失败，回退逐日查询: %s", e)
            return {}
        pershare = pershare or []
        holder = holder or []
        ps_ann = [normalize_date(str(d.get("ann_date", ""))) for d in pershare]
        hd_ann = [normalize_date(str(d.get("ann_date", ""))) for d in holder]
        cache: Dict[str, Dict[str, Dict[str, float]]] = {}
        for td in trade_dates:
            tdn = normalize_date(td)
            cut_ps = bisect_right(ps_ann, tdn)
            cut_hd = bisect_right(hd_ann, tdn)
            cache[tdn] = DataQueryService._fundamental_asof_map(
                pershare[:cut_ps], holder[:cut_hd]
            )
        logger.info(
            "基本面区间缓存: %d 个交易日, pershare=%d holder=%d",
            len(cache),
            len(pershare),
            len(holder),
        )
        return cache

    async def precompute_single_date(
        self,
        trade_date: str,
        lookback_days: int = 120,
    ) -> Dict[str, int]:
        from zstock.common.utils.common_utils import normalize_date

        td = normalize_date(trade_date)
        logger.info(f"预计算 {td}")
        t0 = perf_counter()
        preload = await self._preload_range_data(td, td, lookback_days)
        preload["fund_provider"] = await self._fundamental_for_date(td)
        t1 = perf_counter()
        raw_result = _compute_day_sync(preload, td, lookback_days, quiet=False)
        t2 = perf_counter()
        stock_infos = preload.get("stock_infos", {})
        counts = await self._store_all(td, raw_result, stock_infos)
        t3 = perf_counter()
        logger.info(
            f"{td} 完成: {counts} | "
            f"preload={t1 - t0:.2f}s compute={t2 - t1:.2f}s store={t3 - t2:.2f}s"
        )
        return counts


    async def precompute_date_range(
        self,
        start_date: str,
        end_date: str,
        lookback_days: int = 120,
    ) -> Dict[str, int]:
        t_range0 = perf_counter()
        logger.info("读取 OHLCV 交易日...")
        trade_dates = await self._gen_trade_dates(start_date, end_date)
        if not trade_dates:
            raise ValueError(f"{start_date} ~ {end_date} 无可用交易日")

        preload = await self._preload_range_data(start_date, end_date, lookback_days)
        t_fund = perf_counter()
        fund_cache = await self._build_fundamental_cache(trade_dates)
        if fund_cache:
            preload["fundamental_cache"] = fund_cache
        logger.info("基本面缓存: %.2fs", perf_counter() - t_fund)

        total = {"market": 0, "sector": 0, "dragon": 0, "force": 0}
        success = 0
        failed_dates: List[str] = []
        # 子进程 pickle 过大时由下面的 BrokenProcessPool 降到 1 进程，再不行改线程池。
        want_workers = max(1, int(self.compute_workers))
        proc_workers = want_workers
        mode = "process"
        pool_workers = proc_workers
        logger.info(
            "并行预计算 %d 个交易日 (mode=%s workers=%d, load=%d, query=%d)",
            len(trade_dates),
            mode,
            pool_workers,
            self.load_workers,
            self.query_workers,
        )

        loop = asyncio.get_running_loop()
        # preload 只在 worker 启动时传一次（initializer/initargs），不是每天重新 pickle
        # 一份切片——lookback 变长（400 天）后每日切片本身很大，之前每天都传一份切片给
        # worker 会撞上 BrokenProcessPool，这里改成常驻复用。
        executor: Any = ProcessPoolExecutor(
            max_workers=pool_workers,
            initializer=_init_worker_preload,
            initargs=(preload, lookback_days),
        )
        exec_lock = asyncio.Lock()
        broken_count = 0
        sem = asyncio.Semaphore(pool_workers)

        def _shutdown_executor(ex: Any) -> None:
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                ex.shutdown(wait=False)
            except Exception:
                pass

        def _new_process_pool(workers: int) -> Any:
            return ProcessPoolExecutor(
                max_workers=workers,
                initializer=_init_worker_preload,
                initargs=(preload, lookback_days),
            )

        async def _run_compute(
            trade_date: str, fund_provider: Optional[Dict[str, Any]] = None
        ) -> Dict[str, Any]:
            nonlocal executor, mode, pool_workers, broken_count, sem
            if fund_provider is None:
                fund_provider = _fund_provider_for_trade_date(preload, trade_date)
            last_err: Optional[BaseException] = None
            for attempt in range(4):
                try:
                    if mode == "process":
                        return await loop.run_in_executor(
                            executor,
                            _compute_day_from_shared_preload,
                            trade_date,
                            fund_provider,
                        )
                    # 线程池降级：线程共享主进程内存，preload 直接闭包引用，不走
                    # _WORKER_PRELOAD 全局（那个只给独立子进程用）。
                    return await loop.run_in_executor(
                        executor,
                        _compute_day_sync_for_thread,
                        preload,
                        trade_date,
                        lookback_days,
                        fund_provider,
                    )
                except BrokenProcessPool as e:
                    last_err = e
                    async with exec_lock:
                        broken_count += 1
                        logger.warning(
                            "ProcessPool 崩溃 (attempt=%d broken=%d)，重建或降级",
                            attempt + 1,
                            broken_count,
                        )
                        _shutdown_executor(executor)
                        if broken_count >= 2 or attempt >= 1:
                            mode = "thread"
                            pool_workers = min(4, max(2, want_workers))
                            executor = ThreadPoolExecutor(max_workers=pool_workers)
                            sem = asyncio.Semaphore(pool_workers)
                            logger.warning(
                                "降级 ThreadPoolExecutor(workers=%d)", pool_workers
                            )
                        else:
                            pool_workers = 1
                            executor = _new_process_pool(1)
                            sem = asyncio.Semaphore(1)
                            logger.warning("重建 ProcessPoolExecutor(workers=1)")
                except Exception:
                    raise
            assert last_err is not None
            raise last_err

        async def _process_day(
            td: str,
        ) -> Tuple[str, Optional[Dict[str, int]], Optional[BaseException]]:
            async with sem:
                try:
                    t0 = perf_counter()
                    fund_daily: Optional[Dict[str, Any]] = None
                    if not preload.get("fundamental_cache"):
                        fund_daily = await self._fundamental_for_date(td)
                    raw_result = await _run_compute(td, fund_daily)
                    t1 = perf_counter()
                    counts = await self._store_all(
                        td,
                        raw_result,
                        preload["stock_infos"],
                    )
                    t2 = perf_counter()
                    logger.info(
                        f"{td} 完成: {counts} | "
                        f"compute={t1 - t0:.2f}s store={t2 - t1:.2f}s mode={mode}"
                    )
                    return td, counts, None
                except Exception as e:
                    logger.warning(
                        f"[WARNING] precompute {td}: {type(e).__name__}: {e}",
                        exc_info=True,
                    )
                    return td, None, e

        results: List[Tuple[str, Optional[Dict[str, int]], Optional[BaseException]]] = []
        # 按批提交，避免一次挂上全部日期后进程池一崩全军覆没。
        #
        # 2026-12-11 新增 _abort_checkpoint：之前这个循环完全不检查
        # 任务上下文的 abort_requested——一个大区间（比如
        # overnight_backtest 跑全年 228 个交易日）一旦提交，用户点"终止"后
        # 看到"终止中，等待当前批次结束后停止（非强杀）"，但其实没有任何
        # 代码会在批次结束后真的停下来，会一直跑到全部 228 天算完才返回，
        # 实测可能是几十分钟。这里在每批提交前检查一次——和 sync_ohlcv.py /
        # sync_capital_flow.py / sync_lhb.py 同一个"批次间隙检查"的established
        # 模式（_abort_checkpoint 延迟 import，CLI 直接跑脚本、没有 web 进程
        # 时 ImportError 直接放行，不影响离线用法）。
        def _abort_checkpoint() -> None:
            try:
                from zstock.common.job_context import check_job_aborted

                check_job_aborted()
            except ImportError:
                return

        try:
            i = 0
            while i < len(trade_dates):
                _abort_checkpoint()
                step = max(pool_workers * 2, 4)
                batch = trade_dates[i : i + step]
                i += len(batch)
                batch_results = await asyncio.gather(
                    *[_process_day(td) for td in batch]
                )
                results.extend(batch_results)
        finally:
            _shutdown_executor(executor)

        for _td, counts, err in results:
            if err is not None or counts is None:
                failed_dates.append(_td)
                continue
            success += 1
            for k in total:
                total[k] += counts.get(k, 0)

        # 失败日用线程池串行补算，避免 overnight 带着空洞因子继续跑。
        if failed_dates:
            logger.warning(
                "预计算首轮失败 %d 日，线程池补算: %s",
                len(failed_dates),
                ",".join(failed_dates[:12]) + ("..." if len(failed_dates) > 12 else ""),
            )
            retry_pool = ThreadPoolExecutor(max_workers=min(4, max(2, want_workers)))
            still_failed: List[str] = []
            try:
                for td in failed_dates:
                    _abort_checkpoint()
                    try:
                        t0 = perf_counter()
                        fund_provider = _fund_provider_for_trade_date(preload, td)
                        if fund_provider is None and not preload.get("fundamental_cache"):
                            fund_provider = await self._fundamental_for_date(td)
                        raw_result = await loop.run_in_executor(
                            retry_pool,
                            _compute_day_sync_for_thread,
                            preload,
                            td,
                            lookback_days,
                            fund_provider,
                        )
                        counts = await self._store_all(
                            td, raw_result, preload["stock_infos"]
                        )
                        success += 1
                        for k in total:
                            total[k] += counts.get(k, 0)
                        logger.info(
                            "%s 补算完成: %s | %.2fs",
                            td,
                            counts,
                            perf_counter() - t0,
                        )
                    except Exception as e:
                        still_failed.append(td)
                        logger.error("预计算补算仍失败 %s: %s", td, e, exc_info=True)
            finally:
                _shutdown_executor(retry_pool)
            failed_dates = still_failed

        failed = len(failed_dates)
        logger.info(
            f"预计算完成: 成功={success}, 失败={failed}, "
            f"总条数 market={total['market']} sector={total['sector']} "
            f"dragon={total['dragon']} force={total['force']} | "
            f"total={perf_counter() - t_range0:.2f}s"
        )
        if failed_dates:
            raise RuntimeError(
                f"预计算失败 {failed}/{len(trade_dates)} 日: "
                + ",".join(failed_dates[:20])
                + ("..." if failed > 20 else "")
            )
        return total

    async def _resolve_stock_universe(
        self,
        window_start: str,
        end: str,
    ) -> Tuple[List[str], Dict[str, Dict]]:
        """OHLCV 日线全部个股 ∪ stock_info，排除指数代码。"""
        from zstock.data_management.query_service import COL_OHLCV

        all_stock_docs, _ = await self.query_service.get_all_stocks()
        stock_infos: Dict[str, Dict] = {
            d["code"]: {
                "code": d["code"],
                "name": d.get("name", ""),
                "is_st": d.get("is_st", False),
                "is_mainboard": d.get("is_mainboard", False),
            }
            for d in all_stock_docs
            if d.get("code") and _is_stock_code(d["code"])
        }

        ohlcv_codes: List[Any] = []
        try:
            ohlcv_codes = await self.query_service.db[COL_OHLCV].distinct(
                "code",
                {
                    "period": "D",
                    "trade_date": {"$gte": window_start, "$lte": end},
                },
            )
        except Exception as e:
            logger.warning("OHLCV distinct codes 失败，回退 stock_info: %s", e)

        seen: Set[str] = set()
        all_stocks: List[str] = []
        for raw in list(ohlcv_codes or []) + list(stock_infos):
            if not _is_stock_code(raw):
                continue
            code = normalize_code(str(raw))
            if not code or code in seen:
                continue
            seen.add(code)
            all_stocks.append(code)
            if code not in stock_infos:
                stock_infos[code] = {
                    "code": code,
                    "name": "",
                    "is_st": False,
                    "is_mainboard": False,
                }
        all_stocks.sort()
        logger.info(
            f"股票宇宙: ohlcv_codes={len(ohlcv_codes or [])} "
            f"stock_info={len(all_stock_docs)} universe={len(all_stocks)}"
        )
        return all_stocks, stock_infos

    async def _preload_range_data(
        self,
        start_date: str,
        end_date: str,
        lookback_days: int,
    ) -> Dict[str, Any]:
        from zstock.common.utils.common_utils import normalize_date

        start = normalize_date(start_date)
        end = normalize_date(end_date)
        # 个股/板块窗口至少 400 个日历日：指数 120 日均线、f41 板块拥挤度 252 日滚动分位数
        # 都需要这个长度，否则早期样本不足只能恒为 NaN（2026-12 起统一延长，之前是 120）。
        window_start = (
            datetime.strptime(start, "%Y-%m-%d")
            - timedelta(days=max(int(lookback_days), 400))
        ).strftime("%Y-%m-%d")
        index_window_start = window_start

        t0 = perf_counter()
        all_stocks, stock_infos = await self._resolve_stock_universe(
            window_start, end
        )
        all_stock_set = set(all_stocks)

        sector_list, _ = await self.query_service.get_sector_list()
        sector_list = sector_list or []
        sector_stocks_map: Dict[str, List[str]] = {}
        for sector in sector_list:
            sector_code = sector.get("sector_code")
            if not sector_code:
                continue
            stocks = [s for s in sector.get("stocks", []) if _is_stock_code(s)]
            sector_stocks_map[sector_code] = stocks
            for code in stocks:
                if code in all_stock_set:
                    continue
                all_stock_set.add(code)
                all_stocks.append(code)
                if code not in stock_infos:
                    stock_infos[code] = {
                        "code": code,
                        "name": "",
                        "is_st": False,
                        "is_mainboard": False,
                    }

        flow_days = max(15, lookback_days // 4)
        # 只加载资金流中实际使用的字段，减少内存占用 ~70%
        flow_projection = {
            "_id": 0, "code": 1, "trade_date": 1,
            "main_net": 1, "m_net": 1, "s_net": 1, "xl_net": 1,
            "turnover": 1,
            "xl_buy_amount": 1, "l_buy_amount": 1,
            "xl_sell_amount": 1, "l_sell_amount": 1,
        }

        # 分批顺序加载 MongoDB（小批次 × 日期窗口），全量合并到内存
        BATCH_SIZE = 120
        OHLCV_CODE_BATCH = 50
        DATE_CHUNK_DAYS = 90

        async def _load_batch(batch_codes: List[str]):
            qc = self.query_workers
            ohlcv, flow = await asyncio.gather(
                self.query_service.get_ohlcv_batch(
                    batch_codes,
                    window_start,
                    end,
                    batch_size=OHLCV_CODE_BATCH,
                    date_chunk_days=DATE_CHUNK_DAYS,
                    query_concurrency=qc,
                ),
                self.query_service.get_capital_flow_range(
                    batch_codes,
                    window_start,
                    end,
                    projection=flow_projection,
                    batch_size=OHLCV_CODE_BATCH,
                    date_chunk_days=DATE_CHUNK_DAYS,
                    query_concurrency=qc,
                ),
            )
            return ohlcv, flow

        batches = [
            all_stocks[i : i + BATCH_SIZE]
            for i in range(0, len(all_stocks), BATCH_SIZE)
        ]
        load_workers = self.load_workers
        load_sem = asyncio.Semaphore(load_workers)
        logger.info(
            f"分 {len(batches)} 批并发加载 OHLCV + 资金流 "
            f"(每批 {BATCH_SIZE} 只, 批并发 {load_workers}, 子查询并发 {self.query_workers}, "
            f"子查询 {OHLCV_CODE_BATCH} 只 × {DATE_CHUNK_DAYS} 天窗口)..."
        )
        stock_ohlcv_full: Dict[str, pd.DataFrame] = {}
        stock_flow_full: Dict[str, List[Dict]] = {}

        async def _load_one(bi: int, batch_codes: List[str]):
            async with load_sem:
                logger.info(
                    f"  加载批次 [{bi}/{len(batches)}] {len(batch_codes)} 只..."
                )
                return await _load_batch(batch_codes)

        batch_results = await asyncio.gather(
            *[_load_one(bi, bc) for bi, bc in enumerate(batches, 1)]
        )
        for ohlcv, flow in batch_results:
            stock_ohlcv_full.update(ohlcv)
            stock_flow_full.update(flow)

        # 指数数据单独查
        index_ohlcv_full = await self.query_service.get_ohlcv_batch(
            ["399300"],
            index_window_start,
            end,
            batch_size=1,
            date_chunk_days=DATE_CHUNK_DAYS,
            query_concurrency=self.query_workers,
        )

        # 多线程排序，后续每日 assume_sorted=True
        from zstock.common.utils.common_utils import ensure_ohlcv_sorted

        t_sort = perf_counter()
        sort_workers = min(self.compute_workers, max(1, len(stock_ohlcv_full)))
        with ThreadPoolExecutor(
            max_workers=sort_workers,
            thread_name_prefix="zstock_sort",
        ) as sort_pool:
            for code, df in sort_pool.map(
                _sort_ohlcv_item,
                list(stock_ohlcv_full.items()),
            ):
                stock_ohlcv_full[code] = df
            for code, df in sort_pool.map(
                _sort_ohlcv_item,
                list(index_ohlcv_full.items()),
            ):
                index_ohlcv_full[code] = df
        logger.info(f"OHLCV 预排序完成: {perf_counter() - t_sort:.2f}s")

        compute_sectors = list(sector_list)
        compute_universe = set(all_stocks)
        compute_universe.update(
            c for c in stock_ohlcv_full if _is_stock_code(c)
        )

        from collections import defaultdict
        from zstock.data_management.query_service import COL_LHB

        stock_lhb_full: Dict[str, List[Dict]] = defaultdict(list)
        try:
            lhb_codes = sorted(compute_universe)
            lhb_docs: List[Dict] = []
            lhb_batch = 400
            for i in range(0, len(lhb_codes), lhb_batch):
                batch = lhb_codes[i : i + lhb_batch]
                part = await self.query_service.query(
                    COL_LHB,
                    {
                        "code": {"$in": batch},
                        "trade_date": {"$gte": window_start, "$lte": end},
                    },
                    projection={"_id": 0},
                )
                if part:
                    lhb_docs.extend(part)
            for doc in lhb_docs or []:
                code = doc.get("code")
                if code:
                    stock_lhb_full[code].append(doc)
            for code in stock_lhb_full:
                stock_lhb_full[code].sort(
                    key=lambda d: str(d.get("trade_date", ""))
                )
            logger.info(
                f"龙虎榜预加载: {len(lhb_docs or [])} 条, "
                f"{len(stock_lhb_full)} 只股票"
            )
        except Exception as e:
            logger.warning(
                "龙虎榜预加载失败（longhu_board_bonus 将为 0）: %s", e
            )

        flow_dates_index = {
            code: [str(d.get("trade_date", "")) for d in rows]
            for code, rows in stock_flow_full.items()
        }
        lhb_dates_index = {
            code: [str(d.get("trade_date", "")) for d in rows]
            for code, rows in stock_lhb_full.items()
        }
        ohlcv_dates_index = {
            code: df["trade_date"].tolist()
            for code, df in stock_ohlcv_full.items()
            if df is not None and not df.empty and "trade_date" in df.columns
        }
        index_dates_index = {
            code: df["trade_date"].tolist()
            for code, df in index_ohlcv_full.items()
            if df is not None and not df.empty and "trade_date" in df.columns
        }
        # 区间内板块 OHLCV 只聚合一次，每日切片复用（M2 最大耗时点）
        from zstock.factor_management.factors_sector import SectorFactors

        t_sec = perf_counter()
        need_sector_codes = {
            s.get("sector_code") for s in compute_sectors if s.get("sector_code")
        }
        sector_stocks_use = {
            k: v for k, v in sector_stocks_map.items() if k in need_sector_codes
        }
        sector_ohlcv_full, _ = SectorFactors.aggregate_sector_ohlcv(
            sector_stocks_use,
            stock_ohlcv_full,
            {},
        )
        for code, df in sector_ohlcv_full.items():
            if df is None or df.empty or "trade_date" not in df.columns:
                continue
            # 与个股切片一致：用字符串日期做 bisect
            df = df.copy()
            df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce").dt.strftime(
                "%Y-%m-%d"
            )
            sector_ohlcv_full[code] = df
        sector_dates_index = {
            code: df["trade_date"].tolist()
            for code, df in sector_ohlcv_full.items()
            if df is not None and not df.empty
        }
        logger.info(
            f"板块 OHLCV 预聚合完成: {len(sector_ohlcv_full)} 个, "
            f"{perf_counter() - t_sec:.2f}s"
        )

        slice_stock_codes = sorted(
            c for c in compute_universe if c in stock_ohlcv_full
        )
        logger.info(
            f"区间预加载完成: stocks={len(all_stocks)} ohlcv={len(stock_ohlcv_full)} "
            f"sectors={len(compute_sectors)} flow={len(stock_flow_full)} "
            f"universe={len(compute_universe)} slice_codes={len(slice_stock_codes)} "
            f"window={window_start}~{end} cost={perf_counter() - t0:.2f}s"
        )
        return {
            "all_stocks": all_stocks,
            "slice_stock_codes": slice_stock_codes,
            "stock_infos": stock_infos,
            "sectors": sector_list,
            "compute_sectors": compute_sectors,
            "compute_universe": compute_universe,
            "sector_stocks": sector_stocks_map,
            "stock_ohlcv_full": stock_ohlcv_full,
            "stock_flow_full": stock_flow_full,
            "stock_lhb_full": dict(stock_lhb_full),
            "flow_dates_index": flow_dates_index,
            "lhb_dates_index": lhb_dates_index,
            "ohlcv_dates_index": ohlcv_dates_index,
            "index_ohlcv_full": index_ohlcv_full,
            "index_dates_index": index_dates_index,
            "sector_ohlcv_full": sector_ohlcv_full,
            "sector_dates_index": sector_dates_index,
            "flow_days": flow_days,
            "index_name": "沪深 300",
            "fund_provider": self.fund_provider,
        }

    @staticmethod
    def slice_preloaded_data(
        preload: Dict[str, Any],
        trade_date: str,
        lookback_days: int,
    ) -> Dict[str, Any]:
        td = trade_date
        start = (
            datetime.strptime(td, "%Y-%m-%d") - timedelta(days=lookback_days)
        ).strftime("%Y-%m-%d")
        flow_days = int(preload["flow_days"])
        slice_codes = preload.get("slice_stock_codes")
        if not slice_codes:
            slice_codes = sorted(preload["stock_ohlcv_full"].keys())
        stock_ohlcv = _slice_ohlcv_dict(
            preload["stock_ohlcv_full"],
            preload["ohlcv_dates_index"],
            list(slice_codes),
            start,
            td,
            parallel=True,
            max_workers=4,
        )

        index_ohlcv: Dict[str, Any] = {}
        index_start = (
            datetime.strptime(td, "%Y-%m-%d") - timedelta(days=max(int(lookback_days), 400))
        ).strftime("%Y-%m-%d")
        for code, df in preload["index_ohlcv_full"].items():
            dates = preload["index_dates_index"].get(code, [])
            if df is None or df.empty or not dates:
                continue
            left = bisect_left(dates, index_start)
            right = bisect_right(dates, td)
            if right > left:
                index_ohlcv[code] = df.iloc[left:right]

        stock_flow_recent: Dict[str, List[Dict]] = {}
        for code, rows in preload["stock_flow_full"].items():
            if not rows:
                continue
            dates = preload["flow_dates_index"].get(code, [])
            if not dates:
                continue
            right = bisect_right(dates, td)
            if right <= 0:
                continue
            tail = rows[max(0, right - flow_days):right]
            if tail:
                stock_flow_recent[code] = tail

        stock_lhb_recent: Dict[str, List[Dict]] = {}
        lhb_days = 10
        for code, rows in preload.get("stock_lhb_full", {}).items():
            if not rows:
                continue
            dates = preload.get("lhb_dates_index", {}).get(code, [])
            if not dates:
                continue
            right = bisect_right(dates, td)
            if right <= 0:
                continue
            tail = rows[max(0, right - lhb_days):right]
            if tail:
                stock_lhb_recent[code] = tail

        # 2026-12-14 修复：这里原来和 stock_ohlcv 用同一个 `start`（裸
        # lookback_days，生产默认 120 日历日≈82 交易日）去切片，但
        # f41_sector_turnover_crowding（factors_sector.py）自称是"252 日
        # 滚动分位数"，`min(window,60)` 一过 60 条就出值——实际喂给它的
        # market_sector_ohlcv 从未真正有过 252 天历史，算出来的一直是"约
        # 82 日分位"，门禁 `f41<0.8` 的统计含义和字段自己的文档不符。
        # _preload_range_data 本身早就按 max(lookback_days,400) 把
        # sector_ohlcv_full（由 stock_ohlcv_full 聚合而来）的原始数据拉够了
        # （见上面 window_start 的注释），问题只在这一步切片时又把它裁回
        # lookback_days——这里改成和 index_ohlcv 同一个保护（
        # max(lookback_days,400)），f41 才能真正拿到接近 252 个交易日的
        # 历史。核实过 market_sector_ohlcv 的其它消费方（f21_rps/
        # f25_volume_slope/f26_volume_growth/f28_consistency，以及 M3 层
        # f42_drawdown_resilience）全部用 `.iloc[-1]`/`.tail(N)`/固定长度
        # rolling 之类的写法只读序列末尾，不受"喂进去的历史比自己需要的
        # 更长"影响，所以放宽这个窗口不会改变除 f41 之外任何因子的计算
        # 结果。
        sector_start = (
            datetime.strptime(td, "%Y-%m-%d") - timedelta(days=max(int(lookback_days), 400))
        ).strftime("%Y-%m-%d")
        sector_ohlcv: Dict[str, Any] = {}
        for code, df in preload.get("sector_ohlcv_full", {}).items():
            dates = preload.get("sector_dates_index", {}).get(code, [])
            if df is None or df.empty or not dates:
                continue
            left = bisect_left(dates, sector_start)
            right = bisect_right(dates, td)
            if right > left:
                sector_ohlcv[code] = df.iloc[left:right]

        return {
            "trade_date": td,
            "all_stocks": preload["all_stocks"],
            "stock_infos": preload["stock_infos"],
            "stock_ohlcv": stock_ohlcv,
            "stock_flow_recent": stock_flow_recent,
            "stock_lhb_recent": stock_lhb_recent,
            "sectors": preload["sectors"],
            "sector_stocks": preload["sector_stocks"],
            "index_ohlcv": index_ohlcv,
            "index_name": preload["index_name"],
            "sector_ohlcv": sector_ohlcv,
        }

    # ─────────────────── 存储 ───────────────────

    async def _store_all(
        self,
        trade_date: str,
        raw_result: Dict[str, Any],
        stock_infos: Dict[str, Dict],
    ) -> Dict[str, int]:
        market, sector, dragon, force = await asyncio.gather(
            self._store_market(trade_date, raw_result),
            self._store_sector(trade_date, raw_result),
            self._store_dragon(trade_date, raw_result, stock_infos),
            self._store_force(trade_date, raw_result, stock_infos),
        )
        return {
            "market": market,
            "sector": sector,
            "dragon": dragon,
            "force": force,
        }

    async def _store_market(self, trade_date: str, raw_result: Dict) -> int:
        from zstock.data_management.query_service import COL_FACTOR_MARKET

        market_raw = raw_result.get("market_raw", {})
        if not market_raw:
            logger.warning(f"{trade_date} 无 M1 原始值，跳过")
            return 0

        doc = {
            "trade_date": trade_date,
            "index_code": raw_result.get("index_code", ""),
            "index_name": raw_result.get("index_name", "沪深 300"),
            "trend_gap": market_raw.get("trend_gap", float("nan")),
            "ma_window": market_raw.get("ma_window", 120),
        }
        await self.query_service.replace_one(
            COL_FACTOR_MARKET, {"trade_date": trade_date}, doc, upsert=True
        )
        return 1

    async def _store_sector(self, trade_date: str, raw_result: Dict) -> int:
        from zstock.data_management.query_service import COL_FACTOR_SECTOR

        sector_raw = raw_result.get("sector_raw", {})
        if not sector_raw:
            logger.warning(f"{trade_date} 无 M2 原始值，跳过")
            return 0

        sector_names = sector_raw.get("sector_names", {})
        f21 = sector_raw.get("f21_rps", {})
        f21_10 = sector_raw.get("f21_rps_10d", {})
        f21_20 = sector_raw.get("f21_rps_20d", f21)
        f21_60 = sector_raw.get("f21_rps_60d", {})
        f22 = sector_raw.get("f22_main_flow", {})
        f23 = sector_raw.get("f23_limit_up_density", {})
        f24 = sector_raw.get("f24_max_consecutive", {})
        f25 = sector_raw.get("f25_volume_slope", {})
        f25_3 = sector_raw.get("f25_volume_slope_3d", {})
        f25_5 = sector_raw.get("f25_volume_slope_5d", f25)
        f25_10 = sector_raw.get("f25_volume_slope_10d", {})
        f26 = sector_raw.get("f26_volume_growth", {})
        f26_5 = sector_raw.get("f26_volume_growth_5d", f26)
        f26_20 = sector_raw.get("f26_volume_growth_20d", {})
        f28 = sector_raw.get("f28_consistency", {})
        f27 = sector_raw.get("f27_new_high_ratio", {})
        f29 = sector_raw.get("f29_sector_breadth", {})
        f30 = sector_raw.get("f30_sector_concentration", {})
        f41 = sector_raw.get("f41_sector_turnover_crowding", {})

        all_sector_codes = (
            set(f21)
            | set(f21_10)
            | set(f21_20)
            | set(f21_60)
            | set(f22)
            | set(f23)
            | set(f24)
            | set(f25)
            | set(f25_3)
            | set(f25_5)
            | set(f25_10)
            | set(f26)
            | set(f26_5)
            | set(f26_20)
            | set(f28)
            | set(f27)
            | set(f29)
            | set(f30)
            | set(f41)
        )
        docs = []
        for sc in all_sector_codes:
            docs.append(
                {
                    "trade_date": trade_date,
                    "sector_code": sc,
                    "sector_name": sector_names.get(sc, ""),
                    "f21_rps_10d": f21_10.get(sc, float("nan")),
                    "f21_rps_20d": f21_20.get(sc, float("nan")),
                    "f21_rps_60d": f21_60.get(sc, float("nan")),
                    # 2026-12-14 修复：f22/f23/f24/f28 这4个字段原来缺值时落
                    # 0.0/0（真实数字），和同一份文档里其它字段（f21/f25/
                    # f26/f27/f29/f30/f41）缺值时统一落 float("nan") 不一致。
                    # 后果：下游 weighted_minmax_combine→minmax_normalize会
                    # 把NaN正确跳过（不参与排序），但真实的0不会被跳过——
                    # 一旦某个板块当天某个因子算失败（不是真的算出0，是没
                    # 算出来），它会被当成"这个字段真实值是0"去参与minmax
                    # 排序。生产配置里f23_limit_up_density/f24_max_
                    # consecutive是negative极性，minmax后会做`100-norm`
                    # 反转——0通常是非负计数类因子的横截面最小值，反转后
                    # 恰好被冲到接近满分100，等于"算失败的板块"被当成"这个
                    # 指标表现最好的板块"优先选进top_sectors。改成nan后，
                    # minmax_normalize（common_utils.py）本身已经用
                    # math.isfinite()跳过nan，不需要额外改动——算失败的
                    # 板块这个字段不再参与排序，而不是被当成一个真实的0值。
                    "f22_main_flow": f22.get(sc, float("nan")),
                    "f23_limit_up_density": f23.get(sc, float("nan")),
                    "f24_max_consecutive": f24.get(sc, float("nan")),
                    "f25_volume_slope_3d": f25_3.get(sc, float("nan")),
                    "f25_volume_slope_5d": f25_5.get(sc, float("nan")),
                    "f25_volume_slope_10d": f25_10.get(sc, float("nan")),
                    "f26_volume_growth_5d": f26_5.get(sc, float("nan")),
                    "f26_volume_growth_20d": f26_20.get(sc, float("nan")),
                    "f28_consistency": f28.get(sc, float("nan")),
                    "f27_new_high_ratio": f27.get(sc, float("nan")),
                    "f29_sector_breadth": f29.get(sc, float("nan")),
                    "f30_sector_concentration": f30.get(sc, float("nan")),
                    "f41_sector_turnover_crowding": f41.get(sc, float("nan")),
                }
            )

        if docs:
            from pymongo import ReplaceOne
            ops = [
                ReplaceOne(
                    {"trade_date": trade_date, "sector_code": doc["sector_code"]},
                    doc,
                    upsert=True,
                )
                for doc in docs
            ]
            await self.query_service.db[COL_FACTOR_SECTOR].bulk_write(
                ops, ordered=False
            )
        return len(docs)

    async def _store_dragon(
        self,
        trade_date: str,
        raw_result: Dict,
        stock_infos: Dict[str, Dict],
    ) -> int:
        from zstock.data_management.query_service import COL_FACTOR_DRAGON

        dragon_raw_by_sector = raw_result.get("dragon_raw_by_sector", {})
        if not dragon_raw_by_sector:
            logger.warning(f"{trade_date} 无 M3 原始值，跳过")
            return 0

        # 基本面因子 f39/f40 已在 DragonFactors 组装时写入 dragon_raw
        docs = []
        for sector_code, dragon_raw in dragon_raw_by_sector.items():
            for code, raw_dict in dragon_raw.items():
                stock_name = stock_infos.get(code, {}).get("name", "")

                docs.append(
                    {
                        "trade_date": trade_date,
                        "code": code,
                        "stock_name": stock_name,
                        "sector_code": sector_code,
                        # F3.1b RPS分位
                        "f31b_rps_percentile": raw_dict.get(
                            "f31b_rps_percentile", float("nan")
                        ),
                        # F3.1 超额收益（多窗口）
                        "f31_excess_return": raw_dict.get(
                            "f31_excess_return", float("nan")
                        ),
                        "f31_excess_return_5d": raw_dict.get(
                            "f31_excess_return_5d", float("nan")
                        ),
                        "f31_excess_return_10d": raw_dict.get(
                            "f31_excess_return_10d", float("nan")
                        ),
                        "f31_excess_return_15d": raw_dict.get(
                            "f31_excess_return_15d", float("nan")
                        ),
                        "f31_excess_return_20d": raw_dict.get(
                            "f31_excess_return_20d", float("nan")
                        ),
                        # F3.2 成交额
                        "f32_amount": raw_dict.get("f32_amount", float("nan")),
                        # F3.3 连板基因
                        "f33_consecutive_boards": raw_dict.get(
                            "f33_consecutive_boards", 0
                        ),
                        # F3.4 量价共振（多窗口）
                        "f34_resonance_pct": raw_dict.get(
                            "f34_resonance_pct", float("nan")
                        ),
                        "f34_resonance_pct_3d": raw_dict.get(
                            "f34_resonance_pct_3d", float("nan")
                        ),
                        "f34_resonance_pct_5d": raw_dict.get(
                            "f34_resonance_pct_5d", float("nan")
                        ),
                        "f34_resonance_pct_10d": raw_dict.get(
                            "f34_resonance_pct_10d", float("nan")
                        ),
                        # F3.5 布林趋势
                        "f35_bollinger_trend": raw_dict.get(
                            "f35_bollinger_trend", float("nan")
                        ),
                        "f35_bollinger_pass": raw_dict.get(
                            "f35_bollinger_pass", 0.0
                        ),
                        # P3 F3.6 辨识度溢价 + F3.7 相对强度
                        "f36_identity_premium": raw_dict.get(
                            "f36_identity_premium", float("nan")
                        ),
                        "f37_relative_strength": raw_dict.get(
                            "f37_relative_strength", float("nan")
                        ),
                        # F3.8 换手率异动
                        "f38_turnover_anomaly": raw_dict.get(
                            "f38_turnover_anomaly", float("nan")
                        ),
                        # F3.9 PB (市净率, 负极性)
                        "f39_pb": raw_dict.get("f39_pb", float("nan")),
                        # F3.10 HolderChange (股东数变化率, 负极性)
                        "f40_holder_change": raw_dict.get(
                            "f40_holder_change", float("nan")
                        ),
                        # F3.11 回撤期抗跌力（正极性，板块分歧期才分得出真假龙头）
                        "f42_drawdown_resilience": raw_dict.get(
                            "f42_drawdown_resilience", float("nan")
                        ),
                        # P4 行为金融/同伴效应（仅计算存库，暂不接入打分权重）
                        "lottery_upl": raw_dict.get("lottery_upl", float("nan")),
                        "imax_20d": raw_dict.get("imax_20d", float("nan")),
                        "breakout_rate": raw_dict.get("breakout_rate", float("nan")),
                        "peer_avg_f42": raw_dict.get("peer_avg_f42", float("nan")),
                        "peer_dev_f42": raw_dict.get("peer_dev_f42", float("nan")),
                    }
                )

        if docs:
            from pymongo import ReplaceOne
            ops = [
                ReplaceOne(
                    {"trade_date": trade_date, "code": doc["code"], "sector_code": doc["sector_code"]},
                    doc,
                    upsert=True,
                )
                for doc in docs
            ]
            await self.query_service.db[COL_FACTOR_DRAGON].bulk_write(
                ops, ordered=False
            )
        return len(docs)

    async def _store_force(
        self,
        trade_date: str,
        raw_result: Dict,
        stock_infos: Dict[str, Dict],
    ) -> int:
        from zstock.data_management.query_service import COL_FACTOR_FORCE

        force_raw = raw_result.get("force_raw", [])
        if not force_raw:
            logger.warning(f"{trade_date} 无 M4 原始值，跳过")
            return 0

        docs = []
        for c in force_raw:
            code = c.get("code", "")
            stock_name = stock_infos.get(code, {}).get("name", "")
            docs.append(
                {
                    "trade_date": trade_date,
                    "code": code,
                    "stock_name": stock_name,
                    "sector_code": c.get("sector_code", ""),
                    # F_coop1 主力净流入占比
                    "fcoop1_main_net_ratio": c.get("fcoop1_main_net_ratio", 0.0),
                    # F_coop2 主散比
                    "fcoop2_main_retail_ratio": c.get(
                        "fcoop2_main_retail_ratio", 0.0
                    ),
                    # F_coop3 持续性天数（多窗口）
                    "fcoop3_sustained_days": c.get("fcoop3_sustained_days", 0.0),
                    "fcoop3_sustained_days_3d": c.get(
                        "fcoop3_sustained_days_3d", float("nan")
                    ),
                    "fcoop3_sustained_days_5d": c.get(
                        "fcoop3_sustained_days_5d", float("nan")
                    ),
                    "fcoop3_sustained_days_10d": c.get(
                        "fcoop3_sustained_days_10d", float("nan")
                    ),
                    # F_coop4 换手率质量
                    "fcoop4_turnover_quality": c.get(
                        "fcoop4_turnover_quality", 0.0
                    ),
                    # 【新因子】F_coop5 主力流入加速度
                    "fcoop5_main_flow_acceleration": c.get(
                        "fcoop5_main_flow_acceleration", float("nan")
                    ),
                    # 【P0新因子】fcoop6 主力进攻强度
                    "fcoop6_main_force_aggression": c.get(
                        "fcoop6_main_force_aggression", float("nan")
                    ),
                    # 【P0新因子】fcoop7 超大单净占比
                    "fcoop7_super_large_net_ratio": c.get(
                        "fcoop7_super_large_net_ratio", float("nan")
                    ),
                    # 【P0新因子】fcoop8 主力净流入5日趋势
                    "fcoop8_main_flow_trend_5d": c.get(
                        "fcoop8_main_flow_trend_5d", float("nan")
                    ),
                    # 【新因子】龙头持续性：近5日未跌停天数
                    "dragon_consistency_5d": c.get(
                        "dragon_consistency_5d", float("nan")
                    ),
                    # 【A级因子1】资金价格背离度
                    "f_power_divergence": c.get(
                        "f_power_divergence", float("nan")
                    ),
                    # 【A级因子2】主力执着度
                    "f_main_force_persistence": c.get(
                        "f_main_force_persistence", float("nan")
                    ),
                    # 【A级因子3】超涨反转信号
                    "f_mean_reversion_signal": c.get(
                        "f_mean_reversion_signal", float("nan")
                    ),
                    # P1a 龙虎榜加分（原始加分项，非策略综合分）
                    "longhu_board_bonus": c.get("longhu_board_bonus", 0.0),
                }
            )

        if docs:
            from pymongo import ReplaceOne
            ops = [
                ReplaceOne(
                    {"trade_date": trade_date, "code": doc["code"]},
                    doc,
                    upsert=True,
                )
                for doc in docs
            ]
            await self.query_service.db[COL_FACTOR_FORCE].bulk_write(
                ops, ordered=False
            )
        return len(docs)

    async def _gen_trade_dates(self, start_date: str, end_date: str) -> List[str]:
        """区间内全部 OHLCV 日线交易日（不按股票数或 L2 再筛）。"""
        from zstock.common.utils.common_utils import normalize_date
        from zstock.data_management.query_service import COL_OHLCV

        start = normalize_date(start_date)
        end = normalize_date(end_date)
        dates = await self.query_service.db[COL_OHLCV].distinct(
            "trade_date",
            {"period": "D", "trade_date": {"$gte": start, "$lte": end}},
        )
        dates = sorted(str(d) for d in dates if d)
        logger.info(
            f"交易日: ohlcv={len(dates)} "
            f"({dates[0] if dates else '-'} ~ {dates[-1] if dates else '-'})"
        )
        return dates


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="预计算全部个股因子原始值并存储到 MongoDB（不主板/ST/黑名单过滤）"
    )
    parser.add_argument("--start", required=False, help="开始日期 YYYY-MM-DD（区间模式）")
    parser.add_argument("--end", required=False, help="结束日期 YYYY-MM-DD（区间模式）")
    parser.add_argument("--date", required=False, help="单日日期 YYYY-MM-DD（单日模式）")
    parser.add_argument(
        "--lookback",
        type=int,
        default=120,
        help="数据回看日历天数（默认 120，覆盖 RPS60）",
    )
    parser.add_argument(
        "--resource-fraction",
        type=float,
        default=None,
        help="资源占用比例 0.1~1.0（默认 0.5=最多占一半 CPU/内存）",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="因子计算进程数（默认按资源预算，会被 --resource-fraction 封顶）",
    )
    parser.add_argument(
        "--load-workers",
        type=int,
        default=None,
        help="MongoDB 预加载并发数（默认按资源预算）",
    )
    parser.add_argument(
        "--query-workers",
        type=int,
        default=None,
        help="MongoDB 子查询并发数（默认按资源预算）",
    )
    args = parser.parse_args()

    if not args.date and not (args.start and args.end):
        parser.error("必须指定 --date（单日）或 --start + --end（区间）")

    try:
        from zstock.common.utils import db_utils as db_module

        await db_module.db_manager.init_mongodb()
    except Exception as e:
        logging.error(f"数据库初始化失败: {e}")
        return 1

    try:
        from zstock.data_management.query_service import get_data_query_service

        await get_data_query_service().ensure_indexes()
    except Exception as e:
        logging.warning(f"索引创建失败（非致命）: {e}")

    service = FactorPrecomputeService(
        compute_workers=args.workers,
        load_workers=args.load_workers,
        query_workers=args.query_workers,
        resource_fraction=args.resource_fraction,
    )
    try:
        if args.date:
            logging.info(f"单日预计算: {args.date}")
            result = await service.precompute_single_date(args.date, args.lookback)
        else:
            logging.info(f"区间预计算: {args.start} ~ {args.end}")
            result = await service.precompute_date_range(
                args.start, args.end, args.lookback
            )
        logging.info(f"完成: {result}")
        return 0
    except Exception as e:
        logging.error(f"预计算失败: {e}", exc_info=True)
        return 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    from zstock.common.logging_setup import setup_logging

    setup_logging("precompute_factors", console_fmt="%(message)s")
    sys.exit(asyncio.run(main()))
