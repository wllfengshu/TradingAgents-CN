"""实盘当日目标仓。

回测在同一个进程里连着跑，买入确认天数和黄金冷却留在内存里。
实盘每天新建进程，所以从 runtime_state.json 读昨天的状态，算完再写回。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

import pandas as pd

from zstock.strategy_management.pipeline import StrategyPipeline

logger = logging.getLogger(__name__)

STATE_PATH = (
    Path(__file__).resolve().parent / "script" / "output" / "runtime_state.json"
)
SHADOW_DIR = Path(__file__).resolve().parent / "script" / "output" / "shadow"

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
    """
    if not SHADOW_DIR.is_dir():
        return None
    files = sorted(p for p in SHADOW_DIR.glob("*.json") if p.stem < day)
    if not files:
        return None
    try:
        payload = json.loads(files[-1].read_text(encoding="utf-8"))
    except Exception:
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
) -> Dict[str, Any]:
    """按行情截止日 signal 日算目标仓，落盘文件名/trade_date 用 snapshot_trade_date。

    夜跑在 T 日收盘后运行：signal=T 日行情，snapshot=T 的下一工作日，供次日盘前读。
    """
    from zstock.common.utils.common_utils import normalize_code, normalize_date
    from zstock.strategy_management.market_book import load_book_market_inputs

    signal_day = normalize_date(trade_date)
    label_day = normalize_date(snapshot_trade_date or trade_date)
    SHADOW_DIR.mkdir(parents=True, exist_ok=True)
    path = SHADOW_DIR / f"{label_day}.json"
    if path.is_file():
        logger.info("影子账快照已存在，本次强制重算并覆盖: %s", path)

    current_positions = _load_previous_shadow_positions(label_day)
    book = await load_book_market_inputs(signal_day)
    summary = await run_daily_target(
        signal_day,
        current_positions=current_positions,
        total_capital=SHADOW_REFERENCE_CAPITAL,
        index_bars=book.index_bars,
        index_closes=book.index_closes,
        asset_closes=book.asset_closes,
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
    payload = {
        "trade_date": label_day,
        "signal_trade_date": signal_day,
        "market_grade": summary.get("market_grade"),
        "book_state": summary.get("book_state"),
        "regime": summary.get("regime"),
        "holdings": holdings,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    logger.info("影子账快照已覆盖写入: %s", path)
    return payload
