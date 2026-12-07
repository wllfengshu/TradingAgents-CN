"""实盘当日目标仓。

回测在同一个进程里连着跑，买入确认天数和黄金冷却留在内存里。
实盘每天新建进程，所以从 runtime_state.json 读昨天的状态，算完再写回。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from zstock.strategy_management.pipeline import StrategyPipeline

STATE_PATH = (
    Path(__file__).resolve().parent / "script" / "output" / "runtime_state.json"
)
SHADOW_DIR = Path(__file__).resolve().parent / "script" / "output" / "shadow"


async def run_daily_target(
    trade_date: str,
    *,
    state_path: Optional[str] = None,
    **kwargs: Any,
) -> dict:
    pipe = StrategyPipeline()
    pipe.bind_runtime_state(state_path or str(STATE_PATH))
    return await pipe.execute_full_pipeline(trade_date=trade_date, **kwargs)


async def write_shadow_snapshot(trade_date: str) -> Dict[str, Any]:
    """把当天目标仓写成影子账。同一交易日已有记录则不再计算，避免买入确认天数算两次。"""
    import json

    from zstock.common.utils.common_utils import normalize_code, normalize_date

    day = normalize_date(trade_date)
    SHADOW_DIR.mkdir(parents=True, exist_ok=True)
    path = SHADOW_DIR / f"{day}.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    summary = await run_daily_target(day)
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
        "trade_date": day,
        "market_grade": summary.get("market_grade"),
        "book_state": summary.get("book_state"),
        "regime": summary.get("regime"),
        "holdings": holdings,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload
