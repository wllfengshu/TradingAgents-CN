# -*- coding: utf-8 -*-
"""跑单个 unlock_recovery_pct 候选值，一个进程只跑一组，跑完就退出释放内存。
用法: python _sleeve_lock_ab_one.py <tag> <unlock_pct_or_empty>
"""
import asyncio
import copy
import logging
import sys

from zstock.common.utils.db_utils import init_zstock_database, close_zstock_database
from zstock.strategy_management.script.backtester import Backtester


async def main():
    tag = sys.argv[1]
    unlock_arg = sys.argv[2] if len(sys.argv) > 2 else ""

    logging.getLogger("zstock").setLevel(logging.WARNING)
    await init_zstock_database()
    try:
        from zstock.common.config.strategy_config import load_strategy_params
        params = copy.deepcopy(load_strategy_params())
        dd_cfg = {"enabled": True, "peak_lookback_days": 120, "trigger_drawdown": -0.08}
        if unlock_arg:
            dd_cfg["unlock_recovery_pct"] = float(unlock_arg)
        params.setdefault("book_regime", {})
        params["book_regime"]["stock_sleeve_drawdown_lock"] = dd_cfg

        bt = Backtester(initial_capital=10_000_000, fee_rate=0.0015)
        bt.stamp_tax = 0.0005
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
    finally:
        await close_zstock_database()


if __name__ == "__main__":
    asyncio.run(main())
