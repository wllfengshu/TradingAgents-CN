# -*- coding: utf-8 -*-
"""stock_sleeve_drawdown_lock 回血解锁阈值对照：2026 全年，比较几个
unlock_recovery_pct 候选值 + 完全不加这个字段（等于旧行为，只能等灯色变才解锁）
+ 整个锁关掉（trigger_drawdown 实质不可能触发）三种边界。
"""
import asyncio
import json
import logging

from zstock.common.utils.db_utils import init_zstock_database, close_zstock_database
from zstock.strategy_management.script.backtester import Backtester


async def run_one(tag, book_cfg_patch):
    bt = Backtester(initial_capital=10_000_000, fee_rate=0.0015)
    bt.stamp_tax = 0.0005
    from zstock.common.config.strategy_config import load_strategy_params
    params = load_strategy_params()
    import copy
    params = copy.deepcopy(params)
    params.setdefault("book_regime", {})
    params["book_regime"].update(book_cfg_patch)
    result = await bt.run_real_data(
        "2026-01-01", "2026-12-08",
        use_precomputed_factors=True,
        strategy_config=params,
        save_outputs=False,
        verbose=False,
        ohlcv_query_concurrency=2,
        ohlcv_batch_size=40,
    )
    m = result.metrics or {}
    print(f"{tag}: ann_ret={m.get('annualized_return')} max_dd={m.get('max_drawdown')} sharpe={m.get('sharpe_ratio')}", flush=True)


async def main():
    logging.getLogger("zstock").setLevel(logging.WARNING)
    await init_zstock_database()
    try:
        await run_one("disabled", {"stock_sleeve_drawdown_lock": {"enabled": False}})
        await run_one("current(grade_only_unlock)", {"stock_sleeve_drawdown_lock": {"enabled": True, "peak_lookback_days": 120, "trigger_drawdown": -0.08}})
        for unlock in (-0.02, -0.03, -0.04, -0.05, -0.06):
            await run_one(
                f"unlock={unlock}",
                {"stock_sleeve_drawdown_lock": {"enabled": True, "peak_lookback_days": 120, "trigger_drawdown": -0.08, "unlock_recovery_pct": unlock}},
            )
    finally:
        await close_zstock_database()


if __name__ == "__main__":
    asyncio.run(main())
