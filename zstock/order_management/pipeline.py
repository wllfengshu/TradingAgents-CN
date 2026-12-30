"""
执行层完整管道

协调订单生成、执行、成交回报处理等多个模块。

典型串联（无需额外桥接服务）::

    from zstock.strategy_management.live_target import run_daily_target
    strategy_summary = await run_daily_target(trade_date)
    target = strategy_summary['results']['final_holdings']  # code + weight
    exec_summary = await OrderManagementPipeline().execute_full_pipeline(
        target_positions=target,
    )

工作流：
1. 订单生成：目标持仓 → 订单列表（自动补行情/持仓/资金）
2. 策略执行：根据时间选择执行策略
3. 订单提交：通过 XtQuant 提交订单
4. （可选）目标股数 vs 券商对账；默认关闭，收盘后由 Web 盘后复盘 + 日结摘要做影子跟踪

职责边界：本层只做"单次下单执行"。"开盘后每 5 分钟日内风控、14:00 重挂、
14:50 撤单买回直到收盘"这套**日内编排**在 web/backend/order_session.py，
由 web 定时任务/下单会话驱动；zstock 只负责策略、影子持仓与单次执行。
"""

import asyncio
import logging
from typing import Dict, List, Optional

import pandas as pd

from zstock.common.utils.common_utils import normalize_code
from zstock.data_management.stores import order_store

from .orders import OrderGenerator, TradeSettlement
from .broker import SIMULATION_MODE_ERROR, XtQuantExecutor
from .timing import ExecutionStrategy

logger = logging.getLogger(__name__)

_EXEC_MODE_LABEL = {
    "twap_buy": "连续竞价 TWAP（先卖后买、买单拆多批）",
    "auction_sell": "开盘集合竞价",
    "final_buy": "收盘集合竞价",
    "closed": "休市/静默期（不接收申报）",
}


def _format_submission_error(
    *,
    exec_report: Dict,
    current_strategy: str,
    submitted_count: int,
    reused_count: int,
    deferred_count: int,
    failed_count: int,
    orders_generated: int,
) -> str:
    """给人看的提交失败说明（避免仅露出 twap_buy 等内部代号）。"""
    mode = _EXEC_MODE_LABEL.get(current_strategy, current_strategy)
    details = list(exec_report.get("failure_details") or [])
    if failed_count > 0:
        lines = [
            f"有 {failed_count} 只标的未完整提交委托（执行方式：{mode}）",
            f"本轮统计：新提交 {submitted_count} 笔、复用已有委托 {reused_count} 笔、"
            f"推迟 {deferred_count} 笔",
        ]
        if details:
            lines.append("原因：")
            lines.extend(f"- {d}" for d in details[:8])
        return "\n".join(lines)
    if deferred_count > 0:
        return (
            f"本时段推迟 {deferred_count} 笔委托未提交（{mode}）；"
            f"已新提交 {submitted_count} 笔"
        )
    return f"已生成 {orders_generated} 笔订单但未新提交任何委托（{mode}）"


def _volume_map(frame: pd.DataFrame) -> Dict[str, int]:
    from zstock.common.utils.common_utils import normalize_code

    if frame is None or frame.empty:
        return {}
    code_col = "stock_code" if "stock_code" in frame.columns else "code"
    out: Dict[str, int] = {}
    for _, row in frame.iterrows():
        code = normalize_code(str(row.get(code_col, "")))
        if not code:
            continue
        try:
            out[code] = int(row.get("volume", 0) or 0)
        except (TypeError, ValueError):
            out[code] = 0
    return out


class OrderManagementPipeline:
    """执行层完整管道：直接接收策略层 final_holdings。"""

    def __init__(
        self,
        order_generator=None,
        xtquant_executor=None,
        trade_settlement=None,
        execution_strategy=None,
        database_service=None,
        settle_poll_rounds: int = 2,
        settle_poll_interval_seconds: float = 2.0,
        reconcile_after_execution: bool = False,
        suppress_failure_alerts: bool = False,
        submit_to_broker: bool = True,
    ):
        """submit_to_broker=False：补跑/回放专用——照常 generate_orders + persist_orders
        （订单以 created 落库并带 qmt_submitted=False/backfill=True 标记），但在报单前
        收口：不调用 submit_order、不等成交、不做账户/持仓/对账。定时/立即跑不传，
        默认 True，行为与原来完全一致。
        """
        if order_generator is None:
            order_generator = OrderGenerator()

        if xtquant_executor is None:
            xtquant_executor = XtQuantExecutor()

        if trade_settlement is None:
            trade_settlement = TradeSettlement()

        if execution_strategy is None:
            execution_strategy = ExecutionStrategy()

        self._database_service = database_service
        self._order_generator = order_generator
        self._xtquant_executor = xtquant_executor
        self._trade_settlement = trade_settlement
        self._execution_strategy = execution_strategy
        self._pipeline_result: Dict = {}
        # 2026-12-14 新增（第三方代码审查报告claim 2，已核实）：之前订单
        # 提交完立刻查持仓、立刻对账——没给刚提交的订单留任何时间真正成交，
        # 正常的一批调仓几乎必然在对账时出现discrepancy（刚提交还没成交），
        # 被reconcile_target_vs_broker判成error，再被这里的逻辑强制改写成
        # status=failed，触发实时告警——真失败和"只是还没成交"完全没区分，
        # 真告警被这类假阳性淹没。这里在提交完、对账前插入一段有限轮询，
        # 给成交回报一点时间落地（测试传0跳过，不受真实sleep拖慢既有用例）。
        self._settle_poll_rounds = int(settle_poll_rounds)
        self._settle_poll_interval_seconds = float(settle_poll_interval_seconds)
        # 默认 False：提交后立刻按股数对账会在未成交时误报偏差；收盘核对由
        # 18:00 盘后复盘（影子权重 vs 实盘）承担。仅测试或特殊场景传 True。
        self._reconcile_after_execution = bool(reconcile_after_execution)
        # 早盘等场景由任务自己的企微收口推送，避免与 alert_session 汇总重复一条。
        self._suppress_failure_alerts = bool(suppress_failure_alerts)
        # 补跑模式：只落库不报单（见 __init__ 说明）。默认 True 不影响任何既有调用方。
        self._submit_to_broker = bool(submit_to_broker)

        logger.info("OrderManagementPipeline 初始化完成")

    @staticmethod
    def _codes_from_frame(df: Optional[pd.DataFrame]) -> List[str]:
        if df is None or df.empty:
            return []
        for col in ("stock_code", "code"):
            if col not in df.columns:
                continue
            out: List[str] = []
            for v in df[col].tolist():
                if v is None or str(v) in ("", "nan", "None"):
                    continue
                out.append(str(v))
            return out
        return []

    @staticmethod
    def _same_position_book(left: pd.DataFrame, right: pd.DataFrame) -> bool:
        return _volume_map(left) == _volume_map(right)

    async def execute_full_pipeline(
        self,
        target_positions: pd.DataFrame,
        current_positions: Optional[pd.DataFrame] = None,
        trade_date: Optional[str] = None,
        price_map: Optional[Dict[str, float]] = None,
        total_capital: Optional[float] = None,
        strategy: Optional[str] = None,
    ) -> Dict:
        """执行完整管道（对外入口）。真正的逻辑在 _execute_full_pipeline_impl，
        这里只是包一层：跑完之后按结果决定要不要实时推送告警，不依赖次日的
        盘前 AI 体检才发现下单失败 / 对账异常。
        """
        summary = await self._execute_full_pipeline_impl(
            target_positions,
            current_positions=current_positions,
            trade_date=trade_date,
            price_map=price_map,
            total_capital=total_capital,
            strategy=strategy,
        )
        await self._alert_if_needed(summary)
        return summary

    async def _alert_if_needed(self, summary: Dict) -> None:
        if getattr(self, "_suppress_failure_alerts", False):
            return
        status = summary.get("status")
        stats = summary.get("statistics") or {}
        reconcile_status = stats.get("reconciliation_status")
        if status != "failed" and reconcile_status != "error":
            return
        try:
            lines = [
                "### 🚨 执行层异常",
                f"- status: {status}",
                f"- error: {summary.get('error') or '（无详情）'}",
            ]
            if stats:
                lines.append(
                    f"- 订单: 生成{stats.get('orders_generated', '?')} / "
                    f"提交{stats.get('orders_submitted', '?')} / "
                    f"失败{stats.get('orders_failed', '?')}"
                )
                lines.append(f"- 对账: {reconcile_status}")
            from zstock.monitor_management.alerts import send_alert_async

            await send_alert_async("\n".join(lines))
        except Exception:
            logger.exception("执行层告警发送异常（不影响主流程）")

    async def _execute_full_pipeline_impl(
        self,
        target_positions: pd.DataFrame,
        current_positions: Optional[pd.DataFrame] = None,
        trade_date: Optional[str] = None,
        price_map: Optional[Dict[str, float]] = None,
        total_capital: Optional[float] = None,
        strategy: Optional[str] = None,
    ) -> Dict:
        """
        执行完整管道。

        target_positions 可直接传入 StrategyPipeline 的 final_holdings（code + weight）。
        price_map / current_positions / total_capital 缺省时从 QMT 自动补齐。
        """
        logger.info("=" * 60)
        logger.info("🚀 启动执行层完整管道")
        logger.info("=" * 60)

        results: Dict = {}
        if target_positions is None or target_positions.empty:
            return {"status": "no_target", "error": "目标持仓为空"}

        try:
            simulated = getattr(self._xtquant_executor, "in_simulation_mode", None)
            if self._submit_to_broker and callable(simulated) and simulated() is True:
                return {"status": "failed", "error": SIMULATION_MODE_ERROR}
            account_info = self._xtquant_executor.get_account_info() or {}
            available_cash = None
            if total_capital is None:
                try:
                    total_capital = float(account_info.get("total_value") or 0.0)
                except (TypeError, ValueError):
                    total_capital = 0.0
                if total_capital <= 0:
                    return {
                        "status": "failed",
                        "error": "无法获取有效总资产，拒绝用现金或默认资金换算目标股数",
                    }
            try:
                available_cash = float(account_info.get("cash") or 0.0)
            except (TypeError, ValueError):
                available_cash = 0.0

            broker_positions = self._xtquant_executor.get_positions()
            if broker_positions is None:
                return {
                    "status": "failed",
                    "error": "无法获取券商持仓，拒绝当成空仓下单",
                }
            broker_frame = pd.DataFrame(
                [
                    {
                        "code": p["code"],
                        "volume": p["volume"],
                        "can_use_volume": p.get("can_use_volume", p["volume"]),
                    }
                    for p in broker_positions
                ]
            )
            # 2026-12-14 修复（第三方代码审查报告claim 1，已核实）：之前只拒绝
            # get_positions() 返回 None 这一种"失败"信号，返回空列表 [] 一律
            # 当成"真的空仓"处理——但券商持仓查询查询降级/字段异常导致每行
            # volume 都被底层过滤成 0（qmt_util.get_positions 对 volume<=0 的
            # 行直接跳过）时，拿到的同样是一个"技术上合法"的空列表，和真空仓
            # 在返回值层面完全无法区分。空仓时按空仓全量买入 + 本地账本被
            # sync_positions_from_broker([]) 清空，这两个连锁反应原本该在
            # "真空仓"时才发生。
            # 这里用账户层面已经查到的 cash/total_value 做一次独立交叉验证：
            # 如果持仓列表是空的，但账户总资产明显大于现金（说明账户认为自己
            # 持有非现金资产），两者矛盾，大概率是持仓查询静默降级，不是真的
            # 空仓——直接拒绝，不能让后续按空仓生成全量买单。门槛同时给了
            # 绝对值和百分比两个下限（max(100元, 1%总资产)），避免账户里只有
            # 几块钱利息/舍入误差就被误判。
            # 当传入的 current_positions 非空时（调用方自己也维护了一份账本），
            # 原有的 _same_position_book 一致性校验依然是更强的保护，这条
            # 交叉验证是额外补上"调用方没传 current_positions"时完全没有防护
            # 的那个缺口，两者不冲突、互相补充。
            if broker_frame.empty:
                try:
                    acct_cash = float(account_info.get("cash") or 0.0)
                    acct_total = float(account_info.get("total_value") or 0.0)
                except (TypeError, ValueError):
                    acct_cash = acct_total = 0.0
                unaccounted = acct_total - acct_cash
                if unaccounted > max(100.0, acct_total * 0.01):
                    return {
                        "status": "failed",
                        "error": (
                            f"券商持仓查询返回空列表，但账户总资产({acct_total:.0f})"
                            f"明显大于现金({acct_cash:.0f})，疑似持仓查询静默降级，"
                            "拒绝当成真空仓下单"
                        ),
                    }
            if current_positions is not None and not current_positions.empty:
                if not self._same_position_book(current_positions, broker_frame):
                    return {
                        "status": "failed",
                        "error": "传入持仓与券商持仓不一致，拒绝按调用方账本下单",
                    }
            current_positions = broker_frame

            if price_map is None:
                codes = self._codes_from_frame(target_positions)
                codes.extend(self._codes_from_frame(current_positions))
                price_map = self._xtquant_executor.get_price_map(list(dict.fromkeys(codes)))

            self._trade_settlement.sync_positions_from_broker(broker_positions)

            logger.info("\n" + "=" * 60)
            logger.info("第一步：📋 订单生成")
            logger.info("=" * 60)

            orders = self._order_generator.generate_orders(
                target_positions=target_positions,
                current_positions=current_positions,
                trade_date=trade_date,
                price_map=price_map,
                total_capital=total_capital,
                available_cash=available_cash,
            )
            target_lots = self._order_generator.lots_from_positions(
                target_positions,
                price_map=price_map,
                total_capital=total_capital,
            )

            if not orders:
                # 2026-12-14 修复（第三方代码审查报告claim 5，已核实）：之前
                # generate_orders 内部真的抛异常时也返回[]，和"目标已对齐、
                # 本来就不需要下单"完全同一个返回值——这里按
                # last_generation_error 区分两种情况：真异常时标 failed 并
                # 把异常文本带出去（触发 _alert_if_needed 实时告警），只有
                # 真的没有订单可生成时才继续走原来的 no_orders 分支。
                gen_error = getattr(self._order_generator, "last_generation_error", None)
                if gen_error:
                    logger.error("❌ 订单生成异常，未生成任何订单: %s", gen_error)
                    return {
                        "status": "failed",
                        "error": f"订单生成异常: {gen_error}",
                        "statistics": {
                            "target_positions": len(target_positions),
                            "orders_generated": 0,
                            "orders_submitted": 0,
                        },
                    }
                logger.error("⚠️ 未生成任何订单（可能已对齐目标）")
                if self._reconcile_after_execution:
                    reconcile = self._trade_settlement.reconcile_target_vs_broker(
                        target_lots,
                        broker_positions,
                    )
                    reconcile_status = reconcile["status"]
                    reconcile_result = reconcile
                else:
                    reconcile_status = "skipped"
                    reconcile_result = {"status": "skipped"}
                return {
                    "status": "no_orders",
                    "statistics": {
                        "target_positions": len(target_positions),
                        "orders_generated": 0,
                        "orders_submitted": 0,
                        "reconciliation_status": reconcile_status,
                    },
                    "results": {"reconciliation": reconcile_result},
                }

            covered_count = 0
            if self._submit_to_broker:
                try:
                    day_docs = await order_store.orders_on_day(
                        self._order_generator.trade_date
                    )
                except Exception as exc:
                    return {
                        "status": "failed",
                        "error": f"无法读取当天已有委托，拒绝下单以免重复: {exc}",
                        "statistics": {
                            "target_positions": len(target_positions),
                            "orders_generated": len(orders),
                            "orders_submitted": 0,
                        },
                    }
                orders, covered_count = self._order_generator.resolve_repeat_orders(
                    orders,
                    day_docs,
                    position_map={
                        normalize_code(str(p["code"])): {
                            "volume": int(p.get("volume") or 0),
                            "can_use_volume": int(
                                p.get("can_use_volume", p.get("volume")) or 0
                            ),
                        }
                        for p in broker_positions
                    },
                    target_map=_volume_map(target_lots),
                )
            results["orders"] = orders
            # 补跑/回放：订单以 created 落库并带「未报单」标记，供订单列表/盘后对账
            # 识别；真实链路不传 extra_fields，文档字段与改动前完全一致。
            # trade_date 也一并写入：dry-run 不走 submit_order，没有 submitted_at，
            # created_at 是运行时刻（补跑日≠交易日）。18:00 盘后 collect_today_orders
            # 按 trade_date/created_at/submitted_at 取数，不写 trade_date 就会漏掉这些单。
            persist_extra = (
                {"qmt_submitted": False, "source": "backfill", "trade_date": trade_date}
                if (not self._submit_to_broker and trade_date) else None
            )
            saved = await self._order_generator.persist_orders(
                orders, self._database_service, extra_fields=persist_extra
            )
            if not saved:
                return {
                    "status": "failed",
                    "error": "订单落库失败，拒绝提交，避免未记账的委托",
                    "statistics": {
                        "target_positions": len(target_positions),
                        "orders_generated": len(orders),
                        "orders_submitted": 0,
                    },
                }

            if not self._submit_to_broker:
                # 只落库不报单：订单已按 created 落库，这里直接收口，不向 QMT 报单、
                # 不等成交、不做账户/持仓/对账（补跑时这些既无意义又会误报偏差）。
                # 用 success 让上层 morning_0927 映射为 ok，同时显式给出 orders_generated
                # 与 submission_skipped，供报告/job.result 区分「生成了订单」与「报了单」。
                skip_note = "补跑模式：订单已生成并落库（created），跳过 QMT 报单与对账"
                logger.info(skip_note)
                summary = {
                    "status": "success",
                    "submission_skipped": True,
                    "message": skip_note,
                    "statistics": {
                        "target_positions": len(target_positions),
                        "orders_generated": len(orders),
                        "orders_submitted": 0,
                        "orders_reused": 0,
                        "orders_deferred": 0,
                        "orders_failed": 0,
                        "reconciliation_status": "skipped",
                    },
                    "results": {
                        "orders": orders,
                        "submitted_orders": [],
                        "execution_report": {},
                    },
                }
                self._pipeline_result = summary
                return summary

            logger.info("\n" + "=" * 60)
            logger.info("第二步：🎯 策略执行")
            logger.info("=" * 60)

            current_strategy = strategy or self._execution_strategy.get_current_strategy()
            logger.info(f"   当前策略: {current_strategy}")
            if current_strategy == "closed":
                # 这批订单在上面第一步已经按 created 落库了，真正提交前就在这里
                # 拒绝——不标记的话它们会永远停在 created，和"马上要提交"的订单
                # 在订单列表里分不出来（2026-12-10 实测过：收市后点下单按钮，
                # 日志显示 failed，订单列表却多了几行，就是这批订单造成的）。
                await self._order_generator.mark_orders_not_submitted(
                    orders, "市场已关闭或午休，拒绝提交订单", self._database_service
                )
                return {
                    "status": "failed",
                    "error": "市场已关闭或午休，拒绝提交订单",
                    "statistics": {
                        "target_positions": len(target_positions),
                        "orders_generated": len(orders),
                        "orders_submitted": 0,
                    },
                }

            exec_report = await self._execution_strategy.execute_with_strategy(
                orders=orders,
                executor=self._xtquant_executor,
                strategy=current_strategy,
            )
            submitted_count = int(exec_report.get("submitted", 0))
            reused_count = int(exec_report.get("reused", 0)) + covered_count
            deferred_count = int(exec_report.get("deferred", 0))
            failed_count = int(exec_report.get("failed", 0))
            results["submitted_count"] = submitted_count
            results["reused_count"] = reused_count
            results["deferred_count"] = deferred_count
            results["failed_count"] = failed_count
            results["execution_report"] = exec_report
            results["submitted_orders"] = await self._xtquant_executor.query_all_orders()

            # 2026-12-14 新增：提交完、查账户/对账之前，先给成交回报留一点
            # 时间落地（见 __init__ 的 _settle_poll_rounds 说明）。没有真的
            # 提交出任何订单时不需要等（例如全部延后到连续竞价/全部被拒）。
            # 不对账的调用方（早盘定点）不需要这段等待，直接收口提交结果。
            if self._reconcile_after_execution:
                await self._wait_for_settlement(submitted_count > 0)

            logger.info("\n" + "=" * 60)
            logger.info("第三步：📊 账户查询")
            logger.info("=" * 60)

            account_info = self._xtquant_executor.get_account_info()
            if account_info:
                logger.info(f"   现金: {account_info['cash']:.0f}")
                logger.info(f"   总资产: {account_info['total_value']:.0f}")
            else:
                logger.error("   ⚠️ 账户信息不可用（QMT 未连接）")

            results["account_info"] = account_info

            logger.info("\n" + "=" * 60)
            logger.info("第四步：💼 持仓查询")
            logger.info("=" * 60)

            positions = self._xtquant_executor.get_positions()
            if positions is None:
                logger.error("提交后无法刷新券商持仓，不做空仓对账")
                results["current_positions"] = None
                results["reconciliation"] = (
                    {"status": "error", "error": "提交后无法刷新券商持仓"}
                    if self._reconcile_after_execution else {"status": "skipped"}
                )
            else:
                logger.info(f"   当前持仓: {len(positions)} 只股票")
                results["current_positions"] = positions

                logger.info("\n" + "=" * 60)
                logger.info("第五步：🔍 目标 vs 券商对账")
                logger.info("=" * 60)

                if self._reconcile_after_execution:
                    reconcile_result = self._trade_settlement.reconcile_target_vs_broker(
                        target_lots,
                        positions,
                    )
                else:
                    logger.info("对账已跳过：本次调用只判定委托提交结果，成交落地由收盘后核对")
                    reconcile_result = {"status": "skipped"}
                results["reconciliation"] = reconcile_result

            cash = float((account_info or {}).get("cash", 0.0) or 0.0)
            total_value = float((account_info or {}).get("total_value", 0.0) or 0.0)
            exec_report = results.get("execution_report") or exec_report
            if failed_count > 0:
                status = "failed"
                error = _format_submission_error(
                    exec_report=exec_report,
                    current_strategy=current_strategy,
                    submitted_count=submitted_count,
                    reused_count=reused_count,
                    deferred_count=deferred_count,
                    failed_count=failed_count,
                    orders_generated=len(orders),
                )
            elif deferred_count > 0:
                status = "partial"
                error = _format_submission_error(
                    exec_report=exec_report,
                    current_strategy=current_strategy,
                    submitted_count=submitted_count,
                    reused_count=reused_count,
                    deferred_count=deferred_count,
                    failed_count=0,
                    orders_generated=len(orders),
                )
            elif submitted_count > 0 or reused_count > 0 or len(orders) == 0:
                # 幂等重跑：全部命中已有委托时 submitted=0、reused>0，含义是
                # "委托早已落地"，不是"一笔都没发出去"，不能误判成 failed。
                status = "success"
                error = None
            else:
                status = "failed"
                error = _format_submission_error(
                    exec_report=exec_report,
                    current_strategy=current_strategy,
                    submitted_count=submitted_count,
                    reused_count=reused_count,
                    deferred_count=deferred_count,
                    failed_count=0,
                    orders_generated=len(orders),
                )

            reconcile = results.get("reconciliation") or {}
            reconciliation_status = reconcile.get("status", "error")
            if reconciliation_status == "error":
                # 对账发现偏差数 >= 一致数（或券商持仓压根刷新不出来），不能让
                # 这单纯因为"订单都提交成功了"就被标成 success——那样仓位已经
                # 和目标脱节，却被当作"一切正常"放过，没有任何人会被提醒。
                reconcile_note = (
                    f"对账 status={reconciliation_status}，偏差 "
                    f"{reconcile.get('discrepancy_count', '?')} 处 >= 一致 "
                    f"{reconcile.get('matched_count', '?')} 处"
                )
                if status == "success":
                    status = "failed"
                    error = reconcile_note
                else:
                    error = f"{error}；{reconcile_note}" if error else reconcile_note

            summary = {
                "status": status,
                "statistics": {
                    "target_positions": len(target_positions),
                    "orders_generated": len(orders),
                    "orders_submitted": submitted_count,
                    "orders_reused": reused_count,
                    "orders_deferred": deferred_count,
                    "orders_failed": failed_count,
                    "positions_count": 0 if positions is None else len(positions),
                    "cash_available": cash,
                    "total_value": total_value,
                    "reconciliation_status": reconciliation_status,
                },
                "results": results,
            }
            if error:
                summary["error"] = error

            logger.info("\n" + "=" * 60)
            logger.info("执行管道结束 status=%s", status)
            logger.info("=" * 60)
            logger.info(
                f"   目标 {summary['statistics']['target_positions']} | "
                f"订单 {summary['statistics']['orders_generated']} | "
                f"提交 {summary['statistics']['orders_submitted']} | "
                f"复用 {reused_count} | "
                f"对账 {summary['statistics']['reconciliation_status']}"
            )

            self._pipeline_result = summary
            return summary

        except Exception as e:
            logger.error(f"❌ 管道执行失败: {e}", exc_info=True)
            return {"status": "failed", "error": str(e)}

    async def _wait_for_settlement(self, has_orders: bool = True) -> None:
        """提交完订单、查账户/对账之前，给成交回报留一点落地时间。

        2026-12-14 新增：订单提交后立刻查持仓对账时，成交回报还没回到本地
        订单状态机，target 与 broker 必然不一致，会把正常的一批调仓误判成
        failed。这里做有限轮询推进订单状态；执行器没有 poll_broker_reports
        （测试桩/纸面执行器）时直接跳过；轮询异常只记日志，不打断主流程。
        没有任何订单真的提交出去时（has_orders=False）直接返回，不做无意义等待。
        """
        if not has_orders:
            return
        poll = getattr(self._xtquant_executor, "poll_broker_reports", None)
        if not callable(poll):
            return
        for _ in range(max(0, self._settle_poll_rounds)):
            try:
                await poll()
            except Exception:
                logger.exception("等待成交回报时轮询失败，继续按已知状态推进")
            if self._settle_poll_interval_seconds > 0:
                await asyncio.sleep(self._settle_poll_interval_seconds)

