"""实盘当日目标仓。

回测在同一个进程里连着跑，买入确认天数、入场价和风险仓系数留在内存里。
实盘每天新建进程，所以从 runtime_state.json 读昨天的状态，算完再写回。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional

import pandas as pd

from zstock.strategy_management.pipeline import StrategyPipeline

logger = logging.getLogger(__name__)

STATE_PATH = (
    Path(__file__).resolve().parent / "script" / "output" / "runtime_state.json"
)

# 影子账不接真实券商，没有真实资金/净值可查，用固定参考资金做权重→股数
# 换算和换手成本估算——这是纯信号层的 sim，不涉及真实下单，不需要跟踪真实
# 复利净值（真正下单的路径是 web/backend/signal_service.py 的
# StrategySignalService，那边 total_capital 来自真实 QMT 账户）。
SHADOW_REFERENCE_CAPITAL = 1e7


async def run_daily_target(
    trade_date: str,
    *,
    state_path: Optional[str] = None,
    **kwargs: Any,
) -> dict:
    pipe = StrategyPipeline()
    pipe.bind_runtime_state(state_path or str(STATE_PATH))
    return await pipe.execute_full_pipeline(trade_date=trade_date, **kwargs)


def _load_previous_shadow_positions(day: str) -> Optional[pd.DataFrame]:
    """影子账没有真实券商持仓可查，用自己上一个有记录的交易日的影子持仓做
    延续性。

    硬止损 / 移动止盈 / 换手缓冲 / 回撤刹车都是靠 execute_full_pipeline 的
    current_positions 参数才会生效（见 pipeline.py 的 _stops_from_positions /
    turnover_controller 等），不传就永远不会触发。之前这里每天都不传，等于
    影子账天天从零算一遍，这些风控规则从没在影子账里被真正跑过，这份影子账
    也就没法用来观察"按这套风控跑会是什么样"。

    2026-12-19 起快照存 PostgreSQL，严格取 trade_date < day 的最近一份。
    """
    from zstock.data_management import shadow_store

    payload = shadow_store.previous_snapshot(day)
    if not payload:
        return None
    holdings = payload.get("holdings") or []
    rows = [
        {"code": h.get("code"), "weight": float(h.get("weight") or 0.0)}
        for h in holdings
        if h.get("code")
    ]
    if not rows:
        return None
    return pd.DataFrame(rows)


async def write_shadow_snapshot(
    trade_date: str,
    *,
    snapshot_trade_date: Optional[str] = None,
    broker_account: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """按行情截止日 signal 日算目标仓，写库 trade_date 用 snapshot_trade_date。

    broker_account 是券商真实持仓（XtQuantExecutor.account_snapshot）。给了就以它为
    当前持仓：没成交的单、盘中卖掉的票都能看到。没给才沿用上一份影子持仓。

    夜跑在 T 日收盘后运行：signal=T 日行情，snapshot=T 的下一工作日，供次日盘前读。
    """
    from zstock.common.utils.common_utils import normalize_code, normalize_date
    from zstock.strategy_management.market_book import load_index_closes

    from zstock.data_management import shadow_store

    signal_day = normalize_date(trade_date)
    label_day = normalize_date(snapshot_trade_date or trade_date)
    if shadow_store.load_snapshot(label_day):
        logger.info("影子账快照 %s 已存在，本次强制重算并覆盖", label_day)

    if broker_account is not None:
        # 只传代码和权重：买入价由策略按前复权价查，券商成本价除权后不可比
        current_positions = pd.DataFrame(
            [
                {"code": h["code"], "weight": float(h["weight"])}
                for h in broker_account.get("holdings") or []
            ],
            columns=["code", "weight"],
        )
    else:
        current_positions = _load_previous_shadow_positions(label_day)
    # 夜跑在 signal_day 收盘后运行：必须包含 signal_day 当日收盘，否则灯色/
    # 波动/目标仓会整体晚一天（detector 是按含当日收盘重放的）。
    index_closes = await load_index_closes(signal_day, include_trade_date=True)
    summary = await run_daily_target(
        signal_day,
        current_positions=current_positions,
        total_capital=SHADOW_REFERENCE_CAPITAL,
        index_closes=index_closes,
        respect_book_rebalance_band=True,  # 与回测同一口径
    )
    frame = (summary.get("results") or {}).get("final_holdings")
    holdings = []
    if frame is not None and not getattr(frame, "empty", True):
        for _, row in frame.iterrows():
            weight = float(row.get("weight") or 0)
            if weight <= 1e-6:
                continue
            holdings.append(
                {"code": normalize_code(str(row.get("code"))), "weight": round(weight, 6)}
            )
    regime = str(summary.get("volatility_regime") or "").strip().lower()
    if regime not in ("low", "normal", "high"):
        regime = "uncomputed"
    vol_pct = None
    try:
        from zstock.strategy_management.market_book import vol_percentile

        vol_pct = vol_percentile(index_closes) if index_closes else None
    except Exception:
        logger.exception("影子账写入波动分位失败")
    payload = {
        "trade_date": label_day,
        "signal_trade_date": signal_day,
        "market_grade": summary.get("market_grade"),
        "book_state": summary.get("book_state"),
        "volatility_regime": regime,
        "vol_percentile": None if vol_pct is None else round(float(vol_pct), 4),
        "holdings": holdings,
        "positions_source": "shadow" if broker_account is None else "broker",
    }
    if not shadow_store.save_snapshot(payload):
        raise RuntimeError(f"影子账快照 {label_day} 写库失败")
    logger.info("影子账快照已覆盖写入 PostgreSQL: trade_date=%s", label_day)
    return payload
