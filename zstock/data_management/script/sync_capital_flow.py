"""
同步资金流到 zstock_capital_flow（stockdb → MongoDB）

落库约定与因子查询对齐：
  - period = L2_daily（DataQueryService 默认读这个 period）
  - main_net / xl_net / ... 单位：万元
  - turnover 优先用同日 OHLCV.amount（元），供合力因子分母使用

用法：
    python -m zstock.data_management.script.sync_capital_flow
    python -m zstock.data_management.script.sync_capital_flow --start 2026-11-01 --end 2026-11-12
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zstock.common.utils.common_utils import WAN_TO_YUAN
from zstock.data_management.query_service import COL_CAPITAL_FLOW, COL_OHLCV, PERIOD_L2_DAILY

logger = logging.getLogger(__name__)

DEFAULT_LOOKBACK_DAYS = 15
# 全市场资金流同步要求结束日至少落库多少只个股（正常约 5200 只，阈值保守取 1000，
# 与 sync_ohlcv.MIN_REQUIRED_END_DAY_STOCKS 同口径：拦住「写 0 条 + failed_batches=0」
# 的静默成功，同时容忍少量个股缺失）
MIN_REQUIRED_END_DAY_FLOW_ROWS = 1000
# 与 sync_ohlcv.py 对齐：stock_sdk 本身没有超时参数，这里只能在 asyncio 这
# 一侧设上限，避免本地 stockdb 服务卡住时这个协程（以及它共享的事件循环）
# 被无限期挂起。
STOCKDB_BATCH_TIMEOUT_SECONDS = float(os.environ.get("STOCKDB_BATCH_TIMEOUT_SECONDS", "120"))


async def _persist_capital_flow_bulk(df: pd.DataFrame) -> int:
    """批量 upsert 资金流。返回写入条数。

    必须走 ``get_database()``：Web 隔离任务注入的是 ContextVar 客户端，
    不能写 ``db_manager.mongo_db``（主循环客户端，会报不同 event loop）。
    """
    if df is None or df.empty:
        return 0
    from pymongo import UpdateOne
    from zstock.common.utils import db_utils as db_module

    await db_module.db_manager.init_mongodb()
    db = db_module.get_database()

    if "code" in df.columns and not pd.api.types.is_numeric_dtype(df["code"]):
        df = df.copy()
        df["code"] = df["code"].astype(str).str.zfill(6)

    now = datetime.now(timezone.utc)
    ops = []
    for record in df.to_dict(orient="records"):
        code = record.get("code")
        td = record.get("trade_date")
        period = record.get("period") or PERIOD_L2_DAILY
        if not code or not td:
            continue
        payload = {**record, "period": period, "updated_at": now}
        ops.append(
            UpdateOne(
                {"code": code, "trade_date": td, "period": period},
                {"$set": payload},
                upsert=True,
            )
        )
    if ops:
        await db[COL_CAPITAL_FLOW].bulk_write(ops, ordered=False)
    return len(ops)


async def _load_ohlcv_amount_map(
    codes: List[str],
    start: str,
    end: str,
) -> Dict[tuple, float]:
    """(code, trade_date) → amount（元）。"""
    from zstock.data_management.query_service import DataQueryService

    qs = DataQueryService()
    grouped = await qs.get_ohlcv_batch(codes, start, end, period="daily")
    out: Dict[tuple, float] = {}
    for code, frame in (grouped or {}).items():
        if frame is None or getattr(frame, "empty", True):
            continue
        for _, row in frame.iterrows():
            td = str(row.get("trade_date") or "")
            if not td:
                continue
            try:
                amt = float(row.get("amount") or 0.0)
            except (TypeError, ValueError):
                amt = 0.0
            if amt > 0:
                out[(str(code).zfill(6), td)] = amt
    return out


def _frames_to_df(
    frames: Dict[str, pd.DataFrame],
    amount_map: Optional[Dict[tuple, float]] = None,
) -> pd.DataFrame:
    """合并 turnover，并在这里才真正算 main_net_pct/main_net_ratio/
    xl_net_pct/xl_net_ratio——stockdb_utils.py::_local_flow_row 那一层拿不到
    turnover（当日 OHLCV 成交额），只能占位成 NaN；这一层把同日 OHLCV.amount
    并进来之后，才有分母可以真正算占比。2026-12-11 发现：之前这四个字段
    从没在这里补算过，一直停在 _local_flow_row 里查一个不存在的 stockdb
    字段算出来的假 0（见 _local_flow_row 的说明），用户直接浏览
    zstock_capital_flow 才发现。
    """
    parts: List[pd.DataFrame] = []
    amount_map = amount_map or {}
    for code, frame in frames.items():
        if frame is None or frame.empty:
            continue
        part = frame.copy()
        part["code"] = str(code).zfill(6)
        part["period"] = PERIOD_L2_DAILY
        if "turnover" not in part.columns:
            part["turnover"] = 0.0
        turnovers: List[float] = []
        main_ratios: List[float] = []
        main_pcts: List[float] = []
        xl_ratios: List[float] = []
        xl_pcts: List[float] = []
        for _, row in part.iterrows():
            key = (str(row["code"]).zfill(6), str(row.get("trade_date") or ""))
            turnover = float(amount_map.get(key, row.get("turnover") or 0.0) or 0.0)
            turnovers.append(turnover)
            # main_net/xl_net 落库单位是万元，换回元才能跟 turnover（OHLCV
            # amount，元）同单位算占比。turnover<=0（停牌/当日无成交/取不到
            # 对应 OHLCV）时占比本来就算不出来，用 NaN 不用 0.0——0.0 看起来
            # 像"真的没有资金流入"，会跟"今天没法算"混在一起。
            main_net_yuan = float(row.get("main_net") or 0.0) * WAN_TO_YUAN
            xl_net_yuan = float(row.get("xl_net") or 0.0) * WAN_TO_YUAN
            if turnover > 0:
                main_ratio = main_net_yuan / turnover
                xl_ratio = xl_net_yuan / turnover
            else:
                main_ratio = float("nan")
                xl_ratio = float("nan")
            main_ratios.append(main_ratio)
            xl_ratios.append(xl_ratio)
            main_pcts.append(main_ratio * 100.0 if main_ratio == main_ratio else float("nan"))
            xl_pcts.append(xl_ratio * 100.0 if xl_ratio == xl_ratio else float("nan"))
        part["turnover"] = turnovers
        part["main_net_ratio"] = main_ratios
        part["main_net_pct"] = main_pcts
        part["xl_net_ratio"] = xl_ratios
        part["xl_net_pct"] = xl_pcts
        parts.append(part)
    if not parts:
        return pd.DataFrame()
    return pd.concat(parts, ignore_index=True)


def _load_money_flow(codes: List[str], start: str, end: str) -> Dict[str, pd.DataFrame]:
    from zstock.common.utils.stockdb_utils import StockDbClient

    client = StockDbClient()
    client.connect()
    return client.get_money_flow(codes, start, end)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    today = datetime.now().strftime("%Y-%m-%d")
    default_start = (datetime.now() - timedelta(days=DEFAULT_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    parser = argparse.ArgumentParser(description="同步 zstock_capital_flow（stockdb → MongoDB）")
    parser.add_argument("--start", default=default_start, help=f"起始日期，默认 {default_start}")
    parser.add_argument("--end", default=today, help=f"结束日期，默认 {today}")
    parser.add_argument("--code-batch", type=int, default=80, help="每批股票数，默认 80")
    parser.add_argument("--sleep", type=float, default=0.2, help="批次间隔秒")
    parser.add_argument(
        "--require-end-day-flow",
        action="store_true",
        help="全市场资金流同步后校验结束日已写入足量个股记录（交易日才校验，供夜跑/盘后复盘启用）",
    )
    args, _ = parser.parse_known_args(argv)
    return args


async def _verify_end_day_flow(end: str) -> None:
    """交易日 end 必须有足量个股资金流入库，防止「写 0 条」静默成功。

    与 sync_ohlcv._verify_end_day_bars 同口径：先查 Mongo 已有条数，足量
    （补跑历史日/同日重复执行）直接放行、不碰交易日历；不足时仅交易日判失败，
    休市日与日历接口不可用时保守跳过，避免日历故障导致误报。
    """
    from zstock.common.utils import db_utils as db_module
    from zstock.common.utils.common_utils import trading_day_status_async

    db = db_module.get_database()
    n = await db[COL_CAPITAL_FLOW].count_documents({
        "trade_date": end,
        "period": PERIOD_L2_DAILY,
    })
    if n >= MIN_REQUIRED_END_DAY_FLOW_ROWS:
        return
    # 异步路径禁止直接调同步交易日历（akshare 无超时会卡住事件循环）
    if await trading_day_status_async(end) is not True:
        return
    raise RuntimeError(
        f"sync_capital_flow 交易日 {end} 资金流仅 {n} 条"
        f"（低于 {MIN_REQUIRED_END_DAY_FLOW_ROWS} 条）："
        "本地 stockdb 或上游数据源未发布当日资金流，不能按成功收口"
    )


async def sync_capital_flow_range(
    start: str,
    end: str,
    *,
    code_batch: int = 80,
    pause: float = 0.2,
    require_end_day_flow: bool = False,
) -> int:
    """从 stockdb 增量同步资金流，返回写入条数。"""
    from zstock.common.utils import db_utils as db_module
    from zstock.data_management.query_service import DataQueryService

    await db_module.db_manager.init_mongodb()
    qs = DataQueryService()
    await qs.ensure_indexes()

    all_stocks, source = await qs.get_all_stocks()
    all_codes = [s["code"] for s in all_stocks if s.get("code")]
    logger.info(f"资金流同步 {len(all_codes)} 只 ({source})  {start} ~ {end}")

    def _abort_checkpoint() -> None:
        try:
            from zstock.common.job_context import check_job_aborted

            check_job_aborted()
        except ImportError:
            return

    total = 0
    failed = 0
    n_batches = (len(all_codes) + code_batch - 1) // code_batch if all_codes else 0
    for bi, i in enumerate(range(0, len(all_codes), code_batch), 1):
        _abort_checkpoint()
        chunk = all_codes[i : i + code_batch]
        logger.info(f"  批 {bi}/{n_batches}  {chunk[0]}..{chunk[-1]} ({len(chunk)})")
        try:
            frames = await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(
                    None, _load_money_flow, chunk, start, end
                ),
                timeout=STOCKDB_BATCH_TIMEOUT_SECONDS,
            )
            amount_map = await _load_ohlcv_amount_map(chunk, start, end)
            df = _frames_to_df(frames, amount_map)
            written = await _persist_capital_flow_bulk(df)
            total += written
            logger.info(f"  写入 {written}  累计 {total}")
        except Exception as e:
            failed += 1
            logger.error(f"  批 {bi} 失败: {e}")
        if pause:
            await asyncio.sleep(pause)

    logger.info(f"资金流同步完成: 写入 {total}, 失败批 {failed}")
    if failed > 0:
        # 与 sync_ohlcv.py 对齐：批次失败不能被调用方（nightly_pipeline.py）
        # 当成"写入了 n 条就算 ok"——那样今天同步失败的股票，第二天读到的
        # 还是昨天的资金流，和"今天真的没有资金流数据"完全区分不开。
        raise RuntimeError(
            f"sync_capital_flow 存在 {failed}/{n_batches} 个失败批次，数据不完整（已写入 {total} 条）"
        )
    if require_end_day_flow:
        await _verify_end_day_flow(end)
    return total


async def main(argv: Optional[List[str]] = None) -> int:
    from zstock.common.logging_setup import setup_logging

    # 2026-12-11 去掉 stamped=False：和其它脚本（precompute_factors/
    # factor_evaluation 等）保持一致，统一成"每天一个日志文件"的约定。
    setup_logging(
        "sync_capital_flow",
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    args = _parse_args(argv)
    try:
        await sync_capital_flow_range(
            args.start,
            args.end,
            code_batch=max(1, int(args.code_batch)),
            pause=max(0.0, float(args.sleep)),
            require_end_day_flow=args.require_end_day_flow,
        )
        return 0
    finally:
        try:
            from zstock.common.utils import db_utils as db_module

            await db_module.db_manager.close_connections()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
