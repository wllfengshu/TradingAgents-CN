"""四类因子（市场 / 板块 / 龙头 / 合力）读写仓储（PostgreSQL）。

表结构见 ``db/schema/001_init.sql``。出参字段沿用历史文档口径（``trade_date``
为 ``"YYYY-MM-DD"`` 字符串；``factor_dragon.id`` / ``fundamental_holder.id`` 这类
代理键列不回传，旧文档本来也没有）。

写入口径统一为 ``NaN/Inf → NULL``；覆盖写语义
由唯一键 ON CONFLICT 承担：
- factor_market  : PK (trade_date)
- factor_sector  : PK (trade_date, sector_code)
- factor_dragon  : UNIQUE factor_dragon_key (trade_date, sector_code, code)
- factor_force   : PK (trade_date, code)
"""
from __future__ import annotations

import math
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence

from psycopg import sql as pgsql

from zstock.data_management.db.bulk import upsert_rows
from zstock.data_management.db.connection import (
    execute_many,
    fetch_all,
    fetch_one,
    run_sync,
)
from zstock.data_management.stores._common import convert_row, convert_rows

FACTOR_MARKET_COLUMNS: Sequence[str] = (
    "trade_date",
    "index_code",
    "index_name",
    "ma_window",
    "trend_gap",
)

FACTOR_SECTOR_COLUMNS: Sequence[str] = (
    "trade_date",
    "sector_code",
    "sector_name",
    "f21_rps_10d",
    "f21_rps_20d",
    "f21_rps_60d",
    "f22_main_flow",
    "f23_limit_up_density",
    "f24_max_consecutive",
    "f25_volume_slope_3d",
    "f25_volume_slope_5d",
    "f25_volume_slope_10d",
    "f26_volume_growth_5d",
    "f26_volume_growth_20d",
    "f27_new_high_ratio",
    "f28_consistency",
    "f29_sector_breadth",
    "f30_sector_concentration",
    "f41_sector_turnover_crowding",
)

FACTOR_DRAGON_COLUMNS: Sequence[str] = (
    "trade_date",
    "code",
    "stock_name",
    "sector_code",
    "f31b_rps_percentile",
    "f31_excess_return",
    "f31_excess_return_5d",
    "f31_excess_return_10d",
    "f31_excess_return_15d",
    "f31_excess_return_20d",
    "f32_amount",
    "f33_consecutive_boards",
    "f34_resonance_pct",
    "f34_resonance_pct_3d",
    "f34_resonance_pct_5d",
    "f34_resonance_pct_10d",
    "f35_bollinger_trend",
    "f35_bollinger_pass",
    "f36_identity_premium",
    "f37_relative_strength",
    "f38_turnover_anomaly",
    "f39_pb",
    "f40_holder_change",
    # P3/P4：仅计算存库、未接入打分（003_factor_dragon_alignment.sql 补列）
    "f42_drawdown_resilience",
    "lottery_upl",
    "imax_20d",
    "breakout_rate",
    "peer_avg_f42",
    "peer_dev_f42",
)

FACTOR_FORCE_COLUMNS: Sequence[str] = (
    "trade_date",
    "code",
    "stock_name",
    "sector_code",
    "fcoop1_main_net_ratio",
    "fcoop2_main_retail_ratio",
    "fcoop3_sustained_days",
    "fcoop3_sustained_days_3d",
    "fcoop3_sustained_days_5d",
    "fcoop3_sustained_days_10d",
    "fcoop4_turnover_quality",
    "fcoop5_main_flow_acceleration",
    "fcoop6_main_force_aggression",
    "fcoop7_super_large_net_ratio",
    "fcoop8_main_flow_trend_5d",
    "dragon_consistency_5d",
    "f_power_divergence",
    "f_main_force_persistence",
    "f_mean_reversion_signal",
    "longhu_board_bonus",
)


def _cols(columns: Sequence[str]) -> str:
    return ", ".join(columns)


# ---------------------------------------------------------------- 按日
def factor_market_one_sync(trade_date: str) -> Optional[Dict[str, Any]]:
    row = fetch_one(
        f"SELECT {_cols(FACTOR_MARKET_COLUMNS)} FROM factor_market WHERE trade_date = %s::date",
        (trade_date,),
    )
    return convert_row(row) if row else None


def factor_sector_rows_sync(trade_date: str) -> List[Dict[str, Any]]:
    rows = fetch_all(
        f"SELECT {_cols(FACTOR_SECTOR_COLUMNS)} FROM factor_sector "
        "WHERE trade_date = %s::date ORDER BY sector_code",
        (trade_date,),
    )
    return convert_rows(rows)


def factor_dragon_rows_sync(
    trade_date: str, sector_codes: Optional[Sequence[str]] = None
) -> List[Dict[str, Any]]:
    if sector_codes:
        rows = fetch_all(
            f"SELECT {_cols(FACTOR_DRAGON_COLUMNS)} FROM factor_dragon "
            "WHERE trade_date = %s::date AND sector_code = ANY(%s) "
            "ORDER BY sector_code, code, id",
            (trade_date, list(sector_codes)),
        )
    else:
        rows = fetch_all(
            f"SELECT {_cols(FACTOR_DRAGON_COLUMNS)} FROM factor_dragon "
            "WHERE trade_date = %s::date ORDER BY sector_code, code, id",
            (trade_date,),
        )
    return convert_rows(rows)


def factor_force_rows_sync(
    trade_date: str, codes: Optional[Sequence[str]] = None
) -> List[Dict[str, Any]]:
    if codes:
        rows = fetch_all(
            f"SELECT {_cols(FACTOR_FORCE_COLUMNS)} FROM factor_force "
            "WHERE trade_date = %s::date AND code = ANY(%s) ORDER BY code",
            (trade_date, list(codes)),
        )
    else:
        rows = fetch_all(
            f"SELECT {_cols(FACTOR_FORCE_COLUMNS)} FROM factor_force "
            "WHERE trade_date = %s::date ORDER BY code",
            (trade_date,),
        )
    return convert_rows(rows)


# ---------------------------------------------------------------- 区间（窗口）
def factor_range_sync(kind: str, start_date: str, end_date: str) -> List[Dict[str, Any]]:
    """按日期窗口取某类因子；kind ∈ {market, sector, dragon, force}。"""
    spec = {
        "market": (FACTOR_MARKET_COLUMNS, "factor_market", "trade_date"),
        "sector": (FACTOR_SECTOR_COLUMNS, "factor_sector", "trade_date, sector_code"),
        "dragon": (FACTOR_DRAGON_COLUMNS, "factor_dragon", "trade_date, sector_code, code, id"),
        "force": (FACTOR_FORCE_COLUMNS, "factor_force", "trade_date, code"),
    }[kind]
    columns, table, order = spec
    rows = fetch_all(
        f"SELECT {_cols(columns)} FROM {table} "
        f"WHERE trade_date >= %s::date AND trade_date <= %s::date ORDER BY {order}",
        (start_date, end_date),
    )
    return convert_rows(rows)


# ---------------------------------------------------------------- async 包装
async def factor_market_one(trade_date: str) -> Optional[Dict[str, Any]]:
    return await run_sync(factor_market_one_sync, trade_date)


async def factor_sector_rows(trade_date: str) -> List[Dict[str, Any]]:
    return await run_sync(factor_sector_rows_sync, trade_date)


async def factor_dragon_rows(
    trade_date: str, sector_codes: Optional[Sequence[str]] = None
) -> List[Dict[str, Any]]:
    return await run_sync(factor_dragon_rows_sync, trade_date, sector_codes)


async def factor_force_rows(
    trade_date: str, codes: Optional[Sequence[str]] = None
) -> List[Dict[str, Any]]:
    return await run_sync(factor_force_rows_sync, trade_date, codes)


async def factor_range(kind: str, start_date: str, end_date: str) -> List[Dict[str, Any]]:
    return await run_sync(factor_range_sync, kind, start_date, end_date)


def market_trade_dates_sync(start_date: str, end_date: str) -> List[str]:
    """factor_market 在区间内的交易日列表（升序；即真实交易日历）。"""
    rows = fetch_all(
        "SELECT DISTINCT trade_date FROM factor_market "
        "WHERE trade_date >= %s::date AND trade_date <= %s::date ORDER BY trade_date",
        (start_date, end_date),
    )
    out: List[str] = []
    for r in rows:
        d = r.get("trade_date")
        if isinstance(d, date):
            out.append(d.isoformat())
        elif d is not None:
            out.append(str(d)[:10])
    return out


async def market_trade_dates(start_date: str, end_date: str) -> List[str]:
    return await run_sync(market_trade_dates_sync, start_date, end_date)


# ============================================================ 交易日列表 / 面板查询
# table -> (全部列, 标的列名)
_FACTOR_TABLES = {
    "factor_market": (FACTOR_MARKET_COLUMNS, "trade_date"),
    "factor_sector": (FACTOR_SECTOR_COLUMNS, "sector_code"),
    "factor_dragon": (FACTOR_DRAGON_COLUMNS, "code"),
    "factor_force": (FACTOR_FORCE_COLUMNS, "code"),
}
# 非数值列（写入口径用）
_SECTOR_TEXT = frozenset({"trade_date", "sector_code", "sector_name"})
_STOCK_TEXT = frozenset({"trade_date", "code", "stock_name", "sector_code"})
_NON_FACTOR_FIELDS = frozenset(
    {"trade_date", "code", "sector_code", "stock_name", "sector_name", "index_code", "index_name"}
)


def _factor_table_spec(table: str) -> tuple:
    if table not in _FACTOR_TABLES:
        raise ValueError(f"未知因子表: {table}")
    return _FACTOR_TABLES[table]


def factor_trade_dates_sync(table: str, start_date: str, end_date: str) -> List[str]:
    """某因子表在区间内的交易日（去重升序）。"""
    _factor_table_spec(table)
    rows = fetch_all(
        f"SELECT DISTINCT trade_date FROM {table} "
        "WHERE trade_date >= %s::date AND trade_date <= %s::date ORDER BY trade_date",
        (start_date, end_date),
    )
    out: List[str] = []
    for r in rows:
        d = r.get("trade_date")
        if d is None:
            continue
        out.append(d.isoformat()[:10] if isinstance(d, date) else str(d)[:10])
    return out


def factor_panel_rows_sync(
    table: str,
    field: str,
    start_date: str,
    end_date: str,
    code_column: str = "code",
) -> List[Dict[str, Any]]:
    """因子面板原始行：`{trade_date, <code_column>, field, sector_code}`。

    替代旧 ``query_service.query(collection, {"trade_date": {"$gte","$lte"}},
    projection={"trade_date","<code>","field","sector_code"})``。
    """
    columns, _ = _factor_table_spec(table)
    if field in _NON_FACTOR_FIELDS or field not in columns:
        raise ValueError(f"{table} 无因子列: {field}")
    if code_column not in ("code", "sector_code") or code_column not in columns:
        raise ValueError(f"{table} 无标的列: {code_column}")
    rows = fetch_all(
        f"SELECT trade_date, {code_column}, {field}, sector_code FROM {table} "
        "WHERE trade_date >= %s::date AND trade_date <= %s::date "
        "ORDER BY trade_date",
        (start_date, end_date),
    )
    return convert_rows(rows)


async def factor_trade_dates(table: str, start_date: str, end_date: str) -> List[str]:
    return await run_sync(factor_trade_dates_sync, table, start_date, end_date)


async def factor_panel_rows(
    table: str,
    field: str,
    start_date: str,
    end_date: str,
    code_column: str = "code",
) -> List[Dict[str, Any]]:
    return await run_sync(
        factor_panel_rows_sync, table, field, start_date, end_date, code_column
    )


# ============================================================ 写入
# 入库口径与迁移脚本一致：NaN/Inf → NULL（PG 数值列不存 NaN，读到即 None）。
def _fnum(v: Any) -> Optional[float]:
    if v is None:
        return None
    if hasattr(v, "item"):
        try:
            v = v.item()
        except Exception:  # noqa: BLE001
            pass
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _text(v: Any) -> Optional[str]:
    return None if v is None else str(v)


def _int(v: Any) -> Optional[int]:
    f = _fnum(v)
    return None if f is None else int(round(f))


def _pack_doc(doc: Mapping[str, Any], columns: Sequence[str], text_fields: frozenset) -> tuple:
    row = []
    for c in columns:
        v = doc.get(c)
        if c in text_fields:
            row.append(_text(v)[:10] if c == "trade_date" and v is not None else _text(v))
        else:
            row.append(_fnum(v))
    return tuple(row)


def replace_factor_market_sync(doc: Mapping[str, Any]) -> int:
    """写一行市场因子（trade_date 主键，存在即整体覆盖）。"""
    td = _text(doc.get("trade_date"))
    if not td:
        raise ValueError("factor_market 文档缺 trade_date")
    row = (
        td[:10],
        _text(doc.get("index_code")),
        _text(doc.get("index_name")),
        _int(doc.get("ma_window", 120)),
        _fnum(doc.get("trend_gap")),
    )
    upsert_rows(
        "factor_market",
        FACTOR_MARKET_COLUMNS,
        [row],
        conflict_columns=("trade_date",),
    )
    return 1


def upsert_factor_sector_rows_sync(
    docs: Sequence[Mapping[str, Any]], *, batch_size: int = 1000
) -> int:
    """按 (trade_date, sector_code) 覆盖写板块因子。"""
    if not docs:
        return 0
    rows = [_pack_doc(d, FACTOR_SECTOR_COLUMNS, _SECTOR_TEXT) for d in docs]
    return upsert_rows(
        "factor_sector",
        FACTOR_SECTOR_COLUMNS,
        rows,
        conflict_columns=("trade_date", "sector_code"),
        batch_size=batch_size,
    )


def upsert_factor_dragon_rows_sync(
    docs: Sequence[Mapping[str, Any]], *, batch_size: int = 1000
) -> int:
    """按 (trade_date, sector_code, code) 覆盖写龙头因子（旧 ReplaceOne 同键语义）。"""
    if not docs:
        return 0
    rows = [_pack_doc(d, FACTOR_DRAGON_COLUMNS, _STOCK_TEXT) for d in docs]
    return upsert_rows(
        "factor_dragon",
        FACTOR_DRAGON_COLUMNS,
        rows,
        conflict_columns=("trade_date", "sector_code", "code"),
        batch_size=batch_size,
    )


def upsert_factor_force_rows_sync(
    docs: Sequence[Mapping[str, Any]], *, batch_size: int = 1000
) -> int:
    """按 (trade_date, code) 覆盖写合力因子。"""
    if not docs:
        return 0
    rows = [_pack_doc(d, FACTOR_FORCE_COLUMNS, _STOCK_TEXT) for d in docs]
    return upsert_rows(
        "factor_force",
        FACTOR_FORCE_COLUMNS,
        rows,
        conflict_columns=("trade_date", "code"),
        batch_size=batch_size,
    )


def set_factor_sector_field_sync(
    trade_date: str,
    field: str,
    values: Mapping[str, Any],
) -> int:
    """只更新某日若干板块的单个因子列（如 backfill_f41_crowding 补写 f41）。"""
    if field in _NON_FACTOR_FIELDS or field not in FACTOR_SECTOR_COLUMNS:
        raise ValueError(f"factor_sector 无因子列: {field}")
    if not values:
        return 0
    rows = [
        (_fnum(v), str(trade_date)[:10], str(sc)) for sc, v in values.items()
    ]
    stmt = pgsql.SQL(
        "UPDATE factor_sector SET {} = %s "
        "WHERE trade_date = %s::date AND sector_code = %s"
    ).format(pgsql.Identifier(field))
    return execute_many(stmt, rows)


async def replace_factor_market(doc: Mapping[str, Any]) -> int:
    return await run_sync(replace_factor_market_sync, doc)


async def upsert_factor_sector_rows(
    docs: Sequence[Mapping[str, Any]], *, batch_size: int = 1000
) -> int:
    return await run_sync(upsert_factor_sector_rows_sync, docs, batch_size=batch_size)


async def upsert_factor_dragon_rows(
    docs: Sequence[Mapping[str, Any]], *, batch_size: int = 1000
) -> int:
    return await run_sync(upsert_factor_dragon_rows_sync, docs, batch_size=batch_size)


async def upsert_factor_force_rows(
    docs: Sequence[Mapping[str, Any]], *, batch_size: int = 1000
) -> int:
    return await run_sync(upsert_factor_force_rows_sync, docs, batch_size=batch_size)


async def set_factor_sector_field(
    trade_date: str, field: str, values: Mapping[str, Any]
) -> int:
    return await run_sync(set_factor_sector_field_sync, trade_date, field, values)
