"""
同步龙虎榜到 zstock_lhb（stockdb → MongoDB）

数据源：stockdb 的 get_billboard_list()，不是 akshare/东方财富。

2026-12-09 验证过的接口形态（和 rd.get("资金流", ...) 这类走 127.0.0.1:7899
本地服务的接口不是一回事，get_billboard_list 本身另走一个远程地址，SDK 内部
处理，这里不需要关心）：

    get_billboard_list(stock_list=None, start_date=..., end_date=..., count=None)
    → 返回 "股票+上榜原因" 级别的记录列表（不是 DataFrame，字段取决于 SDK
      当天返回的实际类型，这里按 list[dict] 处理），形如：
        {"code": "000062", "day": "2026-12-07",
         "reason": "日涨幅偏离值达7%的证券",
         "buy_value": 521368842.61, "sell_value": 414836868.7,
         "net_value": 106531973.91}

同一只股票同一天可能因为命中多条"上榜原因"返回多行，这里按 (code, day)
把 buy_value / sell_value / net_value 累加合并成一条，再算出 net_buy_ratio
（净买额占买卖总额的比例）落库——这是 factors_force.py 的"龙虎榜加分"
因子唯一消费的派生字段，见那边 2026-12-09 的切换说明。

该接口不提供席位（营业部）级别明细，所以算不出"机构买入占比"这类更细的
信号，这是数据源本身的限制，不是这里没做。

落库唯一键是 (code, trade_date)：一只股票一天只应该有一条记录，重复同步
只会覆盖更新，不会堆出重复文档。

用法：
    python -m zstock.data_management.script.sync_lhb
    python -m zstock.data_management.script.sync_lhb --start 2026-12-01 --end 2026-12-09
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger(__name__)

COL_LHB = "zstock_lhb"

# get_billboard_list() 走的是远程接口，不是本机 7899 服务，网络延迟/限流比
# 本地资金流接口更明显，超时给宽一点。stock_sdk 本身不支持传超时参数，这里
# 只能在 asyncio 这一侧兜底，和 sync_ohlcv.py 的做法一致。
LHB_CALL_TIMEOUT_SECONDS = float(os.environ.get("LHB_CALL_TIMEOUT_SECONDS", "60"))


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _fetch_billboard_list(start: str, end: str) -> List[Dict[str, Any]]:
    """一次性拉取区间内全市场龙虎榜记录（同步阻塞调用）。

    复用 StockDbClient（和 sync_ohlcv.py/sync_capital_flow.py 用的是同一个
    连接封装），不在这里重新拼 sys.path / sdk.init，避免维护两套初始化逻辑。
    """
    from zstock.common.utils.stockdb_utils import StockDbClient

    client = StockDbClient()
    client.connect()
    return client.get_billboard_list(start, end)


def _aggregate_by_code_day(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同一 (code, day) 可能有多条"上榜原因"，累加买入/卖出/净额合并成一条。"""
    from zstock.common.utils.common_utils import normalize_code, normalize_date

    agg: Dict[tuple, Dict[str, Any]] = {}
    for row in rows:
        code = normalize_code(str(row.get("code") or ""))
        day = normalize_date(str(row.get("day") or row.get("trade_date") or ""))
        if not code or not day:
            continue
        buy = _to_float(row.get("buy_value"))
        sell = _to_float(row.get("sell_value"))
        net = _to_float(row.get("net_value"))
        key = (code, day)
        bucket = agg.setdefault(
            key, {"code": code, "trade_date": day, "buy_value": 0.0, "sell_value": 0.0, "net_value": 0.0, "reasons": []}
        )
        bucket["buy_value"] += buy or 0.0
        bucket["sell_value"] += sell or 0.0
        bucket["net_value"] += net or 0.0
        reason = row.get("reason")
        if reason:
            bucket["reasons"].append(str(reason))

    out: List[Dict[str, Any]] = []
    for bucket in agg.values():
        total = bucket["buy_value"] + bucket["sell_value"]
        bucket["net_buy_ratio"] = (bucket["net_value"] / total) if total > 0 else 0.0
        out.append(bucket)
    return out


def _to_float(value: Any) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None  # 过滤 NaN


async def _persist_lhb_bulk(docs: List[Dict]) -> int:
    """按 (code, trade_date) upsert。必须走 get_database()：Web 隔离任务注入
    的是 ContextVar 客户端，不能写 db_manager.mongo_db（见 sync_ohlcv.py 的
    同类说明）。"""
    if not docs:
        return 0
    from pymongo import UpdateOne
    from zstock.common.utils import db_utils as db_module

    await db_module.db_manager.init_mongodb()
    db = db_module.get_database()

    now = datetime.now(timezone.utc)
    ops = [
        UpdateOne(
            {"code": doc["code"], "trade_date": doc["trade_date"]},
            {"$set": {**doc, "updated_at": now}},
            upsert=True,
        )
        for doc in docs
    ]
    result = await db[COL_LHB].bulk_write(ops, ordered=False)
    return int(result.upserted_count + result.modified_count)


def _abort_checkpoint() -> None:
    try:
        from zstock.common.job_context import check_job_aborted

        check_job_aborted()
    except ImportError:
        return


async def sync_lhb_range(start: str, end: str) -> Dict[str, int]:
    """同步区间内的龙虎榜数据，返回 {written, total}。

    一次性拉取 + 一次性批量落库，不像资金流/行情同步那样分批——
    get_billboard_list 本身是一次区间查询返回全部结果，没有"按股票分批"的
    必要（它不是按股票代码单独请求的接口）。拉取失败直接向上抛出，让调用方
    （nightly_pipeline.py）能感知"今天的龙虎榜数据不完整"，不悄悄吞掉。
    """
    from zstock.common.utils import db_utils as db_module

    await db_module.db_manager.init_mongodb()
    _abort_checkpoint()

    logger.info("龙虎榜拉取 %s ~ %s", start, end)
    try:
        rows = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(None, _fetch_billboard_list, start, end),
            timeout=LHB_CALL_TIMEOUT_SECONDS,
        )
    except Exception as e:
        raise RuntimeError(f"龙虎榜拉取失败: {e}") from e

    docs = _aggregate_by_code_day(rows)
    logger.info("龙虎榜: %d 条原始记录 → 合并后 %d 个 (代码,日期)", len(rows), len(docs))

    written = await _persist_lhb_bulk(docs)
    logger.info("龙虎榜同步完成: 写入 %d / %d", written, len(docs))
    return {"written": written, "total": len(docs)}


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    default_lookback_days = 15
    today = _today()
    default_start = (datetime.now() - timedelta(days=default_lookback_days)).strftime("%Y-%m-%d")
    parser = argparse.ArgumentParser(description="同步 zstock_lhb（stockdb get_billboard_list → MongoDB）")
    parser.add_argument("--start", default=default_start, help=f"起始日期，默认 {default_start}")
    parser.add_argument("--end", default=today, help=f"结束日期，默认 {today}")
    args, _ = parser.parse_known_args(argv)
    return args


async def main(argv: Optional[List[str]] = None) -> int:
    from zstock.common.logging_setup import setup_logging

    # 2026-12-11 去掉 stamped=False：和其它脚本保持一致，统一成"每天一个
    # 日志文件"的约定。
    setup_logging(
        "sync_lhb",
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    args = _parse_args(argv)
    try:
        await sync_lhb_range(args.start, args.end)
        return 0
    finally:
        try:
            from zstock.common.utils import db_utils as db_module

            await db_module.db_manager.close_connections()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
