"""择时对比：有风格(1.37.1 预算表) vs 现宏观(闸门+波动三档)，并对照两次回测持仓。

用法:
  python -m zstock.strategy_management.script.analyze_etf_timing_style_vs_now --start 2024-01-02 --end 2024-12-31
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from zstock.common.book_codes import INDUSTRY_ETFS
from zstock.common.utils.common_utils import normalize_code, normalize_date
from zstock.strategy_management.market_book import (
    replay_volatility_brake,
    risk_scale_for_volatility_regime,
)
from zstock.strategy_management.sentiment import score_market_from_closes

ETF = {normalize_code(c) for c in INDUSTRY_ETFS}

OLD_EQUITY_SCALE = {
    "light": {"green": 1.0, "yellow": 0.5, "red": 0.0},
    "style": {"momentum": 1.0, "neutral": 0.5, "reversal": 0.2},
    "cap": 0.4,
}

NEW_VOL_BRAKE = {
    "enabled": True,
    "vol_window": 20,
    "lookback_days": 252,
    "regime_low_max": 0.5,
    "regime_high_min": 0.7,
    "low_regime_scale": 1.0,
    "normal_regime_scale": 0.8,
    "high_regime_scale": 0.5,
    "confirm_days": 5,
}


OLD_VOL_LINEAR = {
    "enabled": True,
    "vol_window": 20,
    "lookback_days": 252,
    "start_percentile": 0.7,
    "max_percentile": 0.9,
}

DEFAULT_OLD_HOLDINGS = (
    "zstock/strategy_management/script/output/launch_acceptance_20261218_180222/"
    "backtest/backtest_holdings_20261218_185747.csv"
)
DEFAULT_NEW_HOLDINGS = (
    "zstock/strategy_management/script/output/launch_acceptance_20261221_120344/"
    "backtest/backtest_holdings_20261221_133359.csv"
)


def equity_budget_old(grade: str, style: str, table: dict) -> float:
    lights = dict(table.get("light") or {})
    styles = dict(table.get("style") or {})
    cap = table.get("cap")
    light = str(grade or "yellow").lower()
    reg = str(style or "neutral").lower()
    if light not in lights:
        light = "yellow"
    if reg not in styles:
        reg = "neutral"
    room = float(lights[light]) * float(styles[reg])
    room = max(0.0, min(1.0, room))
    if cap is not None:
        room = min(room, float(cap))
    return room


def vol_scale_linear_old(percentile: Optional[float]) -> float:
    from zstock.strategy_management.sleeve_combine import risk_scale_for_drawdown

    if percentile is None:
        return 1.0
    # 与 pipeline 曾用的分位→scale 一致：深度 = 分位取负走 drawdown 插值
    start = float(OLD_VOL_LINEAR["start_percentile"])
    cap = float(OLD_VOL_LINEAR["max_percentile"])
    return risk_scale_for_drawdown(-float(percentile), cap, start=start)


def etf_weight_sum(holdings: pd.DataFrame, d: str) -> float:
    sub = holdings[
        (holdings["trade_date"] == d)
        & (holdings["code"].isin(ETF))
        & (holdings["weight"] > 1e-4)
    ]
    return float(sub["weight"].sum()) if not sub.empty else 0.0


def load_holdings(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["code"] = df["code"].map(lambda x: normalize_code(str(x)))
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    return df


async def _run(start: str, end: str, old_h: str, new_h: str) -> int:
    from datetime import datetime, timedelta

    from zstock.common.utils.db_utils import close_zstock_database, init_zstock_database
    from zstock.data_management.query_service import get_data_query_service
    from zstock.factor_management.factors_market import MarketFactors
    await init_zstock_database()
    try:
        qs = get_data_query_service()
        lookback = (
            datetime.strptime(start, "%Y-%m-%d") - timedelta(days=500)
        ).strftime("%Y-%m-%d")
        frames = await qs.get_ohlcv_batch(["399300"], lookback, end, period="daily")
        idx = frames.get("399300")
        if idx is None or idx.empty:
            print("无指数数据")
            return 2
        idx = idx.copy()
        idx["trade_date"] = idx["trade_date"].astype(str).str[:10]
        idx = idx.sort_values("trade_date")
        closes = idx["close"].astype(float).tolist()
        dates = idx["trade_date"].tolist()

        params = {"market_factors": {"ma_window": 120, "trend_band": 0.03, "confirm_days": 5, "trend_release": 0.0}}
        ma_w = 120
        confirm = 5

        # 灯：逐日重放
        lights: List[str] = []
        state, streak = "yellow", 0
        for i in range(len(closes)):
            chunk = closes[: i + 1]
            if len(chunk) < ma_w:
                lights.append("yellow")
                continue
            gap = MarketFactors.trend_gap(
                pd.DataFrame({"close": chunk}), ma_window=ma_w
            )
            raw = score_market_from_closes(chunk, params=params)
            # score_market_from_closes 内部带状态机；为对齐生产需逐日调用整段
            pass

        # 改用逐日 score_market_from_closes 重放整段
        lights = []
        for i in range(len(closes)):
            if i + 1 < ma_w:
                lights.append("yellow")
            else:
                r = score_market_from_closes(closes[: i + 1], params=params)
                lights.append(str(r.get("market_risk_level") or "yellow").lower())

        styles: List[str] = []
        mom_th, rev_th = 0.05, -0.05
        for i in range(len(dates)):
            sub = idx.iloc[: i + 1]["close"].astype(float)
            ac = MarketFactors.rank_autocorr(sub)
            if ac is None or ac != ac:
                reg = "neutral"
            elif ac > mom_th:
                reg = "momentum"
            elif ac < rev_th:
                reg = "reversal"
            else:
                reg = "neutral"
            styles.append(reg)

        vol_snaps = replay_volatility_brake(closes, NEW_VOL_BRAKE)
        old_h_df = load_holdings(old_h)
        new_h_df = load_holdings(new_h)

        rows = []
        for i, d in enumerate(dates):
            if d < start or d > end:
                continue
            g = lights[i]
            reg = styles[i]
            bud = equity_budget_old(g, reg, OLD_EQUITY_SCALE)
            snap = vol_snaps[i] if i < len(vol_snaps) else None
            vol_p = snap.percentile if snap else None
            new_scale = snap.scale if snap else 1.0
            old_vscale = vol_scale_linear_old(vol_p)
            # 旧版组合层：风险预算 = bud，再乘波动(与 equity 叠乘取 min 曾存在；近似 bud*old_vscale)
            old_eff_room = bud * old_vscale
            # 新版：红灯 gate 0；否则风险腿 scale=new_scale（黄灯 A 不缩 ETF 预算上限，只缩合成后）
            new_gate_open = g != "red"
            rows.append(
                dict(
                    trade_date=d,
                    light=g,
                    style=reg,
                    old_industry_room=bud,
                    old_vol_scale=round(old_vscale, 3),
                    old_eff_room=round(old_eff_room, 3),
                    new_vol_regime=snap.confirmed_regime if snap else "",
                    new_risk_scale=round(new_scale, 3),
                    etf_sum_old=round(etf_weight_sum(old_h_df, d), 4),
                    etf_sum_new=round(etf_weight_sum(new_h_df, d), 4),
                    new_gate_open=new_gate_open,
                )
            )

        df = pd.DataFrame(rows)
        print(f"区间 {start}~{end}  共 {len(df)} 日\n")
        print("=== 1) 理论择时：旧 industry_room (灯×风格×cap) 分布 ===")
        print(df.groupby("light")["old_industry_room"].agg(["mean", "min", "max"]).round(3))
        print(df.groupby("style")["old_industry_room"].mean().round(3))
        print("old_eff_room (×旧波动线性) mean", round(df["old_eff_room"].mean(), 3))
        print("new_risk_scale mean", round(df["new_risk_scale"].mean(), 3))

        only_new = df[(df["etf_sum_old"] < 1e-3) & (df["etf_sum_new"] > 0.05)]
        print(f"\n=== 2) 持仓：仅新版有行业ETF ({len(only_new)} 天) — 灯/风格/old_room ===")
        if not only_new.empty:
            print(only_new.groupby(["light", "style"]).size().to_string())
            print("old_industry_room 描述:\n", only_new["old_industry_room"].describe().round(3))

        both = df[(df["etf_sum_old"] > 0.05) & (df["etf_sum_new"] > 0.05)]
        if not both.empty:
            both = both.copy()
            both["wt_gap"] = both["etf_sum_new"] - both["etf_sum_old"]
            print(f"\n=== 3) 两边都有ETF时 权重差 (new-old) 与旧 room 相关 ===")
            print("median wt_gap pp", round(100 * both["wt_gap"].median(), 1))
            print("按 old_industry_room 分组 median wt_gap:")
            print(both.groupby(pd.cut(both["old_industry_room"], [0, 0.11, 0.21, 0.41]))["wt_gap"].median().round(3))

        print("\n=== 4) 择时机制对照（文字）===")
        print("旧：每个交易日 industry_room = min(cap, 灯系数×风格系数)；红灯=0；黄灯×0.5；")
        print("    反转×0.2 等；再在合成时 cap_stock/fit_industry；波动分位线性缩仓叠乘。")
        print("新：灯=开仓闸（黄=股不新开，ETF仍可买）；非红灯 industry 预算因子≈1；")
        print("    合成后再用波动三档(1/0.8/0.5)缩整条风险腿。无 detect_style。")
        return 0
    finally:
        await close_zstock_database()


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--start", default="2024-01-02")
    p.add_argument("--end", default="2024-12-31")
    p.add_argument("--old-holdings", default=DEFAULT_OLD_HOLDINGS)
    p.add_argument("--new-holdings", default=DEFAULT_NEW_HOLDINGS)
    args = p.parse_args()
    return asyncio.run(_run(normalize_date(args.start), normalize_date(args.end), args.old_holdings, args.new_holdings))


if __name__ == "__main__":
    raise SystemExit(main())
