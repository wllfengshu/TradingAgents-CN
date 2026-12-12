"""
过夜对照回测：book 账户层旋钮扫描 / 冷启动分段与回撤锁敏感性 / 2025 牛市截面对照。

三组实验共用同一套跑法（ProcessPoolExecutor 并行 → 单回测 → summary.csv/json），
只是实验列表和需要额外落盘的统计不同，用 --suite 选择跑哪一组：

用法：
  python -m zstock.strategy_management.script.run_night_backtests --suite book
  python -m zstock.strategy_management.script.run_night_backtests --suite night --workers 2
  python -m zstock.strategy_management.script.run_night_backtests --suite xs_bull --only base_2025,coop05_2025

约束：Mongo 友好（默认 2 进程并行，单回测 OHLCV 子查询并发压到 4）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logger = logging.getLogger("night_backtests")

END_DEFAULT = "2026-11-13"

# book 套件的仓位分类（_exposure_stats 专用，判断当天是攻击/中性/防御仓）。
# 银行(512800) 2026-12-10 退出行业 ETF 轮动池，只留在低波 30% 档位——仍是
# 合法的 book 持仓，留在 _BOOK_CODES 里；不再算"行业 ETF"，从 _INDUSTRY_ETF_CODES 去掉。
_BOOK_CODES = {
    "511260", "511010", "511090", "511520", "518880", "512800",
    "159928", "512010", "512880", "512660", "512400", "512480",
    "515220", "561170", "561360", "513500",
}
_INDUSTRY_ETF_CODES = {
    "159928", "512010", "512880", "512660", "512400", "512480",
    "515220", "561170", "561360", "513500",
}


# ---------------------------------------------------------------------------
# 各套件的实验列表
# ---------------------------------------------------------------------------

def _book_experiments() -> List[Dict[str, Any]]:
    """Book 账户层过夜对照：必跑 + 余力组，相对基线覆盖 book_regime 单项字段。"""
    raw = [
        {"id": "A0_baseline", "book_regime": {}},
        {"id": "A1_book_off", "book_regime": {"enabled": False}},
        {"id": "B1_atk_g1", "book_regime": {"confirm_green_days": 1}},
        {"id": "B2_atk_g2", "book_regime": {"confirm_green_days": 2}},
        {"id": "B3_atk_g1_rc3", "book_regime": {"confirm_green_days": 1, "regime_confirm": 3}},
        {"id": "B5_atk_g1_leave", "book_regime": {
            "confirm_green_days": 1,
            "attack_skip_neutral_on_green": True,
        }},
        {"id": "B6_atk_g1_rc3_leave", "book_regime": {
            "confirm_green_days": 1,
            "regime_confirm": 3,
            "attack_skip_neutral_on_green": True,
        }},
        {"id": "D1_neu_dd6", "book_regime": {"etf_hard_stop_pct": -0.06}},
        {"id": "D2_neu_dd8", "book_regime": {"etf_hard_stop_pct": -0.08}},
        {"id": "D3_neu_dd6_rel", "book_regime": {
            "etf_hard_stop_pct": -0.06,
            "industry_rel_index_gate": -0.03,
        }},
        {"id": "D4_neu_dd6_breadth", "book_regime": {
            "etf_hard_stop_pct": -0.06,
            "industry_min_positive_mom": 2,
            "industry_narrow_max_weight": 0.30,
        }},
        {"id": "D5_neu_dd6_rel_br", "book_regime": {
            "etf_hard_stop_pct": -0.06,
            "industry_rel_index_gate": -0.03,
            "industry_min_positive_mom": 2,
            "industry_narrow_max_weight": 0.30,
        }},
        {"id": "D6_neu_ma20_exit", "book_regime": {"industry_exit_below_ma20": True}},
        {"id": "F1_neu_vol10", "book_regime": {"vol_target": 0.10, "max_weight": 0.25}},
        {"id": "F2_neu_vol12", "book_regime": {"vol_target": 0.12, "max_weight": 0.30}},
        {"id": "E1_combo_mild", "book_regime": {
            "confirm_green_days": 2,
            "etf_hard_stop_pct": -0.06,
            "vol_target": 0.12,
            "max_weight": 0.30,
        }},
        {"id": "E2_combo_mid", "book_regime": {
            "confirm_green_days": 1,
            "regime_confirm": 3,
            "etf_hard_stop_pct": -0.06,
            "industry_rel_index_gate": -0.03,
            "vol_target": 0.12,
            "max_weight": 0.30,
        }},
        {"id": "E3_combo_strong", "book_regime": {
            "confirm_green_days": 1,
            "regime_confirm": 3,
            "attack_skip_neutral_on_green": True,
            "etf_hard_stop_pct": -0.06,
            "industry_rel_index_gate": -0.03,
            "industry_min_positive_mom": 2,
            "industry_narrow_max_weight": 0.30,
            "vol_target": 0.10,
            "max_weight": 0.25,
        }},
        {"id": "E4_combo_atk_neu", "book_regime": {
            "confirm_green_days": 1,
            "attack_skip_neutral_on_green": True,
            "etf_hard_stop_pct": -0.06,
            "industry_rel_index_gate": -0.03,
            "industry_min_positive_mom": 2,
            "industry_narrow_max_weight": 0.30,
        }},
        {"id": "H1_def_gold_lag2", "book_regime": {"gold_ma_confirm_days": 2}},
        {"id": "H3_E2_gold_lag2", "book_regime": {
            "confirm_green_days": 1,
            "regime_confirm": 3,
            "etf_hard_stop_pct": -0.06,
            "industry_rel_index_gate": -0.03,
            "vol_target": 0.12,
            "max_weight": 0.30,
            "gold_ma_confirm_days": 2,
        }},
    ]
    start, end = "2025-01-01", END_DEFAULT
    out = []
    for e in raw:
        book_regime = e.get("book_regime") or {}
        out.append({
            "id": e["id"],
            "start": start,
            "end": end,
            "config_override": {"book_regime": deepcopy(book_regime)},
            "book_regime": book_regime,
        })
    return out


def _night_experiments() -> List[Dict[str, Any]]:
    """冷启动分段 + 回撤锁敏感性（E4 已落地为默认，这里只覆盖要测的旋钮/区间）。"""
    raw = [
        # —— 冷启动：对齐「分年公平比较」——
        {"id": "cold_2025_2026", "start": "2025-01-01", "end": END_DEFAULT, "book_regime": {}},
        {"id": "cold_2024_2026", "start": "2024-01-01", "end": END_DEFAULT, "book_regime": {}},
        {"id": "cold_2023_2026", "start": "2023-01-01", "end": END_DEFAULT, "book_regime": {}},
        {"id": "cold_2022_2026", "start": "2022-01-01", "end": END_DEFAULT, "book_regime": {}},
        {"id": "cold_2021_2026", "start": "2021-01-01", "end": END_DEFAULT, "book_regime": {}},
        {"id": "cold_2020_2026", "start": "2020-01-01", "end": END_DEFAULT, "book_regime": {}},
        # —— 单年冷启动 ——
        {"id": "year_2020", "start": "2020-01-01", "end": "2020-12-31", "book_regime": {}},
        {"id": "year_2021", "start": "2021-01-01", "end": "2021-12-31", "book_regime": {}},
        {"id": "year_2022", "start": "2022-01-01", "end": "2022-12-31", "book_regime": {}},
        {"id": "year_2023", "start": "2023-01-01", "end": "2023-12-31", "book_regime": {}},
        {"id": "year_2024", "start": "2024-01-01", "end": "2024-12-31", "book_regime": {}},
        {"id": "year_2025", "start": "2025-01-01", "end": "2025-12-31", "book_regime": {}},
        {"id": "year_2026", "start": "2026-01-01", "end": END_DEFAULT, "book_regime": {}},
        # —— 2026-12-12 临时验证用：ETF 轮动排序分改用 combo（纯动量+风险
        # 调整动量+趋势稳定度等权排名），样本外 IC 检验显示能在坏年份把
        # 显著负 IC 降到接近噪音、好年份不受损。跑完四年对比验证后，视
        # 结果决定是否保留/删除这组实验（不是默认生产行为，book_regime 里
        # 显式传了 industry_rank_score="combo" 才生效）——
        {
            "id": "year_2023_combo",
            "start": "2023-01-01",
            "end": "2023-12-31",
            "book_regime": {"industry_rank_score": "combo"},
        },
        {
            "id": "year_2024_combo",
            "start": "2024-01-01",
            "end": "2024-12-31",
            "book_regime": {"industry_rank_score": "combo"},
        },
        {
            "id": "year_2025_combo",
            "start": "2025-01-01",
            "end": "2025-12-31",
            "book_regime": {"industry_rank_score": "combo"},
        },
        {
            "id": "year_2026_combo",
            "start": "2026-01-01",
            "end": END_DEFAULT,
            "book_regime": {"industry_rank_score": "combo"},
        },
        # —— 2026-12-12 临时验证用：三个参数敏感性，全部覆盖 2020-2026 共 7 年
        # （不只测调参常用的 2025/2026，避免又一次只在重度调参年份上验证）：
        #   1) drawdown_brake.start_drawdown 12%→10%
        #   2) industry_rel_index_gate 0.0→0.01（ETF 轮动准入门槛从"不输大盘"
        #      提高到"至少跑赢1个百分点"）
        #   3) vol_target 25%→20%（ETF 轮动子组合目标年化波动收紧）
        # 跑完对比后视结果决定是否采纳为新默认值，这组实验本身用完即可删除。
        *[
            {
                "id": f"year_{y}_dd10",
                "start": f"{y}-01-01",
                "end": (f"{y}-12-31" if y < 2026 else END_DEFAULT),
                "book_regime": {
                    "drawdown_brake": {
                        "enabled": True,
                        "start_drawdown": 0.10,
                        "max_drawdown": 0.20,
                    }
                },
            }
            for y in range(2020, 2027)
        ],
        *[
            {
                "id": f"year_{y}_relgate01",
                "start": f"{y}-01-01",
                "end": (f"{y}-12-31" if y < 2026 else END_DEFAULT),
                "book_regime": {"industry_rel_index_gate": 0.01},
            }
            for y in range(2020, 2027)
        ],
        *[
            {
                "id": f"year_{y}_vol20",
                "start": f"{y}-01-01",
                "end": (f"{y}-12-31" if y < 2026 else END_DEFAULT),
                "book_regime": {"vol_target": 0.20},
            }
            for y in range(2020, 2027)
        ],
        # —— 2025/2026 回撤刹车敏感性（drawdown_brake 是实际生效的键；只用 2025/2026 数据，不碰 2020-2024）——
        {
            "id": "cold25_brake_default",
            "start": "2025-01-01",
            "end": END_DEFAULT,
            "book_regime": {
                "drawdown_brake": {"enabled": True, "start_drawdown": 0.30, "max_drawdown": 0.40}
            },
        },
        {
            "id": "cold25_brake_tight",
            "start": "2025-01-01",
            "end": END_DEFAULT,
            "book_regime": {
                "drawdown_brake": {"enabled": True, "start_drawdown": 0.15, "max_drawdown": 0.20}
            },
        },
        {
            "id": "cold25_brake_off",
            "start": "2025-01-01",
            "end": END_DEFAULT,
            "book_regime": {"drawdown_brake": {"enabled": False}},
        },
        # —— 2025/2026 硬止损开/关对比（exit_rules.hard_stop_enabled）——
        {
            "id": "cold25_hardstop_on",
            "start": "2025-01-01",
            "end": END_DEFAULT,
            "book_regime": {},
            "exit_rules": {"hard_stop_enabled": True},
        },
        {
            "id": "cold25_hardstop_off",
            "start": "2025-01-01",
            "end": END_DEFAULT,
            "book_regime": {},
            "exit_rules": {"hard_stop_enabled": False},
        },
        # —— 进攻确认对比（冷启动 2025）——
        {
            "id": "cold25_confirm3",
            "start": "2025-01-01",
            "end": END_DEFAULT,
            "book_regime": {
                "confirm_green_days": 3,
                "attack_skip_neutral_on_green": False,
            },
        },
        {
            "id": "cold25_b5_only",
            "start": "2025-01-01",
            "end": END_DEFAULT,
            "book_regime": {
                "confirm_green_days": 1,
                "attack_skip_neutral_on_green": True,
                "etf_hard_stop_pct": 0.0,
                "industry_rel_index_gate": 0.0,
                "industry_min_positive_mom": 0,
            },
        },
    ]
    out = []
    for e in raw:
        book_regime = e.get("book_regime") or {}
        exit_rules = e.get("exit_rules") or {}
        override: Dict[str, Any] = {"book_regime": deepcopy(book_regime)}
        if exit_rules:
            override["exit_rules"] = deepcopy(exit_rules)
        out.append({
            "id": e["id"],
            "start": e["start"],
            "end": e["end"],
            "config_override": override,
            "book_regime": book_regime,
            "exit_rules": exit_rules,
        })
    return out


_XS_BULL_SECTOR_10 = [
    {"field": "f21_rps_10d", "weight": 0.45, "polarity": "positive"},
    {"field": "f28_consistency", "weight": 0.35, "polarity": "positive"},
    {"field": "f30_sector_concentration", "weight": 0.2, "polarity": "positive"},
]


def _xs_bull_experiments() -> List[Dict[str, Any]]:
    """2025 牛市截面对照：生产配置不动，只在这一晚的进程里改旋钮。

    方向：
      base       当前生产配置
      coop05     合力门槛一律 0.5%，牛市里少被 1% 挡住
      hard8      打开相对买入价 -8% 的个股止损
      budget45   股票预算 45%，用来区分「没选对」和「仓位只有 30%」
      sector10   主线强度改用 10 日而不是 20 日
    """
    years = [("2025", "2025-01-01", "2025-12-31"), ("2026", "2026-01-01", END_DEFAULT)]
    coop = {
        "threshold_pct": 0.005,
        "by_regime": {
            "momentum": {"threshold_pct": 0.005},
            "reversal": {"threshold_pct": 0.005},
            "neutral": {"threshold_pct": 0.005},
        },
    }
    knobs = [
        {"id": "base", "override": {}},
        {"id": "coop05", "override": {"cooperative_force": coop}},
        {"id": "hard8", "override": {"exit_rules": {"hard_stop_enabled": True}}},
        {"id": "budget45", "override": {"book_regime": {"stock_budget": 0.45}}},
        {
            "id": "sector10",
            "override": {
                "active_factors": {
                    "sector": {
                        "momentum": deepcopy(_XS_BULL_SECTOR_10),
                        "reversal": deepcopy(_XS_BULL_SECTOR_10),
                    }
                }
            },
        },
    ]
    rows = []
    for year, start, end in years:
        for knob in knobs:
            rows.append({
                "id": f"{knob['id']}_{year}",
                "start": start,
                "end": end,
                "config_override": deepcopy(knob["override"]),
                "knob": knob["id"],
                "year": year,
            })
    return rows


# ---------------------------------------------------------------------------
# 套件定义：实验列表 + 需要额外落盘的字段/统计
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Suite:
    key: str
    description: str
    out_subdir: str
    experiments_fn: Callable[[], List[Dict[str, Any]]]
    extra_summary_fields: tuple = ()
    year_stats_years: Optional[Iterable[int]] = None
    exposure_stats: bool = False
    default_workers: int = 2
    max_workers: int = 3


SUITES: Dict[str, Suite] = {
    "book": Suite(
        key="book",
        description="Book 账户层过夜对照实验",
        out_subdir="book_exp",
        experiments_fn=_book_experiments,
        extra_summary_fields=("book_regime",),
        year_stats_years=(2025, 2026),
        exposure_stats=True,
    ),
    "night": Suite(
        key="night",
        description="冷启动分段 + 回撤锁敏感性过夜回测",
        out_subdir="night_bt",
        experiments_fn=_night_experiments,
        extra_summary_fields=("book_regime", "exit_rules"),
        year_stats_years=range(2020, 2027),
    ),
    "xs_bull": Suite(
        key="xs_bull",
        description="2025 牛市截面过夜对照",
        out_subdir="night_xs_bull",
        experiments_fn=_xs_bull_experiments,
        extra_summary_fields=("knob", "year"),
        max_workers=2,
    ),
}


# ---------------------------------------------------------------------------
# 统计辅助
# ---------------------------------------------------------------------------

def _year_stats(curve: pd.DataFrame, year: int) -> Dict[str, float]:
    sub = curve[curve["date"].dt.year == year]
    if sub.empty:
        return {}
    rets = sub["daily_return"].astype(float)
    total = float((1.0 + rets).prod() - 1.0)
    n = len(sub)
    ann = float((1.0 + total) ** (252.0 / max(n, 1)) - 1.0)
    std = float(rets.std()) if len(rets) > 1 else 0.0
    sharpe = float(rets.mean() / std * np.sqrt(252)) if std > 0 else 0.0
    eq = (1.0 + rets).cumprod()
    mdd = float((eq / eq.cummax() - 1.0).min())
    return {
        f"{year}_ret": total,
        f"{year}_ann": ann,
        f"{year}_sharpe": sharpe,
        f"{year}_mdd": mdd,
        f"{year}_days": float(n),
    }


def _exposure_stats(hold: pd.DataFrame, curve: pd.DataFrame) -> Dict[str, float]:
    """book 套件专用：按当天股票/行业 ETF 权重把每天归到攻击/中性/防御，统计各自占比与收益贡献。"""
    hold = hold.copy()
    hold["code"] = hold["code"].astype(str).str.zfill(6)
    hold["trade_date"] = pd.to_datetime(hold["trade_date"])
    curve = curve.copy()
    curve["date"] = pd.to_datetime(curve["date"])
    rows = []
    h = hold.sort_values("trade_date")
    for _, r in curve.iterrows():
        td = r["date"]
        hh = h[h["trade_date"] <= td]
        if hh.empty:
            continue
        g = h[h["trade_date"] == hh["trade_date"].max()]
        w_stock = float(g.loc[~g["code"].isin(_BOOK_CODES), "weight"].sum())
        w_ind = float(g.loc[g["code"].isin(_INDUSTRY_ETF_CODES), "weight"].sum())
        if w_stock >= 0.5:
            mode = "attack"
        elif w_ind >= 0.25:
            mode = "neutral"
        else:
            mode = "defense"
        rows.append({"w_stock": w_stock, "w_ind": w_ind, "mode": mode, "ret": float(r["daily_return"])})
    df = pd.DataFrame(rows)
    if df.empty:
        return {}
    out = {
        "avg_w_stock": float(df["w_stock"].mean()),
        "avg_w_ind": float(df["w_ind"].mean()),
        "attack_day_frac": float((df["mode"] == "attack").mean()),
        "neutral_day_frac": float((df["mode"] == "neutral").mean()),
        "defense_day_frac": float((df["mode"] == "defense").mean()),
    }
    for mode in ("attack", "neutral", "defense"):
        sub = df[df["mode"] == mode]["ret"]
        out[f"port_on_{mode}"] = float((1.0 + sub).prod() - 1.0) if len(sub) else 0.0
    return out


# ---------------------------------------------------------------------------
# 单组实验的执行（子进程里跑）
# ---------------------------------------------------------------------------

async def _run_one_async(
    suite: Suite, exp: Dict[str, Any], output_root: str, log: logging.Logger
) -> Dict[str, Any]:
    """同一 event loop 内：连库 → 回测 → 关库（避免 asyncio.run 二次关闭 Mongo）。"""
    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.strategy_management.pipeline import StrategyPipeline
    from zstock.strategy_management.script.backtester import Backtester

    exp_id = exp["id"]
    t0 = time.time()
    out_dir = f"output/{suite.out_subdir}/{exp_id}"
    summary: Dict[str, Any] = {
        "id": exp_id,
        "status": "running",
        "started_at": datetime.now().isoformat(timespec="seconds"),
    }
    for key in suite.extra_summary_fields:
        summary[key] = exp.get(key)
    try:
        await init_zstock_database()
        pipe = StrategyPipeline(config_override=deepcopy(exp.get("config_override") or {}))
        fee = float((pipe.config.get("backtest") or {}).get("fee_rate", 0.0015))
        capital = float((pipe.config.get("backtest") or {}).get("initial_capital", 10_000_000))
        bt = Backtester(strategy_pipeline=pipe, initial_capital=capital, fee_rate=fee)
        result = await bt.run_real_data(
            exp["start"],
            exp["end"],
            use_precomputed_factors=True,
            strategy_config=pipe.config,
            output_dir=out_dir,
            verbose=False,
            save_outputs=True,
            ohlcv_query_concurrency=4,
            ohlcv_batch_size=60,
        )
        m = result.metrics or {}
        curve = pd.DataFrame({
            "date": pd.to_datetime(result.daily_returns.index),
            "equity": result.equity_curve.values,
            "daily_return": result.daily_returns.values,
        })
        summary.update({
            "status": "ok",
            "elapsed_sec": round(time.time() - t0, 1),
            "total_return": float(m.get("total_return", 0.0)),
            "annualized_return": float(m.get("annualized_return", 0.0)),
            "max_drawdown": float(m.get("max_drawdown", 0.0)),
            "sharpe": float(m.get("sharpe", 0.0)),
            "rebalance_count": int(m.get("rebalance_count", 0)),
            "total_cost": float(m.get("total_cost", 0.0)),
            "total_return_gross": float(m.get("total_return_gross", 0.0)),
            "avg_turnover": float(m.get("avg_turnover", 0.0)),
            "output_dir": out_dir,
        })
        if suite.year_stats_years:
            for year in suite.year_stats_years:
                summary.update(_year_stats(curve, year))
        if suite.exposure_stats:
            flat_hold: List[Dict[str, Any]] = []
            for snap in (result.holdings_log or []):
                for h in snap.get("holdings") or []:
                    row = {"trade_date": snap.get("trade_date")}
                    row.update(h)
                    flat_hold.append(row)
            hold = pd.DataFrame(flat_hold) if flat_hold else pd.DataFrame()
            if not hold.empty:
                summary.update(_exposure_stats(hold, curve))
        log.info(
            "✅ %s %s~%s ret=%.2f%% sharpe=%.2f elapsed=%.0fs",
            exp_id, exp["start"], exp["end"],
            100 * summary["total_return"], summary["sharpe"], summary["elapsed_sec"],
        )
    except Exception as e:
        summary["status"] = "error"
        summary["error"] = f"{type(e).__name__}: {e}"
        summary["traceback"] = traceback.format_exc()
        summary["elapsed_sec"] = round(time.time() - t0, 1)
        log.error("❌ %s failed: %s", exp_id, e)
    finally:
        try:
            await close_zstock_database()
        except Exception:
            pass

    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    with open(root / f"{exp_id}.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return summary


def _run_one(suite_key: str, exp: Dict[str, Any], output_root: str) -> Dict[str, Any]:
    """子进程入口：跑单组回测并返回摘要。"""
    os.environ["PYTHONPATH"] = str(PROJECT_ROOT)
    # 压低单进程 Mongo 查询并发，避免双进程打满
    os.environ.setdefault("ZSTOCK_OHLCV_CONCURRENCY", "4")
    os.environ.setdefault("ZSTOCK_OHLCV_BATCH", "60")

    from zstock.common.logging_setup import setup_logging

    suite = SUITES[suite_key]
    exp_id = exp["id"]
    logger_name = f"{suite.key}_{exp_id}"
    setup_logging(
        logger_name,
        stamped=False,
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )
    log = logging.getLogger(logger_name)
    return asyncio.run(_run_one_async(suite, exp, output_root, log))


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="过夜对照回测（book / night / xs_bull 三套实验共用一个跑法）")
    parser.add_argument("--suite", required=True, choices=sorted(SUITES), help="跑哪一组实验")
    parser.add_argument("--workers", type=int, default=None, help="并行进程数，默认按套件给的护 Mongo 默认值")
    parser.add_argument("--only", default="", help="只跑这些 id，逗号分隔")
    args = parser.parse_args(argv)

    suite = SUITES[args.suite]

    from zstock.common.logging_setup import setup_logging

    setup_logging(
        f"{suite.key}_backtests",
        stamped=False,
        file_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
        console_fmt="%(asctime)s  %(levelname)-7s  %(message)s",
    )

    exps = suite.experiments_fn()
    if args.only.strip():
        allow = {x.strip() for x in args.only.split(",") if x.strip()}
        exps = [e for e in exps if e["id"] in allow]
    workers_requested = args.workers if args.workers is not None else suite.default_workers
    workers = max(1, min(int(workers_requested), suite.max_workers))
    out_root = Path(__file__).resolve().parent / "output" / suite.out_subdir
    out_root.mkdir(parents=True, exist_ok=True)
    meta = {
        "suite": suite.key,
        "workers": workers,
        "n_experiments": len(exps),
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "ids": [e["id"] for e in exps],
    }
    with open(out_root / "_meta.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    logger.info("[%s] %s启动 n=%s workers=%s → %s", suite.key, suite.description, len(exps), workers, out_root)
    results: List[Dict[str, Any]] = []
    # ProcessPool：每进程独立 Mongo 连接；workers 受套件上限约束
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futs = {
            pool.submit(_run_one, suite.key, exp, str(out_root)): exp["id"]
            for exp in exps
        }
        for fut in as_completed(futs):
            exp_id = futs[fut]
            try:
                results.append(fut.result())
            except Exception as e:
                logger.error("worker crash %s: %s", exp_id, e)
                results.append({"id": exp_id, "status": "error", "error": str(e)})

    df = pd.DataFrame(results)
    sort_cols = [c for c in ("knob", "year") if c in df.columns] or (["id"] if "id" in df.columns else [])
    if sort_cols:
        df = df.sort_values(sort_cols)
    csv_path = out_root / "summary.csv"
    df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    with open(out_root / "summary.json", "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    meta["finished_at"] = datetime.now().isoformat(timespec="seconds")
    meta["ok"] = int((df.get("status") == "ok").sum()) if "status" in df.columns else 0
    meta["error"] = int((df.get("status") == "error").sum()) if "status" in df.columns else 0
    with open(out_root / "_meta.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    logger.info("[%s] 全部结束 ok=%s error=%s → %s", suite.key, meta["ok"], meta["error"], csv_path)
    return 0 if meta["error"] == 0 else 1


if __name__ == "__main__":
    # Windows 进程池需要
    raise SystemExit(main())
