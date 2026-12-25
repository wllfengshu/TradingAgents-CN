"""9:15 集合竞价早盘内核：由盘中任务首拍触发，原独立 9:15 早盘任务已并入盘中。

生产链路：intraday_0930 在 9:15~9:20 窗口首拍调用本模块（每天一次），执行体
复用 morning_0927 的读影子账 → 校验 → 集合竞价宽价报单 → 回执 → 报告 → 企微。
手工调试入口仍在 morning_0927.py（--run-once）。

调用方（盘中任务）已建好 executor 并 poll 过回报，这里注入复用、不再重复建连/poll。
早盘报告仍单独落 output/morning/<日期>.md，盘中报告里另带一段概要。
"""
from __future__ import annotations

import logging
from datetime import datetime, time as time_obj
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# 9:15 集合竞价报单窗口：9:15~9:20 内首拍执行（9:20 后不可撤单，所以最晚 9:20 前报完）。
# 给出到 9:25 的容忍窗口以覆盖调度延迟与手动「立即跑」，但集合竞价撮合在 9:25 结束，
# 超过 9:25 报进去的单只能等 9:30 连续竞价，失去开盘价成交意义，故窗口上界取 9:25。
_AUCTION_START = time_obj(9, 15)
_AUCTION_END = time_obj(9, 25)


def should_run_morning_auction(now: datetime, *, done_day: str) -> bool:
    """当天 9:15~9:25 且尚未跑过集合竞价报单（done_day 守卫，每天一次）。

    done_day 由调用方在本拍成功执行后写入；影子账缺失/校验失败等返回 error 时
    不写 done_day，下一拍（仍在窗口内）会重试，避免一次性故障整天漏报。
    """
    day = now.strftime("%Y-%m-%d")
    if done_day == day:
        return False
    return _AUCTION_START <= now.time() < _AUCTION_END


async def run_morning_auction_async(
    day: str,
    *,
    executor: Any,
    now: Optional[datetime] = None,
    submit_to_broker: bool = True,
    push_wecom: bool = True,
    auction_wide_price: Optional[bool] = None,
    buy_cap_at_open: bool = False,
) -> Dict[str, Any]:
    """执行早盘集合竞价报单；任何异常收敛为 result，不向外抛。

    executor 由盘中任务注入（已 poll 过回报），这里 poll_reports=False 不再重复轮询。
    submit_to_broker=False 是补跑专用：照常生成订单并落库 created，但不向 QMT 报单。
    """
    from .morning_0927 import _run_async

    return await _run_async(
        day, executor=executor, poll_reports=False,
        submit_to_broker=submit_to_broker, push_wecom=push_wecom,
        auction_wide_price=auction_wide_price, buy_cap_at_open=buy_cap_at_open,
    )
