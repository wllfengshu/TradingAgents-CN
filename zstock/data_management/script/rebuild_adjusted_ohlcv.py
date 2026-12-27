"""在独立 schema 里按等比前复权重建日线，并补上退市股。不修改 public 里的任何数据。

    python -m zstock.data_management.script.rebuild_adjusted_ohlcv --schema rebuild --start 2018-01-01

之后用环境变量 PG_SCHEMA=rebuild 跑 precompute_factors / backtester，即可读写新表
（没有重建的表自动回落到 public）。确认无误后再决定是否切换到 public。
"""
from __future__ import annotations

import argparse
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from typing import Dict, List, Tuple

logger = logging.getLogger(__name__)

TABLES = ("ohlcv", "stock_info", "factor_market", "factor_sector", "factor_dragon", "factor_force")
# 距最新行情超过这么多天没有 K 线、且在退市表里，才认定为已退市（排除代码变更/长期停牌）
DELIST_GAP_DAYS = 20


def _delisted_codes(client) -> List[str]:
    from zstock.common.utils.common_utils import is_main_board

    rows = client._require().rd.get("退市", "*").do() or []
    codes = {str(r[1])[-6:] for r in rows if isinstance(r, (list, tuple)) and len(r) >= 2}
    return sorted(c for c in codes if is_main_board(c))


def _create_tables(conn, schema: str) -> None:
    from psycopg import sql

    sch = sql.Identifier(schema)
    exists = conn.execute(
        "SELECT count(*) FROM information_schema.schemata WHERE schema_name = %s", (schema,)
    ).fetchone()[0]
    if exists:
        raise SystemExit(f"schema {schema} 已存在，请换一个名字或先自行确认并删除")
    conn.execute(sql.SQL("CREATE SCHEMA {}").format(sch))
    for table in TABLES:
        conn.execute(
            sql.SQL("CREATE TABLE {}.{} (LIKE public.{} INCLUDING ALL)").format(
                sch, sql.Identifier(table), sql.Identifier(table)
            )
        )


def _load_code(code: str, start: str, end: str) -> Tuple[str, list]:
    from zstock.data_management.script.sync_ohlcv import _enrich_turnover_rate, _load_bars
    from zstock.data_management.stores.market_store import _ohlcv_record_row

    frame = _load_bars([code], start, end)
    if frame is None or frame.empty:
        return code, []
    frame = _enrich_turnover_rate(frame, [code])
    frame["period"] = "D"
    rows = (_ohlcv_record_row(r) for r in frame.to_dict(orient="records"))
    return code, [r for r in rows if r is not None]


def rebuild(schema: str, start: str, end: str, workers: int) -> Dict[str, int]:
    import psycopg
    from psycopg import sql

    from zstock.common.book_codes import MARKET_INDEXES, book_ohlcv_codes
    from zstock.common.config.strategy_config import load_strategy_params
    from zstock.common.utils.stockdb_utils import StockDbClient
    from zstock.data_management.db.connection import _pool_params
    from zstock.data_management.stores.market_store import OHLCV_COLUMNS

    if schema.lower() == "public" or not schema.replace("_", "").isalnum():
        raise SystemExit(f"schema 名不可用: {schema}")
    client = StockDbClient()
    client.connect()
    with psycopg.connect(**_pool_params()) as conn:
        _create_tables(conn, schema)
        sch = sql.Identifier(schema)
        listed = [r[0] for r in conn.execute("SELECT code FROM public.stock_info ORDER BY code")]
        indexes = list(MARKET_INDEXES)
        # 指数没有复权问题，原样复制
        conn.execute(
            sql.SQL(
                "INSERT INTO {}.ohlcv ({c}) SELECT {c} FROM public.ohlcv "
                "WHERE period = 'D' AND code = ANY(%s) AND trade_date >= %s::date"
            ).format(sch, c=sql.SQL(", ").join(map(sql.Identifier, OHLCV_COLUMNS))),
            (indexes, start),
        )
        conn.execute(
            sql.SQL("INSERT INTO {}.stock_info SELECT * FROM public.stock_info").format(sch)
        )
        conn.commit()

        delisted = _delisted_codes(client)
        book = [c for c in book_ohlcv_codes(load_strategy_params()) if c not in indexes]
        codes = sorted((set(listed) | set(book) | set(delisted)) - set(indexes))
        logger.info("重建 %s 只（其中退市表主板 %s 只） %s ~ %s", len(codes), len(delisted), start, end)

        copy_sql = sql.SQL("COPY {}.ohlcv ({}) FROM STDIN").format(
            sch, sql.SQL(", ").join(map(sql.Identifier, OHLCV_COLUMNS))
        )
        name_i, day_i = OHLCV_COLUMNS.index("name"), OHLCV_COLUMNS.index("trade_date")
        cutoff = datetime.strptime(end, "%Y-%m-%d") - timedelta(days=DELIST_GAP_DAYS)
        stats = {"codes": 0, "rows": 0, "empty": 0, "delisted": 0}
        dead = set(delisted)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            for lo in range(0, len(codes), 200):
                futures = [pool.submit(_load_code, c, start, end) for c in codes[lo : lo + 200]]
                for fut in as_completed(futures):
                    code, rows = fut.result()
                    if not rows:
                        stats["empty"] += 1
                        continue
                    with conn.cursor() as cur, cur.copy(copy_sql) as cp:
                        for row in rows:
                            cp.write_row(row)
                    stats["codes"] += 1
                    stats["rows"] += len(rows)
                    last = rows[-1]
                    if code in dead and last[day_i] < cutoff:
                        name = last[name_i] or ""
                        conn.execute(
                            sql.SQL(
                                "INSERT INTO {}.stock_info (code, name, is_mainboard, is_st, delist_date) "
                                "VALUES (%s, %s, TRUE, %s, %s) ON CONFLICT (code) "
                                "DO UPDATE SET delist_date = EXCLUDED.delist_date"
                            ).format(sch),
                            (code, name, "ST" in name.upper() or "退" in name, last[day_i].date()),
                        )
                        stats["delisted"] += 1
                conn.commit()
                logger.info("  %s/%s  累计 %s 行", min(lo + 200, len(codes)), len(codes), stats["rows"])
        conn.execute(sql.SQL("ANALYZE {}.ohlcv").format(sch))
    return stats


def main() -> None:
    from zstock.common.logging_setup import setup_logging

    setup_logging("rebuild_adjusted_ohlcv")
    parser = argparse.ArgumentParser(description="在独立 schema 重建等比前复权日线")
    parser.add_argument("--schema", default="rebuild")
    parser.add_argument("--start", default="2018-01-01")
    parser.add_argument("--end", default=datetime.now().strftime("%Y-%m-%d"))
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()
    logger.info("重建完成: %s", rebuild(args.schema, args.start, args.end, args.workers))


if __name__ == "__main__":
    main()
