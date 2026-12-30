"""行情 / 资金流 / 龙虎榜 / 股票元数据 / 板块 / 基本面 读仓储（PostgreSQL）。

表结构见 ``db/schema/001_init.sql``。入参约定：code 已是规范 6 位字符串、
日期已是 ``YYYY-MM-DD``（由 ``query_service`` 门面用 normalize_code /
normalize_date 归一后传入）；出参经 ``stores/_common.py`` 转为旧文档口径
（日期字符串、naive UTC 的 updated_at、NaN→None）。

``sector.stocks``：历史文档把成分股内嵌成数组，本层拆到 ``sector_members``；
这里用子查询 ``json_agg`` 重新拼回数组（``get_sector_list`` 的返回结构不变）。
"""
from __future__ import annotations

import math
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from psycopg.types.json import Jsonb

from zstock.data_management.db.bulk import upsert_rows
from zstock.data_management.db.connection import execute, fetch_all, fetch_one, run_sync
from zstock.data_management.db.session import transaction
from zstock.data_management.stores._common import convert_row, convert_rows

# 全字段（对应旧文档除 _id 外的全部键；preClose/suspendFlag 已按迁移口径改 snake_case）
OHLCV_COLUMNS: Sequence[str] = (
    "code",
    "trade_date",
    "period",
    "open",
    "high",
    "low",
    "close",
    "pre_close",
    "volume",
    "amount",
    "pct_chg",
    "turnover_rate",
    "turnover",
    "amplitude",
    "float_share",
    "suspend_flag",
    "name",
    "adj_factor",
)

# get_ohlcv_batch 的默认投影（与旧 _OHLCV_PROJECTION 字段集一致）
OHLCV_BATCH_COLUMNS: Sequence[str] = (
    "code",
    "trade_date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "pct_chg",
    "pre_close",
    "turnover_rate",
    "adj_factor",
)

CAPITAL_FLOW_COLUMNS: Sequence[str] = (
    "code",
    "trade_date",
    "period",
    "name",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "turnover",
    "main_net",
    "rsi1",
    "rsi2",
    "rsi3",
    "l_buy_amount",
    "l_buy_volume",
    "l_net",
    "l_sell_amount",
    "l_sell_volume",
    "m_buy_amount",
    "m_buy_volume",
    "m_net",
    "m_sell_amount",
    "m_sell_volume",
    "s_buy_amount",
    "s_buy_volume",
    "s_net",
    "s_sell_amount",
    "s_sell_volume",
    "xl_buy_amount",
    "xl_buy_volume",
    "xl_net",
    "xl_sell_amount",
    "xl_sell_volume",
    "main_net_ratio",
    "main_net_pct",
    "xl_net_ratio",
    "xl_net_pct",
    "main_buy_amount",
    "main_sell_amount",
    "updated_at",
)

LHB_COLUMNS: Sequence[str] = (
    "code",
    "trade_date",
    "buy_value",
    "sell_value",
    "net_value",
    "net_buy_ratio",
    "reasons",
    "updated_at",
)

STOCK_INFO_COLUMNS: Sequence[str] = (
    "code", "name", "is_mainboard", "is_st", "list_date", "delist_date", "updated_at",
)


def _safe_columns(columns: Optional[Sequence[str]], allowed: Sequence[str]) -> List[str]:
    """只允许白名单列名进 SQL（列名来自调用方投影，不能直接拼字符串）。"""
    if not columns:
        return list(allowed)
    picked = [c for c in columns if c in allowed]
    return picked or list(allowed)


# ============================================================ OHLCV
def ohlcv_rows_sync(
    code: str, period: str, start_date: str, end_date: str
) -> List[Dict[str, Any]]:
    """单只股票某周期 [start_date, end_date] 全字段行情，按 trade_date 升序。"""
    cols = ", ".join(OHLCV_COLUMNS)
    rows = fetch_all(
        f"SELECT {cols} FROM ohlcv WHERE code = %s AND period = %s "
        "AND trade_date >= %s::date AND trade_date < (%s::date + 1) ORDER BY trade_date",
        (code, period, start_date, end_date),
    )
    return convert_rows(rows)


def ohlcv_batch_chunk_sync(
    codes: Sequence[str],
    period: str,
    start_date: str,
    end_date: str,
    columns: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """一批股票 + 一个日期窗口的行情投影，按 (code, trade_date) 升序。"""
    if not codes:
        return []
    cols = ", ".join(_safe_columns(columns, OHLCV_BATCH_COLUMNS))
    rows = fetch_all(
        f"SELECT {cols} FROM ohlcv WHERE code = ANY(%s) AND period = %s "
        "AND trade_date >= %s::date AND trade_date < (%s::date + 1) "
        "ORDER BY code, trade_date",
        (list(codes), period, start_date, end_date),
    )
    return convert_rows(rows)


# ============================================================ 交易日期
def latest_trade_date_sync(period: str = "D", before: Optional[str] = None) -> str:
    """全市场最新行情日（``YYYY-MM-DD``）；before 给定时只取严格早于该日的行情。"""
    if before:
        row = fetch_one(
            "SELECT trade_date FROM ohlcv WHERE period = %s AND trade_date < %s::date "
            "ORDER BY trade_date DESC LIMIT 1",
            (period, str(before)[:10]),
        )
    else:
        row = fetch_one(
            "SELECT trade_date FROM ohlcv WHERE period = %s ORDER BY trade_date DESC LIMIT 1",
            (period,),
        )
    if not row or row.get("trade_date") is None:
        return ""
    v = row["trade_date"]
    return v.isoformat()[:10] if hasattr(v, "isoformat") else str(v)[:10]


def latest_trade_date_on_or_before_sync(
    day: Optional[str] = None, period: str = "D", code: Optional[str] = None
) -> str:
    """最新行情日（含 day 当日）；code 给定时只看该代码（如指数 399300），否则全市场。"""
    clauses = ["period = %s"]
    params: List[Any] = [period]
    if code:
        clauses.append("code = %s")
        params.append(code)
    if day:
        clauses.append("trade_date < (%s::date + 1)")
        params.append(str(day)[:10])
    row = fetch_one(
        f"SELECT trade_date FROM ohlcv WHERE {' AND '.join(clauses)} ORDER BY trade_date DESC LIMIT 1",
        params,
    )
    if not row or row.get("trade_date") is None:
        return ""
    v = row["trade_date"]
    return v.isoformat()[:10] if hasattr(v, "isoformat") else str(v)[:10]


def ohlcv_series_sync(
    code: str, period: str = "D", columns: Sequence[str] = ("trade_date", "close")
) -> List[Dict[str, Any]]:
    """单只股票某周期全历史投影（按 trade_date 升序；列名走 OHLCV 白名单）。"""
    cols = ", ".join(_safe_columns(columns, OHLCV_COLUMNS))
    rows = fetch_all(
        f"SELECT {cols} FROM ohlcv WHERE code = %s AND period = %s ORDER BY trade_date",
        (code, period),
    )
    return convert_rows(rows)


def traded_codes_sync(start_date: str, end_date: Optional[str], period: str) -> List[str]:
    """区间内有行情的代码（去重）；end_date 为空表示只看 start_date 当天。"""
    if end_date is None:
        rows = fetch_all(
            "SELECT DISTINCT code FROM ohlcv WHERE period = %s "
            "AND trade_date >= %s::date AND trade_date < (%s::date + 1)",
            (period, start_date, start_date),
        )
    else:
        rows = fetch_all(
            "SELECT DISTINCT code FROM ohlcv WHERE period = %s "
            "AND trade_date >= %s::date AND trade_date < (%s::date + 1)",
            (period, start_date, end_date),
        )
    return [str(r["code"]) for r in rows if r.get("code")]


def trade_dates_sync(start_date: str, end_date: str, period: str = "D") -> List[str]:
    """区间内有行情的交易日（去重升序）；走 (period, trade_date) 索引。"""
    rows = fetch_all(
        "SELECT DISTINCT trade_date FROM ohlcv WHERE period = %s "
        "AND trade_date >= %s::date AND trade_date < (%s::date + 1) "
        "ORDER BY trade_date",
        (period, start_date, end_date),
    )
    out: List[str] = []
    for r in rows:
        v = r.get("trade_date")
        if v is None:
            continue
        out.append(v.isoformat()[:10] if hasattr(v, "isoformat") else str(v)[:10])
    return out


# ============================================================ 股票元数据
def stock_info_sync(code: str) -> Optional[Dict[str, Any]]:
    row = fetch_one(
        f"SELECT {', '.join(STOCK_INFO_COLUMNS)} FROM stock_info WHERE code = %s", (code,)
    )
    return convert_row(row) if row else None


def all_stocks_sync() -> List[Dict[str, Any]]:
    rows = fetch_all(
        f"SELECT {', '.join(STOCK_INFO_COLUMNS)} FROM stock_info ORDER BY code"
    )
    return convert_rows(rows)


def stock_names_sync(codes: Sequence[str]) -> Dict[str, str]:
    """按代码批量取展示名（先 stock_info.name，缺失时回退 ohlcv 最新非空 name）。

    返回 ``{code: name}``，只包含查到名字的代码。
    """
    wanted = [str(c) for c in codes if c]
    if not wanted:
        return {}
    out: Dict[str, str] = {}
    for r in fetch_all(
        "SELECT code, name FROM stock_info WHERE code = ANY(%s) AND COALESCE(name, '') <> ''",
        (wanted,),
    ):
        out[str(r["code"])] = str(r["name"]).strip()
    missing = [c for c in wanted if c not in out]
    if missing:
        rows = fetch_all(
            "SELECT DISTINCT ON (code) code, name FROM ohlcv "
            "WHERE code = ANY(%s) AND COALESCE(name, '') <> '' "
            "ORDER BY code, trade_date DESC",
            (missing,),
        )
        for r in rows:
            out[str(r["code"])] = str(r["name"]).strip()
    return out


# ============================================================ 资金流
def capital_flow_one_sync(
    code: str, trade_date: str, period: str
) -> Optional[Dict[str, Any]]:
    row = fetch_one(
        f"SELECT {', '.join(CAPITAL_FLOW_COLUMNS)} FROM capital_flow "
        "WHERE code = %s AND trade_date = %s::date AND period = %s",
        (code, trade_date, period),
    )
    return convert_row(row) if row else None


def capital_flow_rows_sync(
    codes: Sequence[str],
    period: str,
    start_date: str,
    end_date: str,
    *,
    columns: Optional[Sequence[str]] = None,
    descending: bool = False,
) -> List[Dict[str, Any]]:
    """多只股票资金流区间投影，按 (code, trade_date ASC|DESC) 排序。"""
    if not codes:
        return []
    cols = ", ".join(_safe_columns(columns, CAPITAL_FLOW_COLUMNS))
    order = "code, trade_date DESC" if descending else "code, trade_date"
    rows = fetch_all(
        f"SELECT {cols} FROM capital_flow WHERE code = ANY(%s) AND period = %s "
        f"AND trade_date >= %s::date AND trade_date <= %s::date ORDER BY {order}",
        (list(codes), period, start_date, end_date),
    )
    return convert_rows(rows)


# ============================================================ 龙虎榜
def lhb_one_sync(code: str, trade_date: str) -> Optional[Dict[str, Any]]:
    row = fetch_one(
        f"SELECT {', '.join(LHB_COLUMNS)} FROM lhb WHERE code = %s AND trade_date = %s::date",
        (code, trade_date),
    )
    return convert_row(row) if row else None


def lhb_rows_sync(
    codes: Sequence[str],
    start_date: str,
    end_date: str,
    *,
    descending: bool = False,
) -> List[Dict[str, Any]]:
    if not codes:
        return []
    order = "trade_date DESC" if descending else "trade_date"
    rows = fetch_all(
        f"SELECT {', '.join(LHB_COLUMNS)} FROM lhb WHERE code = ANY(%s) "
        f"AND trade_date >= %s::date AND trade_date <= %s::date ORDER BY {order}",
        (list(codes), start_date, end_date),
    )
    return convert_rows(rows)


# ============================================================ 板块
_SECTOR_LIST_SQL = """
SELECT s.sector_code,
       s.sector_name,
       s.sector_type,
       COALESCE(
           (SELECT json_agg(m.code ORDER BY m.code)
              FROM sector_members m
             WHERE m.sector_code = s.sector_code AND m.source = s.source),
           '[]'::json
       ) AS stocks
  FROM sector s
 WHERE s.source = %s
   AND s.sector_code LIKE %s
 ORDER BY s.sector_code
 LIMIT %s
"""


def _like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def sector_list_sync(
    prefix: Optional[str], source: str = "xtquant", limit: int = 10000
) -> List[Dict[str, Any]]:
    """板块列表（含成分股数组 ``stocks``）；prefix 为空返回该源全部板块。"""
    pattern = _like_prefix(prefix) if prefix else "%"
    rows = fetch_all(_SECTOR_LIST_SQL, (source, pattern, int(limit)))
    return [dict(r) for r in rows]


def sector_members_sync(sector_code: str, source: str = "xtquant") -> Optional[List[str]]:
    """单个板块成分股代码列表；板块不存在或为空返回 None（由门面抛 ValueError）。"""
    row = fetch_one(
        "SELECT array_agg(code ORDER BY code) AS codes FROM sector_members "
        "WHERE sector_code = %s AND source = %s",
        (sector_code, source),
    )
    codes = (row or {}).get("codes")
    if not codes:
        return None
    return [str(c) for c in codes]


def sector_members_batch_sync(
    sector_codes: Sequence[str], source: str = "xtquant"
) -> Dict[str, List[str]]:
    """多个板块的成分股，返回 {sector_code: [codes]}（只含有成分股的板块）。"""
    if not sector_codes:
        return {}
    rows = fetch_all(
        "SELECT sector_code, array_agg(code ORDER BY code) AS codes FROM sector_members "
        "WHERE sector_code = ANY(%s) AND source = %s GROUP BY sector_code",
        (list(sector_codes), source),
    )
    out: Dict[str, List[str]] = {}
    for r in rows:
        codes = r.get("codes") or []
        if codes:
            out[str(r["sector_code"])] = [str(c) for c in codes]
    return out


# ============================================================ 基本面
def pershare_rows_sync(asof_date: Optional[str] = None) -> List[Dict[str, Any]]:
    """每股指标（bps 非空）；asof_date 给定时只取 ann_date <= asof。"""
    if asof_date:
        rows = fetch_all(
            "SELECT code, ann_date, bps FROM fundamental_pershare "
            "WHERE bps IS NOT NULL AND ann_date <= %s::date ORDER BY ann_date, code",
            (asof_date,),
        )
    else:
        rows = fetch_all(
            "SELECT code, ann_date, bps FROM fundamental_pershare "
            "WHERE bps IS NOT NULL ORDER BY code, ann_date"
        )
    return convert_rows(rows)


_PERSHARE_METRICS = frozenset(
    {"bps", "eps", "roe", "rev_growth", "profit_growth", "debt_ratio", "gross_margin"}
)


def pershare_field_rows_sync(
    field: str, asof_date: Optional[str] = None
) -> List[Dict[str, Any]]:
    """每股指标某字段非空的行（code, ann_date, <field>）；可选 ann_date <= asof。"""
    if field not in _PERSHARE_METRICS:
        raise ValueError(f"fundamental_pershare 无字段: {field}")
    if asof_date:
        rows = fetch_all(
            f"SELECT code, ann_date, {field} FROM fundamental_pershare "
            f"WHERE {field} IS NOT NULL AND ann_date <= %s::date ORDER BY ann_date, code",
            (asof_date,),
        )
    else:
        rows = fetch_all(
            f"SELECT code, ann_date, {field} FROM fundamental_pershare "
            f"WHERE {field} IS NOT NULL ORDER BY code, ann_date"
        )
    return convert_rows(rows)


def holder_rows_sync(asof_date: Optional[str] = None) -> List[Dict[str, Any]]:
    """股东户数历史；asof_date 给定时只取 ann_date <= asof。"""
    if asof_date:
        rows = fetch_all(
            "SELECT code, ann_date, end_date, shareholder FROM fundamental_holder "
            "WHERE ann_date <= %s::date ORDER BY end_date, code",
            (asof_date,),
        )
    else:
        rows = fetch_all(
            "SELECT code, ann_date, end_date, shareholder FROM fundamental_holder "
            "ORDER BY code, end_date"
        )
    return convert_rows(rows)


# ============================================================ 写入（同步脚本用）
# 入库口径：NaN/Inf → NULL，数值列 float，
# ohlcv.trade_date 用 naive datetime（timestamp），capital_flow.trade_date 用 date。
# 入参是「旧文档形态」的 dict（可带 preClose/suspendFlag 这类原始键名）。


def _num(v: Any) -> Optional[float]:
    """任意值 → 有限 float；None/NaN/Inf/无法转换 → None。"""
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


def _int(v: Any) -> Optional[int]:
    f = _num(v)
    return None if f is None else int(f)


def _txt(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    s = str(v).strip()
    return s or None


def _day10(v: Any) -> Optional[str]:
    """日期值 → 'YYYY-MM-DD'。"""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    if isinstance(v, date):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    return s[:10] if len(s) >= 10 else None


def _ohlcv_ts(v: Any) -> Optional[datetime]:
    """ohlcv.trade_date（timestamp 列）：日线补 00:00:00，分钟线保留时分秒。"""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=None) if v.tzinfo is not None else v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    s = str(v).strip().replace("T", " ")
    if not s:
        return None
    for fmt, width in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(s[:width], fmt)
        except ValueError:
            continue
    return None


def _utc_ts(v: Any) -> Optional[datetime]:
    """时间戳列（timestamptz）：naive 按迁移口径视为 UTC 补 +00，aware 原样。"""
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip().replace("T", " ")
        if not s:
            return None
        try:
            v = datetime.fromisoformat(s)
        except ValueError:
            return None
    if isinstance(v, date) and not isinstance(v, datetime):
        v = datetime(v.year, v.month, v.day)
    if isinstance(v, datetime):
        # naive 按迁移口径视为 UTC（旧库 naive datetime 即 UTC）
        return v if v.tzinfo is not None else v.replace(tzinfo=timezone.utc)
    return None


def _ohlcv_record_row(rec: Dict[str, Any]) -> Optional[tuple]:
    ts = _ohlcv_ts(rec.get("trade_date"))
    code = _txt(rec.get("code"))
    period = _txt(rec.get("period"))
    if ts is None or not code or not period:
        return None
    pre = rec.get("pre_close") if rec.get("pre_close") is not None else rec.get("preClose")
    susp = rec.get("suspend_flag") if rec.get("suspend_flag") is not None else rec.get("suspendFlag")
    return (
        code,
        ts,
        period,
        _num(rec.get("open")),
        _num(rec.get("high")),
        _num(rec.get("low")),
        _num(rec.get("close")),
        _num(pre),
        _num(rec.get("volume")),
        _num(rec.get("amount")),
        _num(rec.get("pct_chg")),
        _num(rec.get("turnover_rate")),
        _num(rec.get("turnover")),
        _num(rec.get("amplitude")),
        _num(rec.get("float_share")),
        _int(susp),
        _txt(rec.get("name")),
        _num(rec.get("adj_factor")),
    )


def upsert_ohlcv_records_sync(records: Sequence[Dict[str, Any]], *, batch_size: int = 5000) -> int:
    """行情批量 upsert（主键 code+trade_date+period）；返回尝试写入的记录数。"""
    rows = [r for r in (_ohlcv_record_row(x) for x in records or []) if r is not None]
    if not rows:
        return 0
    upsert_rows(
        "ohlcv",
        OHLCV_COLUMNS,
        rows,
        conflict_columns=("code", "trade_date", "period"),
        batch_size=batch_size,
    )
    return len(rows)


def scale_ohlcv_history_sync(code: str, before: str, ratio: float) -> int:
    """新除权后把 before 之前的日线整体乘 ratio（价格和 adj_factor 同步缩放，原始价不变）。"""
    if not ratio > 0:
        raise ValueError(f"{code} 复权比例无效: {ratio}")
    k = float(ratio)
    return execute(
        "UPDATE ohlcv SET open=open*%s, high=high*%s, low=low*%s, close=close*%s, "
        "pre_close=pre_close*%s, adj_factor=adj_factor*%s "
        "WHERE code=%s AND period='D' AND trade_date < %s::date AND adj_factor IS NOT NULL",
        (k, k, k, k, k, k, code, before),
    )


def last_adj_factor_before_sync(
    codes: Sequence[str], before: str
) -> Dict[str, Dict[str, Any]]:
    """每只代码 before 之前最后一根日线的 adj_factor，及库里最早日线日期。"""
    rows = fetch_all(
        "SELECT c.code, l.adj_factor, f.first_day FROM unnest(%s::text[]) AS c(code) "
        "CROSS JOIN LATERAL (SELECT adj_factor FROM ohlcv o WHERE o.code = c.code "
        "  AND o.period = 'D' AND o.trade_date < %s::date ORDER BY o.trade_date DESC LIMIT 1) l "
        "CROSS JOIN LATERAL (SELECT min(o.trade_date) AS first_day FROM ohlcv o "
        "  WHERE o.code = c.code AND o.period = 'D') f",
        (list(codes), before),
    )
    return {
        str(r["code"]): {"adj_factor": r["adj_factor"], "first_day": _day10(r["first_day"])}
        for r in rows
    }


async def scale_ohlcv_history(code: str, before: str, ratio: float) -> int:
    return await run_sync(scale_ohlcv_history_sync, code, before, ratio)


async def last_adj_factor_before(codes: Sequence[str], before: str) -> Dict[str, Dict[str, Any]]:
    return await run_sync(last_adj_factor_before_sync, codes, before)


def count_ohlcv_day_sync(
    trade_date: str, period: str = "D", *, exclude_codes: Sequence[str] = ()
) -> int:
    """某交易日某周期已入库的行情条数（可排除指数等代码，供同步后校验用）。"""
    row = fetch_one(
        "SELECT count(*) AS n FROM ohlcv "
        "WHERE period = %s AND trade_date >= %s::date AND trade_date < (%s::date + 1) "
        "AND NOT (code = ANY(%s::text[]))",
        (period, trade_date, trade_date, list(exclude_codes or [])),
    )
    return int((row or {}).get("n") or 0)


def _capflow_record_row(rec: Dict[str, Any], *, default_period: Optional[str] = None) -> Optional[tuple]:
    td = _day10(rec.get("trade_date"))
    code = _txt(rec.get("code"))
    period = _txt(rec.get("period")) or default_period
    if not td or not code or not period:
        return None
    # CAPITAL_FLOW_COLUMNS = code, trade_date, period, name, <数值列...>, updated_at
    vals: List[Any] = [code, td, period, _txt(rec.get("name"))]
    for col in CAPITAL_FLOW_COLUMNS[4:-1]:
        vals.append(_num(rec.get(col)))
    vals.append(_utc_ts(rec.get("updated_at")))
    return tuple(vals)


def upsert_capital_flow_records_sync(
    records: Sequence[Dict[str, Any]], *, default_period: Optional[str] = None, batch_size: int = 2000
) -> int:
    """资金流批量 upsert（主键 code+trade_date+period）。

    含 4 个派生占比列 main_net_ratio / main_net_pct / xl_net_ratio / xl_net_pct
    （由 sync_capital_flow._frames_to_df 合并 turnover 后计算；表列见 001/004，
    缺失/NaN 一律写 NULL）。
    """
    rows = [
        r
        for r in (_capflow_record_row(x, default_period=default_period) for x in records or [])
        if r is not None
    ]
    if not rows:
        return 0
    upsert_rows(
        "capital_flow",
        CAPITAL_FLOW_COLUMNS,
        rows,
        conflict_columns=("code", "trade_date", "period"),
        batch_size=batch_size,
    )
    return len(rows)


def count_capital_flow_day_sync(trade_date: str, period: Optional[str] = None) -> int:
    """某交易日已入库的资金流条数（period 为空时不限周期，供同步后校验用）。"""
    if period:
        row = fetch_one(
            "SELECT count(*) AS n FROM capital_flow WHERE trade_date = %s::date AND period = %s",
            (trade_date, period),
        )
    else:
        row = fetch_one(
            "SELECT count(*) AS n FROM capital_flow WHERE trade_date = %s::date",
            (trade_date,),
        )
    return int((row or {}).get("n") or 0)


def _lhb_record_row(rec: Dict[str, Any]) -> Optional[tuple]:
    code = _txt(rec.get("code"))
    td = _day10(rec.get("trade_date"))
    if not code or not td:
        return None
    reasons = rec.get("reasons")
    if reasons is None:
        reasons = []
    if not isinstance(reasons, (list, dict)):
        reasons = [str(reasons)]
    return (
        code,
        td,
        _num(rec.get("buy_value")),
        _num(rec.get("sell_value")),
        _num(rec.get("net_value")),
        _num(rec.get("net_buy_ratio")),
        Jsonb(reasons),
        _utc_ts(rec.get("updated_at")),
    )


def upsert_lhb_records_sync(records: Sequence[Dict[str, Any]], *, batch_size: int = 2000) -> int:
    """龙虎榜批量 upsert（主键 code+trade_date）；reasons 走 jsonb。"""
    rows = [r for r in (_lhb_record_row(x) for x in records or []) if r is not None]
    if not rows:
        return 0
    upsert_rows(
        "lhb",
        LHB_COLUMNS,
        rows,
        conflict_columns=("code", "trade_date"),
        batch_size=batch_size,
    )
    return len(rows)


_SECTOR_UPSERT_SQL = """
INSERT INTO sector (sector_code, source, sector_name, sector_type, sector_group,
                    category, raw_key, stocks_updated_at, updated_at)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (sector_code, source) DO UPDATE SET
    sector_name = EXCLUDED.sector_name,
    sector_type = EXCLUDED.sector_type,
    sector_group = EXCLUDED.sector_group,
    category = EXCLUDED.category,
    raw_key = EXCLUDED.raw_key,
    stocks_updated_at = EXCLUDED.stocks_updated_at,
    updated_at = EXCLUDED.updated_at
"""

_SECTOR_MEMBER_INSERT_SQL = (
    "INSERT INTO sector_members (sector_code, source, code) VALUES (%s, %s, %s) "
    "ON CONFLICT (sector_code, source, code) DO NOTHING"
)


def replace_sector_source_sync(source: str, docs: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """按数据源整体替换板块快照（一个事务内完成，其它 source 的板块不受影响）。

    对应旧实现：bulk upsert 本源的板块 + 删除本源已不存在的旧板块（级联删成员）
    + 成员表按本源重建。返回 ``{"written", "deleted_stale", "members"}``。
    """
    sector_rows: List[tuple] = []
    member_rows: List[tuple] = []
    codes: List[str] = []
    for d in docs or []:
        sc = _txt(d.get("sector_code"))
        if not sc:
            continue
        codes.append(sc)
        sector_rows.append(
            (
                sc,
                source,
                _txt(d.get("sector_name")),
                _txt(d.get("sector_type")),
                _txt(d.get("sector_group")),
                _txt(d.get("category")),
                _txt(d.get("raw_key")),
                _utc_ts(d.get("stocks_updated_at")),
                _utc_ts(d.get("updated_at")),
            )
        )
        seen: set = set()
        for c in d.get("stocks") or []:
            cc = _txt(c)
            if cc and cc not in seen:
                seen.add(cc)
                member_rows.append((sc, source, cc))
    if not sector_rows:
        return {"written": 0, "deleted_stale": 0, "members": 0}
    deleted = 0
    with transaction() as conn:
        with conn.cursor() as cur:
            cur.executemany(_SECTOR_UPSERT_SQL, sector_rows)
            cur.execute(
                "DELETE FROM sector WHERE source = %s AND NOT (sector_code = ANY(%s))",
                (source, codes),
            )
            deleted = int(cur.rowcount or 0)
            cur.execute(
                "DELETE FROM sector_members WHERE source = %s AND sector_code = ANY(%s)",
                (source, codes),
            )
            if member_rows:
                cur.executemany(_SECTOR_MEMBER_INSERT_SQL, member_rows)
    return {"written": len(sector_rows), "deleted_stale": deleted, "members": len(member_rows)}


# ============================================================ async 包装
async def ohlcv_rows(code: str, period: str, start_date: str, end_date: str) -> List[Dict[str, Any]]:
    return await run_sync(ohlcv_rows_sync, code, period, start_date, end_date)


async def ohlcv_batch_chunk(
    codes: Sequence[str],
    period: str,
    start_date: str,
    end_date: str,
    columns: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    return await run_sync(ohlcv_batch_chunk_sync, codes, period, start_date, end_date, columns)


async def traded_codes(start_date: str, end_date: Optional[str], period: str) -> List[str]:
    return await run_sync(traded_codes_sync, start_date, end_date, period)


async def latest_trade_date(period: str = "D", before: Optional[str] = None) -> str:
    return await run_sync(latest_trade_date_sync, period, before)


async def ohlcv_series(
    code: str, period: str = "D", columns: Sequence[str] = ("trade_date", "close")
) -> List[Dict[str, Any]]:
    return await run_sync(ohlcv_series_sync, code, period, columns)


async def latest_trade_date_on_or_before(
    day: Optional[str] = None, period: str = "D", code: Optional[str] = None
) -> str:
    return await run_sync(latest_trade_date_on_or_before_sync, day, period, code)


async def trade_dates(start_date: str, end_date: str, period: str = "D") -> List[str]:
    return await run_sync(trade_dates_sync, start_date, end_date, period)


async def stock_info(code: str) -> Optional[Dict[str, Any]]:
    return await run_sync(stock_info_sync, code)


async def all_stocks() -> List[Dict[str, Any]]:
    return await run_sync(all_stocks_sync)


async def stock_names(codes: Sequence[str]) -> Dict[str, str]:
    return await run_sync(stock_names_sync, codes)


async def capital_flow_one(code: str, trade_date: str, period: str) -> Optional[Dict[str, Any]]:
    return await run_sync(capital_flow_one_sync, code, trade_date, period)


async def capital_flow_rows(
    codes: Sequence[str],
    period: str,
    start_date: str,
    end_date: str,
    *,
    columns: Optional[Sequence[str]] = None,
    descending: bool = False,
) -> List[Dict[str, Any]]:
    return await run_sync(
        capital_flow_rows_sync,
        codes,
        period,
        start_date,
        end_date,
        columns=columns,
        descending=descending,
    )


async def lhb_one(code: str, trade_date: str) -> Optional[Dict[str, Any]]:
    return await run_sync(lhb_one_sync, code, trade_date)


async def lhb_rows(
    codes: Sequence[str], start_date: str, end_date: str, *, descending: bool = False
) -> List[Dict[str, Any]]:
    return await run_sync(lhb_rows_sync, codes, start_date, end_date, descending=descending)


async def sector_list(
    prefix: Optional[str], source: str = "xtquant", limit: int = 10000
) -> List[Dict[str, Any]]:
    return await run_sync(sector_list_sync, prefix, source, limit)


async def sector_members(sector_code: str, source: str = "xtquant") -> Optional[List[str]]:
    return await run_sync(sector_members_sync, sector_code, source)


async def sector_members_batch(
    sector_codes: Sequence[str], source: str = "xtquant"
) -> Dict[str, List[str]]:
    return await run_sync(sector_members_batch_sync, sector_codes, source)


async def pershare_rows(asof_date: Optional[str] = None) -> List[Dict[str, Any]]:
    return await run_sync(pershare_rows_sync, asof_date)


async def holder_rows(asof_date: Optional[str] = None) -> List[Dict[str, Any]]:
    return await run_sync(holder_rows_sync, asof_date)


async def pershare_field_rows(
    field: str, asof_date: Optional[str] = None
) -> List[Dict[str, Any]]:
    return await run_sync(pershare_field_rows_sync, field, asof_date)


# ---- 写入（sync 函数的线程包装；大表 upsert 走线程池避免阻塞事件循环）
async def upsert_ohlcv_records(records: Sequence[Dict[str, Any]], *, batch_size: int = 5000) -> int:
    return await run_sync(upsert_ohlcv_records_sync, records, batch_size=batch_size)


async def upsert_capital_flow_records(
    records: Sequence[Dict[str, Any]], *, default_period: Optional[str] = None, batch_size: int = 2000
) -> int:
    return await run_sync(
        upsert_capital_flow_records_sync, records, default_period=default_period, batch_size=batch_size
    )


async def upsert_lhb_records(records: Sequence[Dict[str, Any]], *, batch_size: int = 2000) -> int:
    return await run_sync(upsert_lhb_records_sync, records, batch_size=batch_size)


async def replace_sector_source(source: str, docs: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    return await run_sync(replace_sector_source_sync, source, docs)


async def count_ohlcv_day(
    trade_date: str, period: str = "D", *, exclude_codes: Sequence[str] = ()
) -> int:
    return await run_sync(count_ohlcv_day_sync, trade_date, period, exclude_codes=exclude_codes)


async def count_capital_flow_day(trade_date: str, period: Optional[str] = None) -> int:
    return await run_sync(count_capital_flow_day_sync, trade_date, period)
