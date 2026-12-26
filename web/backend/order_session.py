"""全天下单 + 日内风控会话编排（DEPRECATED：历史实现，订单页入口已下线）。

本模块**不在生产路由中暴露**，仅保留给历史单测（test/web/test/test_order_session.py）
和脚本引用；请勿在新代码中调用 ``OrderSessionRunner`` / ``run_order_session``。
生产由定时任务承担：``intraday_0930``（浮盈保护 + 14:00 午盘撤挂 + 14:55 盘尾避险）。
盘尾避险核心在 ``tail_hedge.py``，``tail_1456`` 仅为调试入口。本模块仅保留供测试或脚本引用；
生产请勿再依赖 ``OrderSessionRunner`` 长任务阻塞到收盘。

决策内核 ``IntradayBook`` 在 ``web/backend/job_scripts/intraday_book.py``。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time as time_obj, timedelta
from typing import Any, Dict, List, Optional

import pandas as pd

from web.backend.job_scripts.intraday_book import IntradayBook

logger = logging.getLogger(__name__)

_OPEN = time_obj(9, 30)
_CLOSE = time_obj(15, 0)
_STOP_AFTER = time_obj(14, 50)


class OrderSessionRunner:
    """驱动一整个交易日的下单 + 日内风控循环。

    ``pipeline`` 是已构造好的 OrderManagementPipeline（含注入的 executor /
    strategy / db）。本类复用它的 ``execute_full_pipeline`` 做开盘下单、复用
    它的 executor 查持仓/委托/行情与提交撤单；IntradayBook 状态由本类持有，
    每个 runner 实例对应一个交易日会话。
    """

    def __init__(self, pipeline) -> None:
        self._pipe = pipeline
        self._executor = pipeline._xtquant_executor
        self._strategy = pipeline._execution_strategy
        self._intraday = IntradayBook()
        self._intraday_seq = 0

    async def run(
        self,
        target_positions: pd.DataFrame,
        *,
        current_positions: Optional[pd.DataFrame] = None,
        trade_date: Optional[str] = None,
        price_map: Optional[Dict[str, float]] = None,
        total_capital: Optional[float] = None,
        strategy: Optional[str] = None,
        clocks: Optional[List[datetime]] = None,
        prices_at=None,
        sleeper=None,
    ) -> Dict[str, Any]:
        """开盘下单 → 每 5 分钟风控 tick → 收盘。

        clocks / prices_at / sleeper 供测试注入；生产环境全用默认值，内部用
        asyncio.sleep 真实等待，会阻塞到 15:00，调用方必须当后台 job 跑。
        """
        times = list(clocks) if clocks else await self._live_clocks(sleeper)
        opened = await self._pipe.execute_full_pipeline(
            target_positions,
            current_positions=current_positions,
            trade_date=trade_date,
            price_map=price_map,
            total_capital=total_capital,
            strategy=strategy,
        )
        day = str(trade_date or times[0].strftime("%Y-%m-%d"))[:10]
        self._arm_intraday(target_positions, price_map or {}, day)
        if prices_at is None:
            prices_at = self._default_prices_at
        applied: List[dict] = []
        for now in times[1:]:
            if now.time() >= _CLOSE:
                break
            self._abort_checkpoint()
            prices = dict(price_map or {})
            if prices_at is not None:
                prices.update(prices_at(now) or {})
            # tick 前先轮询券商回报，把委托状态推进到最新，否则 14:00 重挂 /
            # 14:50 买回会把早成交的单当成未成交，重复下单。轮询失败只记日志。
            try:
                await self._executor.poll_broker_reports()
            except Exception:
                logger.exception("intraday tick 轮询券商回报失败，本次 tick 按旧状态继续")
            actions = self._intraday.tick(now, prices, await self._open_order_rows())
            applied.extend(await self._dispatch_intraday(actions, day))
            if sleeper is not None:
                await sleeper(0)
        result: Dict[str, Any] = {"status": opened.get("status"), "open": opened, "intraday": applied}
        if opened.get("status") == "failed":
            # 开盘下单失败时顶层要带 error，否则调用方只读 status 看不出原因。
            result["error"] = opened.get("error")
        return result

    @staticmethod
    def _abort_checkpoint() -> None:
        """web 后台任务的终止检查——这是编排层职责，故从 zstock 移到此处。

        之前在 zstock.pipeline 里检查 web 任务标记，等于策略层感知了"日内
        任务运行"，分层错误。这里由 web 层直接查 job_context。
        """
        from zstock.common.job_context import check_job_aborted

        check_job_aborted()

    async def _live_clocks(self, sleeper) -> List[datetime]:
        wait = sleeper or asyncio.sleep
        now = self._strategy._now_shanghai() or datetime.now()
        clocks = [now]
        while True:
            now = self._strategy._now_shanghai() or datetime.now()
            if now.time() >= _CLOSE:
                break
            nxt = self._next_five(now)
            if nxt.time() > _STOP_AFTER and now.time() >= _STOP_AFTER:
                break
            delay = max(0.0, (nxt - now).total_seconds())
            await wait(delay)
            clocks.append(nxt)
            if nxt.time() >= _STOP_AFTER:
                break
        return clocks

    @staticmethod
    def _next_five(now: datetime) -> datetime:
        slot = (now.minute // 5) * 5
        base = now.replace(minute=slot, second=0, microsecond=0)
        if base <= now:
            base = base + timedelta(minutes=5)
        return base

    def _arm_intraday(self, target_positions: pd.DataFrame, prices: Dict[str, float], day: str) -> None:
        from zstock.common.utils.common_utils import normalize_code

        codes = []
        if target_positions is not None and not target_positions.empty and "code" in target_positions.columns:
            for _, row in target_positions.iterrows():
                weight = float(row.get("weight") or 0.0)
                if weight > 1e-8:
                    codes.append(str(row["code"]))
        self._intraday.note_targets(codes)
        positions = self._executor.get_positions() or []
        for pos in positions:
            code = normalize_code(str(pos.get("code") or ""))
            cost = float(pos.get("cost_price") or prices.get(code) or 0.0)
            self._intraday.sync(
                code,
                int(pos.get("volume") or 0),
                int(pos.get("can_use_volume") or 0),
                cost,
            )
        self._intraday.on_open(prices, day)

    def _default_prices_at(self, now) -> Dict[str, float]:
        codes = sorted(set(self._intraday.lots.keys()) | set(self._intraday.day_target))
        if not codes:
            return {}
        try:
            return self._executor.get_price_map(codes)
        except Exception:
            logger.exception("run_session 默认行情源取价失败，本次 tick 空转")
            return {}

    async def _open_order_rows(self) -> List[dict]:
        try:
            docs = await self._executor.query_all_orders()
        except Exception as e:
            logger.warning("查询在途委托失败，本次 tick 按空委托集合继续: %s", e)
            return []
        rows = []
        for doc in docs or []:
            status = str(doc.get("status") or "")
            if status in {"filled", "cancelled", "rejected"}:
                continue
            rows.append(
                {
                    "code": doc.get("code") or doc.get("stock_code"),
                    "order_id": doc.get("order_id"),
                    "side": doc.get("side") or doc.get("direction"),
                    "volume": doc.get("volume") or 0,
                    "filled_volume": doc.get("filled_volume") or 0,
                }
            )
        return rows

    async def _dispatch_intraday(self, actions: List[dict], day: str) -> List[dict]:
        from zstock.common.entity.order_entity import Order

        done = []
        for action in actions:
            kind = str(action.get("action") or "")
            if kind == "cancel":
                order_id = str(action.get("order_id") or "")
                if order_id:
                    await self._executor.cancel_order(order_id)
                done.append(action)
                continue
            if kind == "cancel_then_resubmit":
                # 撤单可能失败，失败就不提交新单（避免新旧两单并存超买超卖）。
                order_id = str(action.get("order_id") or "")
                cancel_ok = True
                if order_id:
                    cancel_ok = await self._executor.cancel_order(order_id)
                if not cancel_ok:
                    logger.error(
                        "14:00重挂：撤单 %s 失败，旧委托可能仍在场内有效，"
                        "不再提交新单（避免新旧两单并存超买超卖）", order_id,
                    )
                    done.append({**action, "action": "cancel_failed_skip_resubmit"})
                    continue
                side = str(action.get("side") or "buy")
                volume = int(action.get("volume") or 0)
                price = float(action.get("price") or 0.0)
                if volume <= 0 or price <= 0:
                    done.append(action)
                    continue
                self._intraday_seq += 1
                order = Order(
                    order_id=f"INTRA-{day}-{self._intraday_seq}",
                    stock_code=str(action.get("code") or ""),
                    direction=side,
                    volume=volume,
                    price_type="limit",
                    price=price,
                )
                await self._executor.submit_order(order)
                done.append(action)
                continue
            side = str(action.get("side") or ("sell" if kind == "sell" else "buy"))
            volume = int(action.get("volume") or 0)
            price = float(action.get("price") or 0.0)
            if volume <= 0 or price <= 0:
                continue
            self._intraday_seq += 1
            order = Order(
                order_id=f"INTRA-{day}-{self._intraday_seq}",
                stock_code=str(action.get("code") or ""),
                direction=side,
                volume=volume,
                price_type="limit",
                price=price,
            )
            await self._executor.submit_order(order)
            done.append(action)
        return done


async def run_order_session(pipeline, target_positions: pd.DataFrame, **kwargs) -> Dict[str, Any]:
    """便捷入口：用一个 pipeline + 目标持仓跑一次全天会话。"""
    return await OrderSessionRunner(pipeline).run(target_positions, **kwargs)
