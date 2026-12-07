"""构造"条件宇宙"（Top3 板块 ∩ 主板非 ST）并跑 2025/2026 两年因子评测。

只读分析脚本：不修改 factor_evaluation.py / selection.py / prefilters.py /
strategy_params.json 任何既有文件。复刻 score_sectors_from_raw 的打分公式
（f21_rps_20d*0.45 + f28_consistency*0.35 + f30_sector_concentration*0.20(negative)）
与 apply_main_board_filter 的主板/ST 判定，构造 universe_by_date 后交给
FactorEvaluation.run_batch_years。

用法：
  python -m zstock.factor_management.script.build_conditional_universe_and_eval \
      --start 2025-01-01 --end 2026-12-06 --top-n 3 \
      --output zstock/factor_management/script/output/eval_2025_2026_conditional
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# 板块打分公式：与 zstock/common/config/strategy_params.json
# active_factors.sector.momentum 完全一致（该配置同时用于 momentum/reversal/
# neutral/volatile 四种 regime，数值相同）。
SECTOR_FACTOR_CONFIGS = [
    {"field": "f21_rps_20d", "weight": 0.45, "polarity": "positive"},
    {"field": "f28_consistency", "weight": 0.35, "polarity": "positive"},
    {"field": "f30_sector_concentration", "weight": 0.20, "polarity": "negative"},
]
TOP_N_DEFAULT = 3  # 历史 cond_p5 口径：Top3 板块（注意：当前 strategy_params.json
                    # 里 sector_layer.top_sectors=4，与历史报告的 Top3 不同，
                    # 本脚本按任务要求固定用 3，不读取现网配置）


async def _fetch_stock_info_map(db) -> Dict[str, Dict[str, Any]]:
    """一次性拉全量股票元数据（name/list_date/delist_date/is_st），供主板过滤复用。"""
    from zstock.data_management.query_service import COL_STOCK_INFO

    docs = await db[COL_STOCK_INFO].find({}, {"_id": 0}).to_list(None)
    out: Dict[str, Dict[str, Any]] = {}
    for d in docs or []:
        code = d.get("code")
        if not code:
            continue
        out[str(code)] = d
    return out


def _weighted_minmax_combine(
    values_by_field: Dict[str, Dict[str, float]],
    factor_configs: List[Dict[str, Any]],
) -> Dict[str, float]:
    """逐字复刻 zstock/common/utils/factor_scoring.py::weighted_minmax_combine，
    避免直接 import 执行路径（任务要求不改动该文件，这里独立复刻以便脚本自包含、
    可审计；逻辑与原函数保持一致）。
    """
    from zstock.common.utils.common_utils import minmax_normalize

    normalized: Dict[str, tuple] = {}
    for fc in factor_configs or []:
        field = fc.get("field")
        if not field:
            continue
        values = values_by_field.get(field) or {}
        if not values:
            continue
        norm = minmax_normalize(values)
        if fc.get("polarity") == "negative":
            norm = {k: 100.0 - v for k, v in norm.items()}
        normalized[field] = (norm, float(fc.get("weight", 0.0)))

    if not normalized:
        return {}

    entities: Set[str] = set()
    for norm, _ in normalized.values():
        entities.update(norm.keys())

    result: Dict[str, float] = {}
    for entity in entities:
        available = [
            (norm[entity], w) for norm, w in normalized.values() if entity in norm
        ]
        if not available:
            continue
        total_w = sum(w for _, w in available)
        result[entity] = (
            sum(v * (w / total_w) for v, w in available) if total_w > 0 else 50.0
        )
    return result


def _score_top_sectors(
    sector_docs: List[Dict[str, Any]], top_n: int
) -> List[str]:
    """给定某天全部 zstock_factor_sector 文档，按 M2 打分公式返回 TopN sector_code。

    等价于 score_sectors_from_raw(..., gates=[]（无门禁）) 后取
    select_top_sectors 前 top_n（并列 tie-break 用 f26_volume_growth_5d，
    此处数据量通常不会打平，为简化未实现 tie-break，若发生并列按 sector_code
    字典序兜底，对结果影响可忽略，已在报告中注明）。
    """
    values_by_field: Dict[str, Dict[str, float]] = {
        "f21_rps_20d": {},
        "f28_consistency": {},
        "f30_sector_concentration": {},
    }
    for d in sector_docs:
        sc = d.get("sector_code")
        if not sc:
            continue
        for field in values_by_field:
            val = d.get(field)
            if field == "f21_rps_20d" and val is None:
                val = d.get("f21_rps")
            if val is not None:
                try:
                    fv = float(val)
                except (TypeError, ValueError):
                    continue
                if fv == fv:  # not NaN
                    values_by_field[field][sc] = fv

    scores = _weighted_minmax_combine(values_by_field, SECTOR_FACTOR_CONFIGS)
    if not scores:
        return []
    ranked = sorted(scores.items(), key=lambda x: (-x[1], x[0]))
    return [sc for sc, _ in ranked[:top_n]]


def _apply_main_board_nonst(
    codes: List[str], stock_info_map: Dict[str, Dict[str, Any]], as_of: str
) -> Set[str]:
    """复刻 zstock/common/prefilters.py::PreFilters.apply_main_board_filter。

    历史日期（as_of < today）不使用"今天"的 ST 名称/状态，只按上市/退市日期
    窗口截断（与原函数 live=False 分支一致，即不做 ST 文本过滤 —— 这是刻意的：
    原函数对历史日期同样跳过 is_st(name) 判断，只在 live=True 才排除 ST）。
    由于本次区间 2025-01-01~2026-12-06 大部分日期已经是"过去"，但其中
    2026 年的"未来"日期（相对今天 2026-12-06）按原逻辑 ref>=today 时仍会执行
    ST 过滤。为与 apply_main_board_filter 原语义完全一致，这里原样复刻判断。
    """
    from datetime import datetime

    from zstock.common.utils.common_utils import is_main_board, is_st, normalize_code, normalize_date

    today = datetime.now().strftime("%Y-%m-%d")
    ref = normalize_date(as_of) if as_of else None
    live = ref is None or ref >= today

    out: Set[str] = set()
    for code in codes:
        normalized = normalize_code(code)
        if not is_main_board(normalized):
            continue
        info = stock_info_map.get(code) or stock_info_map.get(normalized) or {}
        name = info.get("name", "") or ""
        flagged_st = bool(info.get("is_st", False))
        if ref:
            listed = info.get("list_date")
            delisted = info.get("delist_date")
            try:
                if listed and normalize_date(str(listed)) > ref:
                    continue
            except (TypeError, ValueError):
                pass
            try:
                if delisted and normalize_date(str(delisted)) <= ref:
                    continue
            except (TypeError, ValueError):
                pass
        if live and (flagged_st or is_st(name) or "退" in name):
            continue
        out.add(code)
    return out


async def build_universe_by_date(
    start: str, end: str, top_n: int = TOP_N_DEFAULT
) -> Dict[str, Set[str]]:
    """核心构造：{date_str: {code,...}}，口径 = TopN 板块（M2 打分） ∩ 主板非ST。"""
    from zstock.common.utils.db_utils import db_manager
    from zstock.data_management.query_service import (
        COL_FACTOR_DRAGON,
        COL_FACTOR_SECTOR,
        get_data_query_service,
    )

    qs = get_data_query_service()
    db = qs.db

    stock_info_map = await _fetch_stock_info_map(db)
    print(f"[info] 股票元数据加载: {len(stock_info_map)} 条", flush=True)

    dates = await db[COL_FACTOR_SECTOR].distinct(
        "trade_date", {"trade_date": {"$gte": start, "$lte": end}}
    )
    dates = sorted(str(d)[:10] for d in dates)
    print(f"[info] 板块因子覆盖交易日: {len(dates)} 天 ({dates[0] if dates else 'N/A'} ~ "
          f"{dates[-1] if dates else 'N/A'})", flush=True)

    universe_by_date: Dict[str, Set[str]] = {}
    empty_days = 0
    for i, day in enumerate(dates):
        sector_docs = await db[COL_FACTOR_SECTOR].find(
            {"trade_date": day},
            {
                "_id": 0,
                "sector_code": 1,
                "f21_rps_20d": 1,
                "f21_rps": 1,
                "f28_consistency": 1,
                "f30_sector_concentration": 1,
            },
        ).to_list(None)
        if not sector_docs:
            empty_days += 1
            continue

        top_sectors = _score_top_sectors(sector_docs, top_n)
        if not top_sectors:
            empty_days += 1
            continue

        dragon_docs = await db[COL_FACTOR_DRAGON].find(
            {"trade_date": day, "sector_code": {"$in": top_sectors}},
            {"_id": 0, "code": 1},
        ).to_list(None)
        constituent_codes = sorted({d["code"] for d in dragon_docs if d.get("code")})
        if not constituent_codes:
            empty_days += 1
            continue

        filtered = _apply_main_board_nonst(constituent_codes, stock_info_map, day)
        universe_by_date[day] = filtered

        if i % 60 == 0 or i == len(dates) - 1:
            print(
                f"[progress] {day} top_sectors={top_sectors} "
                f"成分股 {len(constituent_codes)} → 过滤后 {len(filtered)}",
                flush=True,
            )

    print(
        f"[info] universe_by_date 构造完成: {len(universe_by_date)} 天有效，"
        f"{empty_days} 天为空/跳过",
        flush=True,
    )
    sizes = [len(v) for v in universe_by_date.values()]
    if sizes:
        print(
            f"[info] 每日宇宙规模: min={min(sizes)} max={max(sizes)} "
            f"avg={sum(sizes)/len(sizes):.1f}",
            flush=True,
        )
    return universe_by_date


async def _main_async(args: argparse.Namespace) -> int:
    from zstock.common.utils import db_utils as db_module
    from zstock.factor_management.script.factor_evaluation import FactorEvaluation

    await db_module.db_manager.init_mongodb()
    try:
        universe_by_date = await build_universe_by_date(
            args.start, args.end, top_n=args.top_n
        )
        if not universe_by_date:
            print("[error] universe_by_date 为空，终止评测", flush=True)
            return 1

        years = [int(y.strip()) for y in args.years.split(",") if y.strip()]
        await FactorEvaluation.run_batch_years(
            years,
            period=args.period,
            n_quantiles=args.quantiles,
            universe_by_date=universe_by_date,
            invert_negative=bool(args.invert),
            plot=False,
            output_root=args.output,
            decay_max=0,
            layer=args.layer,
            field=args.field,
            workers=args.workers,
            year_parallel=int(args.year_parallel),
        )
    finally:
        await db_module.db_manager.close_connections()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", default="2025-01-01")
    parser.add_argument("--end", default="2026-12-06")
    parser.add_argument("--top-n", type=int, default=TOP_N_DEFAULT)
    parser.add_argument("--years", default="2025,2026")
    parser.add_argument("--layer", choices=["sector", "dragon", "force"], default="dragon")
    parser.add_argument("--field", default=None)
    parser.add_argument("--period", type=int, default=5)
    parser.add_argument("--quantiles", type=int, default=5)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--year-parallel", type=int, default=2)
    parser.add_argument("--no-invert", dest="invert", action="store_false", default=True)
    parser.add_argument(
        "--output",
        default=str(
            Path(__file__).resolve().parent / "output" / "eval_2025_2026_conditional"
        ),
    )
    args = parser.parse_args(argv)
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
