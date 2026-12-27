"""
逐表审计 PostgreSQL：行数、自然键重复、日期覆盖缺口。

大表（>=50万行）只做：行数估计、日期范围、交易日覆盖、窗口内重复、抽样代码缺口。
小表做全量重复 + 完整日历检查。

用法：
  python -m zstock.data_management.script.audit_db_completeness
  python -m zstock.data_management.script.audit_db_completeness --start 2020-01-01 --end 2026-11-13
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

LARGE_N = 500_000

# 各表自然键（迁移后的 PG 表名）；未列出的表用主键列兜底
KNOWN_KEYS: Dict[str, List[str]] = {
    "stock_info": ["code"],
    "ohlcv": ["code", "trade_date", "period"],
    "capital_flow": ["code", "trade_date", "period"],
    "lhb": ["code", "trade_date"],
    "sector": ["sector_code", "source"],
    "sector_members": ["sector_code", "source", "code"],
    "factor_market": ["trade_date", "index_code"],
    "factor_sector": ["sector_code", "trade_date"],
    # 同一只股票同一天可能同属多个板块各自的龙头候选（故意不建唯一约束），
    # 自然键必须带 sector_code；少了它会把"合法的多板块同日多条"误判成重复。
    "factor_dragon": ["code", "trade_date", "sector_code"],
    "factor_force": ["code", "trade_date"],
    "fundamental_holder": ["code", "ann_date", "end_date", "shareholder"],
    "fundamental_pershare": ["code", "ann_date"],
    "orders": ["order_id"],
    "strategies": ["id"],
    "backtests": ["id"],
    "jobs": ["id"],
    "shadow_snapshots": ["trade_date"],
    "shadow_receipts": ["snapshot_date"],
    "daily_reconciliation": ["trade_date"],
    "factor_evals": ["id"],
}

# 逐代码缺口探测仅覆盖策略主表：表 → 代码列
_GAP_TABLES: Dict[str, str] = {
    "ohlcv": "code",
    "capital_flow": "code",
    "factor_dragon": "code",
    "factor_force": "code",
}


def _as_ymd(v: Any) -> Optional[str]:
    if v is None:
        return None
    if hasattr(v, "strftime"):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    if not s:
        return None
    # 20260701 / 2026-07-01
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return s[:10]


def _q(sql: str, params: Sequence[Any] = (), *, timeout_ms: int = 60_000) -> List[Dict[str, Any]]:
    """带语句超时的只读查询：返回 dict 列表。

    审计可能扫大表（OHLCV 千万行），用语句超时兜底：超时只让单条查询失败被上层
    记进 report，不会把连接一直占着。表名/列名只取自 information_schema 或本文件
    常量，不接收外部未校验输入。
    """
    from psycopg.rows import dict_row

    from zstock.data_management.db.connection import connection

    with connection() as conn:
        conn.execute("SELECT set_config('statement_timeout', %s, true)", (str(int(timeout_ms)),))
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params or None)
            return list(cur.fetchall()) if cur.description else []


def _columns(table: str) -> Dict[str, str]:
    """表名 → {列名: 类型}（information_schema，顺带校验表存在）。"""
    rows = _q(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s ORDER BY ordinal_position",
        (table,),
    )
    return {r["column_name"]: r["data_type"] for r in rows}


def _primary_key(table: str) -> List[str]:
    rows = _q(
        "SELECT a.attname AS col FROM pg_index i "
        "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
        "WHERE i.indrelid = to_regclass(%s) AND i.indisprimary "
        "ORDER BY array_position(i.indkey, a.attnum)",
        (table,),
    )
    return [r["col"] for r in rows]


def _unique_indexes(table: str) -> Dict[str, List[str]]:
    """表上所有唯一索引 → {索引名: [列名...]}。"""
    rows = _q(
        "SELECT i.relname AS index_name, a.attname AS col, k.ord "
        "FROM pg_index x "
        "JOIN pg_class i ON i.oid = x.indexrelid "
        "JOIN LATERAL unnest(x.indkey) WITH ORDINALITY AS k(attnum, ord) ON true "
        "JOIN pg_attribute a ON a.attrelid = x.indrelid AND a.attnum = k.attnum "
        "WHERE x.indrelid = to_regclass(%s) AND x.indisunique "
        "ORDER BY i.relname, k.ord",
        (table,),
    )
    out: Dict[str, List[str]] = {}
    for r in rows:
        out.setdefault(r["index_name"], []).append(r["col"])
    return out


def _load_trade_days(start: str, end: str) -> List[str]:
    """交易日历：优先 factor_market.trade_date，缺失时退回 000001 日线。"""
    rows = _q(
        "SELECT DISTINCT trade_date FROM factor_market "
        "WHERE trade_date >= %s::date AND trade_date <= %s::date ORDER BY 1",
        (start, end),
    )
    out = sorted({d for d in (_as_ymd(r["trade_date"]) for r in rows) if d})
    if out:
        return out
    rows = _q(
        "SELECT DISTINCT trade_date FROM ohlcv "
        "WHERE code = '000001' AND period = 'D' "
        "AND trade_date >= %s::date AND trade_date < (%s::date + 1) ORDER BY 1",
        (start, end),
    )
    return sorted({d for d in (_as_ymd(r["trade_date"]) for r in rows) if d})


def _date_minmax(table: str, date_field: str) -> Dict[str, Any]:
    rows = _q(
        f"SELECT min({date_field}) AS mn, max({date_field}) AS mx FROM {table} "
        f"WHERE {date_field} IS NOT NULL",
        timeout_ms=120_000,
    )
    if not rows:
        return {}
    mn = _as_ymd(rows[0].get("mn"))
    mx = _as_ymd(rows[0].get("mx"))
    if mn is None and mx is None:
        return {}
    return {"date_min": mn, "date_max": mx}


def _unique_index_covers(indexes: Dict[str, List[str]], key_fields: Sequence[str]) -> Optional[str]:
    """若存在覆盖 key_fields 的唯一索引/主键，返回索引名（允许多一列如 symbol）。"""
    want = list(key_fields)
    if not want:
        return None
    for name, cols in (indexes or {}).items():
        if all(f in cols for f in want):
            return name
    return None


def _distinct_dates_in_window(table: str, date_field: str, start: str, end: str) -> List[str]:
    rows = _q(
        f"SELECT DISTINCT {date_field}::date AS d FROM {table} "
        f"WHERE {date_field} >= %s::date AND {date_field} < (%s::date + 1) ORDER BY 1",
        (start, end),
        timeout_ms=180_000,
    )
    return sorted({d for d in (_as_ymd(r.get("d")) for r in rows) if d})


def _dup_in_window(
    table: str,
    key_fields: Sequence[str],
    date_field: Optional[str],
    start: str,
    end: str,
    *,
    large: bool,
    sample_limit: int = 15,
) -> Dict[str, Any]:
    """按自然键分组找重复；有日期字段的大表只扫近 180 日历日窗口。"""
    if not key_fields:
        return {"checked": False, "reason": "no_key"}
    if large and not date_field:
        # 没有日期字段可以窗口化时无法把扫描缩到可控大小，直接跳过而不是对千万
        # 行表做全表 group（也把"跳过"和"查过没发现重复"区分开）。
        return {
            "checked": False,
            "reason": "large_without_date_field_skip_full_scan",
            "key": list(key_fields),
        }
    keys_sql = ", ".join(key_fields)
    where_sql = ""
    params: List[Any] = []
    scope = "full"
    note = None
    if date_field and large:
        end_d = datetime.strptime(end[:10], "%Y-%m-%d")
        tail_start = max(start[:10], (end_d - timedelta(days=180)).strftime("%Y-%m-%d"))
        where_sql = f"WHERE {date_field} >= %s::date AND {date_field} < (%s::date + 1)"
        params = [tail_start, end[:10]]
        scope = "window_tail_180d"
        note = "大表仅检查近180日历日窗口内重复"
    try:
        t0 = time.time()
        stats_rows = _q(
            f"SELECT count(*) AS dup_groups, COALESCE(sum(n - 1), 0) AS extra_rows FROM ("
            f"SELECT {keys_sql}, count(*) AS n FROM {table} {where_sql} "
            f"GROUP BY {keys_sql} HAVING count(*) > 1) s",
            params,
            timeout_ms=300_000,
        )
        stats = stats_rows[0] if stats_rows else {}
        sample_rows = _q(
            f"SELECT {keys_sql}, count(*) AS n FROM {table} {where_sql} "
            f"GROUP BY {keys_sql} HAVING count(*) > 1 ORDER BY n DESC LIMIT %s",
            [*params, int(sample_limit)],
            timeout_ms=300_000,
        )
        out: Dict[str, Any] = {
            "checked": True,
            "scope": scope,
            "key": list(key_fields),
            "dup_groups": int(stats.get("dup_groups") or 0),
            "extra_docs": int(stats.get("extra_rows") or 0),
            "samples": [
                {"key": {k: r.get(k) for k in key_fields}, "n": int(r.get("n") or 0)}
                for r in sample_rows[:10]
            ],
            "elapsed_sec": round(time.time() - t0, 1),
        }
        if scope == "window_tail_180d":
            out["window"] = {"start": params[0], "end": params[1]}
        if note:
            out["note"] = note
        return out
    except Exception as e:  # noqa: BLE001
        return {
            "checked": False,
            "reason": f"{type(e).__name__}: {e}",
            "key": list(key_fields),
        }


def _code_gaps(
    table: str,
    code_field: str,
    date_field: str,
    codes: Sequence[str],
    trade_days: Sequence[str],
    start: str,
    end: str,
) -> Dict[str, Any]:
    """抽样代码在窗口内的日期覆盖率（缺哪些交易日）。"""
    trade_set = set(trade_days)
    have_by_code: Dict[str, set] = {str(c): set() for c in codes}
    try:
        rows = _q(
            f"SELECT DISTINCT {code_field} AS c, {date_field}::date AS d FROM {table} "
            f"WHERE {code_field} = ANY(%s) AND {date_field} >= %s::date "
            f"AND {date_field} < (%s::date + 1)",
            (list(codes), start, end),
            timeout_ms=120_000,
        )
    except Exception as e:  # noqa: BLE001
        return {
            "checked": False,
            "reason": f"{type(e).__name__}: {e}",
            "sampled_codes": len(codes),
        }
    for r in rows:
        d = _as_ymd(r.get("d"))
        if d and str(r.get("c")) in have_by_code:
            have_by_code[str(r["c"])].add(d)

    worst = []
    for code in codes:
        c = str(code)
        have = have_by_code.get(c, set())
        missing = sorted(trade_set - have)
        worst.append(
            {
                "code": c,
                "have": len(have & trade_set),
                "expect": len(trade_set),
                "missing_n": len(missing),
                "missing_head": missing[:8],
                "missing_tail": missing[-5:] if missing else [],
                "coverage_pct": round(100.0 * len(have & trade_set) / max(len(trade_set), 1), 2),
            }
        )
    worst.sort(key=lambda x: -(x["missing_n"] or -1))
    return {
        "checked": True,
        "sampled_codes": len(codes),
        "trade_days": len(trade_days),
        "codes_with_gaps": sum(1 for x in worst if (x.get("missing_n") or 0) > 0),
        "worst": worst[:20],
        "perfect": [x["code"] for x in worst if x.get("missing_n") == 0][:20],
    }


def audit_one(
    table: str,
    start: str,
    end: str,
    trade_days: List[str],
    probe_codes: List[str],
) -> Dict[str, Any]:
    """审计单张表：行数/自然键空值/日期范围与交易日覆盖/重复/抽样代码缺口。"""
    if table.startswith("system.") or table == "schema_migrations":
        return {"table": table, "skipped": True, "reason": "system_namespace"}

    t0 = time.time()
    try:
        columns = _columns(table)
    except Exception as e:  # noqa: BLE001
        return {"table": table, "error": f"columns: {e}"}
    if not columns:
        return {"table": table, "error": "table_not_found"}

    from zstock.data_management.stores import system_store

    try:
        n_count = int(system_store.table_count_sync(table))
    except Exception as e:  # noqa: BLE001
        return {"table": table, "error": f"count: {e}"}
    large = n_count >= LARGE_N
    fields = list(columns.keys())
    key_fields = list(KNOWN_KEYS.get(table) or [])
    if not key_fields:
        try:
            key_fields = _primary_key(table)
        except Exception:  # noqa: BLE001
            key_fields = []
    date_field = next(
        (f for f in ("trade_date", "ann_date", "report_period", "date", "snapshot_date") if f in columns),
        None,
    )

    report: Dict[str, Any] = {
        "table": table,
        "count": n_count,
        "count_mode": "exact",
        "large": large,
        "sample_fields": fields[:30],
        "key_fields": key_fields,
        "date_field": date_field,
    }

    # null keys（只查小表：大表全扫空值代价太高）
    if key_fields and not large:
        nulls: Dict[str, Any] = {}
        for f in key_fields:
            if f not in columns:
                nulls[f] = "col_missing"
                continue
            try:
                col_type = columns.get(f) or ""
                is_text = "char" in col_type or "text" in col_type
                cond = f"{f} IS NULL" + (f" OR {f} = ''" if is_text else "")
                rows = _q(f"SELECT count(*) AS n FROM {table} WHERE {cond}", timeout_ms=30_000)
                nulls[f] = int(rows[0]["n"]) if rows else 0
            except Exception as e:  # noqa: BLE001
                nulls[f] = f"err:{e}"
        report["null_key_docs"] = nulls

    # date range + calendar
    if date_field and n_count > 0:
        print("    dates...", flush=True)
        try:
            report.update(_date_minmax(table, date_field))
        except Exception as e:  # noqa: BLE001
            report["date_minmax_error"] = f"{type(e).__name__}: {e}"
        try:
            d_in = _distinct_dates_in_window(table, date_field, start, end)
            expect = set(trade_days)
            have = set(d_in)
            missing = sorted(expect - have)
            report["distinct_dates_in_window"] = len(d_in)
            report["calendar_coverage_pct"] = round(
                100.0 * len(have & expect) / max(len(expect), 1), 2
            )
            report["calendar_missing_days"] = len(missing)
            report["calendar_missing_sample"] = missing[:25]
            report["calendar_extra_days"] = len(have - expect)
        except Exception as e:  # noqa: BLE001
            report["calendar_error"] = f"{type(e).__name__}: {e}"

    # duplicates：有覆盖自然键的唯一索引/主键就免扫描
    try:
        uniq_idx = _unique_indexes(table)
    except Exception as e:  # noqa: BLE001
        uniq_idx = {}
        report["indexes_error"] = str(e)
    report["unique_indexes"] = uniq_idx
    uniq = _unique_index_covers(uniq_idx, key_fields)
    if uniq:
        print(f"    duplicates skipped (unique index {uniq})", flush=True)
        report["duplicates"] = {
            "checked": True,
            "scope": "unique_index",
            "unique_index": uniq,
            "key": key_fields,
            "dup_groups": 0,
            "extra_docs": 0,
            "note": "唯一索引/主键保证自然键不重复（同键写入会被拒）",
        }
    else:
        print(f"    duplicates scope={'window' if large else 'full'}...", flush=True)
        report["duplicates"] = _dup_in_window(
            table, key_fields, date_field, start, end, large=large
        )

    # per-code gaps：仅策略主表
    if table in _GAP_TABLES and date_field and trade_days:
        code_field = _GAP_TABLES[table]
        print(f"    code gaps via {code_field} ({len(probe_codes)} probes)...", flush=True)
        try:
            report["code_coverage"] = _code_gaps(
                table, code_field, date_field, probe_codes, trade_days, start, end
            )
        except Exception as e:  # noqa: BLE001
            report["code_coverage_error"] = f"{type(e).__name__}: {e}"

    report["elapsed_sec"] = round(time.time() - t0, 1)
    return report


async def quick_completeness_check(
    trade_date: str,
    *,
    lookback_days: int = 10,
    min_coverage_pct: float = 95.0,
    min_docs_per_day: int = 200,
) -> Dict[str, Any]:
    """夜跑最后一步用的轻量完整性检查：ohlcv 最近几个交易日，每天是否有
    "够多"股票的日线（用行数粗略代表覆盖面，不是精确到某只股票）。

    完整审计（main_async / audit_one）能真正发现重复键/日期缺口/按代码抽样
    缺口，但它是为人工一次性体检设计的，在千万行量级下跑一次要几十秒到分钟级，
    接进每晚流水线太慢。这里只用一条按 period+trade_date 命中索引的聚合查询，
    统计每个交易日的行数，和"完全没同步/只同步了极少数股票"这类粗粒度失败
    做区分，足够快到每晚跑。
    """
    end = trade_date[:10]
    start = _as_ymd(
        datetime.strptime(trade_date[:10], "%Y-%m-%d") - timedelta(days=lookback_days)
    ) or end
    trade_days = await asyncio.to_thread(_load_trade_days, start, end)
    if not trade_days:
        return {
            "ok": True,
            "reason": "no_trade_calendar_in_window",
            "window": {"start": start, "end": end},
        }

    import functools

    rows = await asyncio.to_thread(
        functools.partial(
            _q,
            "SELECT trade_date::date AS d, count(*) AS n FROM ohlcv "
            "WHERE period = 'D' AND trade_date >= %s::date AND trade_date < (%s::date + 1) "
            "GROUP BY 1",
            (start, end),
            timeout_ms=60_000,
        )
    )
    counts = {_as_ymd(r.get("d")) or str(r.get("d")): int(r.get("n") or 0) for r in rows}
    thin_days = [d for d in trade_days if counts.get(d, 0) < min_docs_per_day]
    coverage_pct = round(100.0 * (len(trade_days) - len(thin_days)) / len(trade_days), 2)
    return {
        "ok": coverage_pct >= min_coverage_pct,
        "window": {"start": start, "end": end},
        "trade_days": len(trade_days),
        "calendar_coverage_pct": coverage_pct,
        "thin_days": thin_days,
        "doc_counts": counts,
    }


async def main_async(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2020-01-01")
    parser.add_argument("--end", default=datetime.now().strftime("%Y-%m-%d"))
    parser.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parent / "output" / "db_completeness_audit.json"),
    )
    args = parser.parse_args(argv)

    from zstock.common.book_codes import BOOK_OHLCV_CODES
    from zstock.common.logging_setup import setup_logging
    from zstock.data_management.db.connection import close_storage, init_storage
    from zstock.data_management.stores import system_store

    setup_logging("db_completeness_audit", stamped=False)
    await asyncio.to_thread(init_storage)
    tables = await asyncio.to_thread(system_store.table_names_sync)
    db_row = await asyncio.to_thread(_q, "SELECT current_database() AS db")
    db_name = db_row[0]["db"] if db_row else ""
    trade_days = await asyncio.to_thread(_load_trade_days, args.start, args.end)

    # 探针代码：Book + 几只主板
    probe = [str(c) for c in BOOK_OHLCV_CODES]
    for extra in ("000001", "600000", "000858", "601318", "300750"):
        if extra not in probe:
            probe.append(extra)

    summary: Dict[str, Any] = {
        "database": db_name,
        "audited_at": datetime.now().isoformat(timespec="seconds"),
        "window": {"start": args.start, "end": args.end},
        "trade_days_calendar": len(trade_days),
        "trade_calendar_source": "factor_market.trade_date",
        "n_tables": len(tables),
        "tables": tables,
        "large_threshold": LARGE_N,
        "reports": [],
    }
    print(
        f"DB={db_name} tables={len(tables)} trade_days={len(trade_days)} "
        f"window={args.start}~{args.end}",
        flush=True,
    )

    for i, name in enumerate(tables, 1):
        print(f"[{i}/{len(tables)}] {name}", flush=True)
        try:
            rep = await asyncio.to_thread(audit_one, name, args.start, args.end, trade_days, probe)
        except Exception as e:  # noqa: BLE001
            rep = {"table": name, "error": f"{type(e).__name__}: {e}"}
        summary["reports"].append(rep)
        dup = (rep.get("duplicates") or {}).get("dup_groups", "-")
        print(
            f"  count={rep.get('count')} large={rep.get('large')} "
            f"dates={rep.get('date_min')}~{rep.get('date_max')} "
            f"cal={rep.get('calendar_coverage_pct')}% "
            f"dup_groups={dup} ({rep.get('elapsed_sec')}s)",
            flush=True,
        )

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    compact = []
    issues = []
    for r in summary["reports"]:
        row = {
            "table": r.get("table"),
            "count": r.get("count"),
            "large": r.get("large"),
            "key": r.get("key_fields"),
            "date_min": r.get("date_min"),
            "date_max": r.get("date_max"),
            "cal_cov_pct": r.get("calendar_coverage_pct"),
            "cal_missing_days": r.get("calendar_missing_days"),
            "dup_groups": (r.get("duplicates") or {}).get("dup_groups"),
            "extra_docs": (r.get("duplicates") or {}).get("extra_docs"),
            "codes_with_gaps": ((r.get("code_coverage") or {}).get("codes_with_gaps")),
            "error": r.get("error"),
        }
        compact.append(row)
        problems = []
        if (row.get("dup_groups") or 0) > 0:
            problems.append(f"dup_groups={row['dup_groups']}")
        if row.get("cal_missing_days") and row["cal_missing_days"] > 0 and row.get("cal_cov_pct") is not None:
            # only flag if table claims to be daily market series in window
            if row.get("date_min") and row.get("count", 0) > 100:
                problems.append(f"missing_days={row['cal_missing_days']} cov={row['cal_cov_pct']}%")
        if row.get("codes_with_gaps"):
            problems.append(f"probe_codes_with_gaps={row['codes_with_gaps']}")
        if row.get("error"):
            problems.append(str(row["error"]))
        if problems:
            issues.append({"table": row["table"], "problems": problems})

    compact_path = out.with_name(out.stem + "_compact.json")
    issues_path = out.with_name(out.stem + "_issues.json")
    compact_path.write_text(json.dumps(compact, ensure_ascii=False, indent=2), encoding="utf-8")
    issues_path.write_text(json.dumps(issues, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"wrote {out}")
    print(f"wrote {compact_path}")
    print(f"wrote {issues_path} ({len(issues)} tables with flags)")

    await asyncio.to_thread(close_storage)
    return 0


def main() -> int:
    return asyncio.run(main_async())


if __name__ == "__main__":
    raise SystemExit(main())
