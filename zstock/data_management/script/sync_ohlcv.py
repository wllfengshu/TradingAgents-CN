"""
同步 OHLCV：stockdb → PostgreSQL（ohlcv 表）

支持周期：
  1d  日线   → period=D
  5m  5分钟  → period=5m
  1m  1分钟  → period=1m

唯一键：(code, trade_date, period)
  - 日线 trade_date = YYYY-MM-DD
  - 分钟 trade_date = YYYY-MM-DD HH:MM:SS

用法：
    python -m zstock.data_management.script.sync_ohlcv
    python -m zstock.data_management.script.sync_ohlcv --freq 1d
    python -m zstock.data_management.script.sync_ohlcv --freq 5m --start 2026-09-01 --end 2026-09-16
    python -m zstock.data_management.script.sync_ohlcv --freq 1d,5m,1m --start 2026-09-10 --end 2026-09-16
"""
from __future__ import annotations

import argparse
import asyncio
import functools
import gc
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Iterator, List, Sequence, Tuple

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger(__name__)

# 需同步的指数（仅日线默认同步；分钟线可选 --with-index）
INDEX_CODES = [
    ("399300", "沪深300"),
    ("399001", "深证成指"),
    ("399006", "创业板指"),
    ("899050", "北证50"),
]
DEFAULT_START = "2025-01-01"

# OHLCV 落库批量大小（每次 upsert 的最大行数）
PERSIST_BATCH_SIZE = 5000

# 全市场日线同步要求目标交易日至少落库多少只个股（正常约 5500 只，阈值保守取 1000，
# 用来拦住「0 行 + 指数降级兜底」的静默成功，同时容忍少量个股缺失）
MIN_REQUIRED_END_DAY_STOCKS = 1000

# 单个股票批从 stockdb 拉 K 线的超时上限（秒）。stock_sdk 本身不暴露超时参数，
# 这里只能在 asyncio 这一侧设上限，超时后把该批记为失败继续下一批，不会无限
# 期挂起整条同步流水线（见 _sync_one_freq 里的说明）。
STOCKDB_BATCH_TIMEOUT_SECONDS = float(os.environ.get("STOCKDB_BATCH_TIMEOUT_SECONDS", "120"))

# freq → stockdb frequency / 落库 period / 默认批与窗口
FREQ_SPEC: Dict[str, Dict[str, object]] = {
    "1d": {
        "stockdb": "1d",
        "db_period": "D",
        "code_batch": 80,
        "window": "year",
        "year_step": 2,
        "day_step": 0,
        "enrich_turnover": True,
        "sync_index_default": True,
    },
    "5m": {
        "stockdb": "5m",
        "db_period": "5m",
        "code_batch": 40,
        "window": "day",
        "year_step": 0,
        "day_step": 5,
        "enrich_turnover": False,
        "sync_index_default": False,
    },
    "1m": {
        "stockdb": "1m",
        "db_period": "1m",
        "code_batch": 20,
        "window": "day",
        "year_step": 0,
        "day_step": 2,
        "enrich_turnover": False,
        "sync_index_default": False,
    },
}


def _parse_freqs(raw: str) -> List[str]:
    parts = [p.strip().lower() for p in (raw or "1d").replace(";", ",").split(",") if p.strip()]
    out: List[str] = []
    for p in parts:
        alias = {"d": "1d", "day": "1d", "daily": "1d", "5min": "5m", "1min": "1m"}.get(p, p)
        if alias not in FREQ_SPEC:
            raise SystemExit(f"不支持的 --freq: {p}（可选: 1d,5m,1m）")
        if alias not in out:
            out.append(alias)
    return out or ["1d"]


async def _persist_ohlcv(df: pd.DataFrame, period: str) -> None:
    """批量 upsert 到 ohlcv 表（主键 code+trade_date+period）。

    连接池由 db.connection 按 ContextVar 取：Web 隔离任务在 isolated_storage_session
    内写入的是该会话独立池，普通脚本写进程级池，不需要调用方区分。
    """
    if df is None or df.empty:
        return
    from zstock.data_management.stores import market_store

    records: List[Dict[str, object]] = []
    for record in df.to_dict(orient="records"):
        code = record.get("code")
        td = record.get("trade_date")
        if not code or not td:
            continue
        clean = {}
        for k, v in record.items():
            # numpy 标量转原生（PG 驱动不认 numpy 类型；即使不转，仓储层 _num 也会兜底）
            if hasattr(v, "item"):
                try:
                    v = v.item()
                except Exception:
                    pass
            clean[k] = v
        clean["period"] = period
        records.append(clean)
    if records:
        n = await market_store.upsert_ohlcv_records(records)
        logger.info("落库 ohlcv(%s): %s 条", period, n)


def _enrich_turnover_rate(df: pd.DataFrame, codes: List[str]) -> pd.DataFrame:
    """日线补充 turnover_rate（百分数）。分钟线不做。

    优先用 stockdb 原生 turnover 字段（已是百分数，如 0.35 表示 0.35%）；
    该字段缺失时退回 floatVolume 计算（历史兜底路径，2026-09 切换 stockdb 前的数据用这条）。
    """
    if df is None or df.empty:
        return df
    df = df.copy()
    df["turnover_rate"] = 0.0
    covered_codes: set = set()

    if "turnover" in df.columns:
        tov = pd.to_numeric(df["turnover"], errors="coerce")
        valid_tov = tov.notna() & (tov != 0)
        if valid_tov.any():
            df.loc[valid_tov, "turnover_rate"] = tov[valid_tov]
            covered_codes |= set(df.loc[valid_tov, "code"].astype(str))
            logger.info("  ✓ 换手率用 stockdb 原生 turnover 字段: %s 只股票", len(covered_codes))

    if "floatVolume" in df.columns and "volume" in df.columns:
        fv = pd.to_numeric(df["floatVolume"], errors="coerce")
        vol = pd.to_numeric(df["volume"], errors="coerce")
        valid = (fv > 0) & (vol.notna()) & (df["turnover_rate"] == 0.0)
        if valid.any():
            df.loc[valid, "turnover_rate"] = vol[valid] * 10000.0 / fv[valid]
            fallback_codes = set(df.loc[valid, "code"].astype(str))
            covered_codes |= fallback_codes
            logger.info("  ✓ 换手率用逐日 floatVolume 计算（兜底）: %s 只股票", len(fallback_codes))

    missing = [c for c in codes if c not in covered_codes]
    if missing:
        logger.info("  无逐日换手率数据，保持 0: %s 只", len(missing))
    return df


def _iter_year_windows(start: str, end: str, year_step: int) -> Iterator[Tuple[str, str]]:
    if year_step <= 0:
        yield start, end
        return
    start_y = int(start[:4])
    end_y = int(end[:4])
    y = start_y
    while y <= end_y:
        ye = min(y + year_step - 1, end_y)
        ws = start if y == start_y else f"{y:04d}-01-01"
        we = end if ye == end_y else f"{ye:04d}-12-31"
        yield ws, we
        y = ye + 1


def _iter_day_windows(start: str, end: str, day_step: int) -> Iterator[Tuple[str, str]]:
    """按自然日切窗口；day_step<=0 表示整段一次。"""
    if day_step <= 0:
        yield start, end
        return
    cur = datetime.strptime(start[:10], "%Y-%m-%d")
    last = datetime.strptime(end[:10], "%Y-%m-%d")
    step = max(1, int(day_step))
    while cur <= last:
        we = min(cur + timedelta(days=step - 1), last)
        yield cur.strftime("%Y-%m-%d"), we.strftime("%Y-%m-%d")
        cur = we + timedelta(days=1)


def _iter_windows(start: str, end: str, spec: Dict[str, object]) -> List[Tuple[str, str]]:
    if spec.get("window") == "day":
        return list(_iter_day_windows(start, end, int(spec.get("day_step") or 0)))
    return list(_iter_year_windows(start, end, int(spec.get("year_step") or 0)))


def _load_bars(
    codes: Sequence[str],
    start: str,
    end: str,
    *,
    frequency: str = "1d",
) -> pd.DataFrame:
    """从 stockdb 拉 K 线，拼成带 code 列的表。"""
    from zstock.common.utils.stockdb_utils import StockDbClient

    symbols = [codes] if isinstance(codes, str) else list(codes)
    client = StockDbClient()
    client.connect()
    frames = client.get_bars(symbols, start, end, frequency=frequency)
    parts = []
    for code, frame in frames.items():
        if frame is None or frame.empty:
            continue
        part = frame.copy()
        part["code"] = code
        parts.append(part)
    if not parts:
        return pd.DataFrame()
    before = {
        str(part["code"].iloc[0]): float(part.attrs.get("factor_before", 1.0)) for part in parts
    }
    for part in parts:
        part.attrs = {}
    out = pd.concat(parts, ignore_index=True)
    out.attrs["factor_before"] = before
    return out


def _load_index_bars_akshare(idx_code: str, start: str, end: str) -> pd.DataFrame:
    """指数降级数据源：akshare(新浪) 指数日线，仅日线。"""
    from zstock.common.utils import akshare_utils

    return akshare_utils.fetch_index_daily(idx_code, start, end)


def _parse_args(argv: List[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="同步 ohlcv 表（stockdb → PostgreSQL），支持 1d / 5m / 1m"
    )
    parser.add_argument(
        "--freq",
        default="1d",
        help="周期：1d / 5m / 1m，逗号分隔可一次多个，默认 1d",
    )
    parser.add_argument("--start", default=DEFAULT_START, help=f"起始日期，默认 {DEFAULT_START}")
    parser.add_argument(
        "--end",
        default=datetime.now().strftime("%Y-%m-%d"),
        help="结束日期，默认今天",
    )
    parser.add_argument("--code-batch", type=int, default=None, help="每批股票数（默认随 freq）")
    parser.add_argument("--year-step", type=int, default=None, help="日线年份窗口（覆盖默认）")
    parser.add_argument("--day-step", type=int, default=None, help="分钟线日窗口长度（覆盖默认）")
    parser.add_argument("--sleep", type=float, default=0.4, help="批次间隔秒，默认 0.4")
    parser.add_argument(
        "--newest-first",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="窗口从新到旧（默认开启，--no-newest-first 关闭）",
    )
    parser.add_argument(
        "--with-index",
        action="store_true",
        help="同步指数（日线默认开；分钟线需显式加此开关）",
    )
    parser.add_argument(
        "--no-index",
        action="store_true",
        help="不同步指数",
    )
    parser.add_argument(
        "--codes",
        default="",
        help="只同步这些代码（逗号分隔）；默认全市场 + Book ETF/债",
    )
    parser.add_argument(
        "--book-only",
        action="store_true",
        help="只同步 Book 账户所需债基/行业ETF/黄金等（不含指数）",
    )
    parser.add_argument(
        "--index-only",
        action="store_true",
        help="只同步 INDEX_CODES 指数日线，不拉全市场股票",
    )
    parser.add_argument(
        "--require-end-day-bars",
        action="store_true",
        help="全市场日线同步后校验结束日已写入足量个股日线（交易日才校验，供夜跑/盘后复盘启用）",
    )
    args, _ = parser.parse_known_args(argv)
    return args


async def _write_ohlcv_df(
    df: pd.DataFrame,
    codes: List[str],
    persist_batch: int,
    *,
    db_period: str,
    enrich_turnover: bool,
) -> int:
    if df is None or df.empty:
        return 0
    if enrich_turnover:
        df = _enrich_turnover_rate(df, codes)
    n = len(df)
    for batch_start in range(0, n, persist_batch):
        await _persist_ohlcv(df.iloc[batch_start : batch_start + persist_batch], db_period)
    return n


async def _rewrite_rebased_history(
    factor_before: Dict[str, float], start: str, end: str
) -> int:
    """区间内有除权的代码，把区间之前的历史也按新基准重写，返回重写只数。

    只写同步窗口会让窗口之前的历史停在旧基准上，除权日前后出现假跳空。
    adj_factor 为 NULL 的是旧口径历史：窗口内有除权才重写，其余留给全量重建。
    """
    from zstock.data_management.stores import market_store

    if not factor_before:
        return 0
    stored = await market_store.last_adj_factor_before(list(factor_before), start)
    rewritten = 0
    for code, expected in factor_before.items():
        info = stored.get(code)
        if not info or not info.get("first_day"):
            continue
        have = info.get("adj_factor")
        if abs((1.0 if have is None else float(have)) / expected - 1.0) <= 1e-6:
            continue
        if have is not None and float(have) > 0:
            # 直接缩放库里的历史：重新拉取会丢掉已补齐的缺口日，把缺口涨跌当成除权
            await market_store.scale_ohlcv_history(code, start, expected / float(have))
            rewritten += 1
            continue
        df = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(
                None, functools.partial(_load_bars, [code], info["first_day"], end)
            ),
            timeout=STOCKDB_BATCH_TIMEOUT_SECONDS,
        )
        if df is None or df.empty:
            raise RuntimeError(f"{code} 除权后历史重写失败：stockdb 无数据")
        await _write_ohlcv_df(
            df, [code], PERSIST_BATCH_SIZE, db_period="D", enrich_turnover=True
        )
        rewritten += 1
    if rewritten:
        logger.info("  ✓ 除权后重写历史 %s 只", rewritten)
    return rewritten


async def _verify_end_day_bars(end: str) -> None:
    """交易日 end 必须有足量个股日线入库，防止「0 行 + 指数降级」静默成功。

    2026-12-25 18:00 事故：本地 stockdb 停在 T-1，sync_ohlcv 全市场拉到 0 行，
    但 4 个指数经 akshare 降级各写 1 行，failed_batches=0 使整步报 ok；影子账
    收益曲线因缺当日个股涨跌幅只能沿用前一日。先查入库数量，足量（补跑历史日/
    同日重复执行）直接放行；不足时仅交易日判失败，休市日与日历不可用时保守跳过。
    """
    from zstock.common.utils.common_utils import trading_day_status_async
    from zstock.data_management.stores import market_store

    n = await market_store.count_ohlcv_day(end, "D", exclude_codes=[c for c, _ in INDEX_CODES])
    # 补跑历史日/同日重复执行时库里已有足量日线，先查数据直接放行，
    # 不依赖交易日历接口；只有数据不足时才需确认是不是交易日。
    if n >= MIN_REQUIRED_END_DAY_STOCKS:
        return
    # 异步路径禁止直接调同步交易日历（akshare 无超时会卡住事件循环）
    if await trading_day_status_async(end) is not True:
        return
    raise RuntimeError(
        f"sync_ohlcv 交易日 {end} 个股日线仅 {n} 条"
        f"（低于 {MIN_REQUIRED_END_DAY_STOCKS} 条）："
        "本地 stockdb 或上游数据源未发布当日数据，不能按成功收口"
    )


async def _sync_one_freq(
    freq: str,
    *,
    start: str,
    end: str,
    all_codes: List[str],
    code_batch: int,
    windows: List[Tuple[str, str]],
    pause: float,
    sync_index: bool,
) -> Tuple[int, int, int]:
    spec = FREQ_SPEC[freq]
    stockdb_freq = str(spec["stockdb"])
    db_period = str(spec["db_period"])
    enrich = bool(spec["enrich_turnover"])

    n_code_batches = (len(all_codes) + code_batch - 1) // code_batch if all_codes else 0
    logger.info(
        "ohlcv[%s->%s] -- %s 只  %s~%s  窗口 %s x 批 %s（每批 %s）",
        stockdb_freq,
        db_period,
        len(all_codes),
        start,
        end,
        len(windows),
        n_code_batches,
        code_batch,
    )

    def _abort_checkpoint() -> None:
        try:
            from zstock.common.job_context import check_job_aborted

            check_job_aborted()
        except ImportError:
            return

    total_ohlcv = 0
    failed_batches = 0
    for wi, (ws, we) in enumerate(windows, 1):
        _abort_checkpoint()
        logger.info("[%s] 窗口 %s/%s  %s ~ %s", freq, wi, len(windows), ws, we)
        for bi, i in enumerate(range(0, len(all_codes), code_batch), 1):
            _abort_checkpoint()
            chunk = all_codes[i : i + code_batch]
            logger.info(
                "  股票批 %s/%s  %s..%s (%s 只)",
                bi,
                n_code_batches,
                chunk[0],
                chunk[-1],
                len(chunk),
            )
            try:
                df_all = await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(
                        None, functools.partial(_load_bars, chunk, ws, we, frequency=stockdb_freq)
                    ),
                    timeout=STOCKDB_BATCH_TIMEOUT_SECONDS,
                )
            except Exception as e:
                # _load_bars 是对本地 stockdb SDK 的同步阻塞调用，丢进线程池是为了
                # 不卡住事件循环本身（nightly 调度与 Web API 共享同一个事件循环，
                # 这里卡住会连带整个后端没法响应）；wait_for 的超时是应用层兜底
                # ——stock_sdk 没有暴露 timeout 参数，线程本身卡死时无法被强行打断，
                # 超时只保证"不会无限期等下去"，不保证底下的线程会退出，是已知的
                # 有限折中，不是真正的硬超时。
                failed_batches += 1
                logger.error("  拉取失败 %s~%s 批 %s: %s", ws, we, bi, e)
                continue
            n = await _write_ohlcv_df(
                df_all,
                chunk,
                PERSIST_BATCH_SIZE,
                db_period=db_period,
                enrich_turnover=enrich,
            )
            if db_period == "D" and df_all is not None:
                try:
                    await _rewrite_rebased_history(
                        dict(df_all.attrs.get("factor_before") or {}), ws, we
                    )
                except Exception as e:
                    failed_batches += 1
                    logger.error("  除权历史重写失败 %s~%s 批 %s: %s", ws, we, bi, e)
            total_ohlcv += n
            logger.info("  ✓ 本批 %s 行  累计 %s", n, total_ohlcv)
            del df_all
            gc.collect()
            if pause:
                await asyncio.sleep(pause)
        logger.info("  ✓ 窗口完成 %s ~ %s  累计 %s 行", ws, we, total_ohlcv)

    total_index = 0
    failed_index: List[str] = []
    if sync_index:
        logger.info("[%s] index ohlcv -- %s 个指数  %s ~ %s", freq, len(INDEX_CODES), start, end)
        for idx_code, idx_name in INDEX_CODES:
            df_idx = None
            try:
                df_idx = await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(
                        None, functools.partial(_load_bars, [idx_code], start, end, frequency=stockdb_freq)
                    ),
                    timeout=STOCKDB_BATCH_TIMEOUT_SECONDS,
                )
            except Exception as e:
                logger.error("  指数 %s(%s) stockdb 拉取失败: %s", idx_name, idx_code, e)
            # 降级：stockdb 拿不到（异常或空）时改用 akshare(新浪) 指数日线。
            # 2026-12-15 stockdb 远端 get_price 服务对所有代码返回 500，指数
            # 同步整体断供；新浪指数接口只有日线，分钟线不降级。
            if (df_idx is None or df_idx.empty) and stockdb_freq == "1d":
                try:
                    df_ak = await asyncio.wait_for(
                        asyncio.get_running_loop().run_in_executor(
                            None,
                            functools.partial(_load_index_bars_akshare, idx_code, start, end),
                        ),
                        timeout=STOCKDB_BATCH_TIMEOUT_SECONDS,
                    )
                except Exception as e:
                    logger.error("  指数 %s(%s) akshare 降级失败: %s", idx_name, idx_code, e)
                    df_ak = None
                if df_ak is not None and not df_ak.empty:
                    logger.info("  ✓ 指数 %s(%s) 降级 akshare: %s 行", idx_name, idx_code, len(df_ak))
                    df_idx = df_ak
            if df_idx is None or df_idx.empty:
                logger.error("  指数 %s(%s) 无数据，不用 ETF 外推收盘", idx_name, idx_code)
                failed_index.append(idx_code)
                continue
            n = len(df_idx)
            for batch_start in range(0, n, PERSIST_BATCH_SIZE):
                batch_df = df_idx.iloc[batch_start : batch_start + PERSIST_BATCH_SIZE]
                await _persist_ohlcv(batch_df, db_period)
            total_index += n
            logger.info("  ✓ %s(%s): %s 行", idx_name, idx_code, n)
        logger.info("  ✓ 指数 ohlcv 共写入 %s 行，缺失 %s 个", total_index, len(failed_index))

    # 399300（沪深300）是影子账/市场灯判定唯一依赖的指数，缺它就该算作真失败，
    # 顺着 failed_batches 往上传播阻断当晚影子账；399001/399006/899050 只是
    # 补充展示用，缺失已经在日志里 error 过，不额外计入失败让整夜被拦下来。
    if "399300" in failed_index:
        failed_batches += 1

    return total_ohlcv, total_index, failed_batches


async def main(argv: List[str] | None = None):
    from zstock.common.logging_setup import setup_logging

    # 2026-12-11 去掉 stamped=False：之前这里和其它脚本（precompute_factors/
    # factor_evaluation 等）不一致，是唯一几个还在用
    # "整个脚本一份连续日志，不分天"的旧约定，和 web 端点"立即下单"类按钮
    # "所有任务日志都应该每天一个文件"的要求不符。另外这个脚本是 Web 路径
    # 唯一一个直接把 CLI 的 main() 整体喂给 job_store（见
    # web/backend/routers/data.py 的 ohlcv 系列 action），如果这里还是
    # stamped=False，会在同一个 job 里叠出两个 FileHandler（web 层已经用
    # stamped=True 的默认值 attach_file_log 了一次）。改成默认值（True）后
    # 两边计算出同一个路径，attach_file_log 的去重判断才能真正命中。
    setup_logging(
        "sync_ohlcv",
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    args = _parse_args(argv)
    freqs = ["1d"] if args.index_only else _parse_freqs(args.freq)
    start = args.start
    end = args.end
    pause = max(0.0, float(args.sleep))
    newest_first = bool(args.newest_first)

    from zstock.data_management.db.connection import close_storage, init_storage

    init_storage()
    logger.info("PostgreSQL 已连接")

    from zstock.data_management.query_service import DataQueryService

    qs = DataQueryService()

    t0 = datetime.now()
    from zstock.common.book_codes import INDEX_CODE, book_ohlcv_codes
    from zstock.common.config.strategy_config import load_strategy_params

    # 2026-12-15：清单跟随配置里的行业 ETF 池，不再只认模块常量
    book_extras = [
        str(c)
        for c in book_ohlcv_codes(load_strategy_params())
        if str(c) != str(INDEX_CODE)
    ]
    explicit = [c.strip() for c in str(args.codes or "").split(",") if c.strip()]
    if args.index_only:
        all_codes: List[str] = []
        logger.info("  ✓ 仅同步指数（--index-only）")
    elif args.book_only:
        all_codes = list(dict.fromkeys(book_extras))
        logger.info("  ✓ Book-only 同步 %s 只: %s", len(all_codes), ",".join(all_codes))
    elif explicit:
        all_codes = list(dict.fromkeys(explicit))
        logger.info("  ✓ 指定代码同步 %s 只", len(all_codes))
    else:
        all_stocks, source = await qs.get_all_stocks()
        logger.info("  ✓ 全市场 %s 只 (来源: %s)", len(all_stocks), source)
        all_codes = [s["code"] for s in all_stocks]
        before = len(all_codes)
        all_codes = list(dict.fromkeys([*all_codes, *book_extras]))
        logger.info(
            "  ✓ 并入 Book OHLCV %s 只（债/行业ETF等），合计 %s → %s",
            len(book_extras),
            before,
            len(all_codes),
        )

    grand_ohlcv = 0
    grand_index = 0
    grand_fail = 0

    for freq in freqs:
        spec = dict(FREQ_SPEC[freq])
        if args.code_batch is not None:
            spec["code_batch"] = max(1, int(args.code_batch))
        if args.year_step is not None:
            spec["year_step"] = int(args.year_step)
            if int(args.year_step) > 0:
                spec["window"] = "year"
        if args.day_step is not None:
            spec["day_step"] = int(args.day_step)
            spec["window"] = "day"

        windows = _iter_windows(start, end, spec)
        if newest_first:
            windows = list(reversed(windows))

        if args.index_only:
            sync_index = True
        elif args.no_index:
            sync_index = False
        elif args.with_index:
            sync_index = True
        else:
            sync_index = bool(spec["sync_index_default"])

        o, i, f = await _sync_one_freq(
            freq,
            start=start,
            end=end,
            all_codes=all_codes,
            code_batch=max(1, int(spec["code_batch"])),
            windows=windows,
            pause=pause,
            sync_index=sync_index,
        )
        grand_ohlcv += o
        grand_index += i
        grand_fail += f

    if args.require_end_day_bars and "1d" in freqs and not args.index_only and not args.book_only and not args.codes:
        await _verify_end_day_bars(end)

    elapsed = (datetime.now() - t0).total_seconds()
    logger.info("=" * 50)
    logger.info("同步完成  freq=%s  耗时 %.1fs", ",".join(freqs), elapsed)
    logger.info("  ohlcv      : %s 行", grand_ohlcv)
    logger.info("  index ohlcv: %s 行", grand_index)
    logger.info("  失败批次   : %s", grand_fail)
    logger.info("=" * 50)

    close_storage()

    if grand_fail > 0:
        # 调用方（nightly_pipeline.py）必须能分清"今天确实没有新数据"和"同步
        # 失败没写入"——不能只看这里打了几行日志就认为同步"ok"。失败批次的
        # 股票当晚没有新行情，第二天策略层会悄悄读到过期数据而不自知。
        raise RuntimeError(
            f"sync_ohlcv 存在 {grand_fail} 个失败批次/指数，数据不完整"
        )
    return {"ohlcv_rows": grand_ohlcv, "index_rows": grand_index, "failed_batches": grand_fail}


if __name__ == "__main__":
    asyncio.run(main())
