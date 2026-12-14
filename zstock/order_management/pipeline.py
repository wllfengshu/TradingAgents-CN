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
4. 对账：目标股数 vs 券商实际持仓
"""

import asyncio
import logging
from typing import Dict, List, Optional

import pandas as pd

from .orders import OrderGenerator, TradeSettlement
from .broker import XtQuantExecutor
from .timing import ExecutionStrategy

logger = logging.getLogger(__name__)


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
        allow_mock: bool = False,
        database_service=None,
        settle_poll_rounds: int = 2,
        settle_poll_interval_seconds: float = 2.0,
    ):
        if order_generator is None:
            order_generator = OrderGenerator()

        if xtquant_executor is None:
            xtquant_executor = XtQuantExecutor(allow_mock=allow_mock)

        if trade_settlement is None:
            trade_settlement = TradeSettlement()

        if execution_strategy is None:
            execution_strategy = ExecutionStrategy()

        self.allow_mock = allow_mock
        self._database_service = database_service
        self._order_generator = order_generator
        self._xtquant_executor = xtquant_executor
        self._trade_settlement = trade_settlement
        self._execution_strategy = execution_strategy
        self._intraday = None
        self._intraday_seq = 0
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
            if getattr(self._xtquant_executor, "mock_mode", False) and not self.allow_mock:
                return {
                    "status": "failed",
                    "error": "当前为 Mock 客户端，拒绝下单。纸面测试请 OrderManagementPipeline(allow_mock=True)",
                }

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
                logger.warning("⚠️ 未生成任何订单（可能已对齐目标）")
                reconcile = self._trade_settlement.reconcile_target_vs_broker(
                    target_lots,
                    broker_positions,
                )
                return {
                    "status": "no_orders",
                    "statistics": {
                        "target_positions": len(target_positions),
                        "orders_generated": 0,
                        "orders_submitted": 0,
                        "reconciliation_status": reconcile["status"],
                    },
                    "results": {"reconciliation": reconcile},
                }

            results["orders"] = orders
            saved = await self._order_generator.persist_orders(orders, self._database_service)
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
            deferred_count = int(exec_report.get("deferred", 0))
            failed_count = int(exec_report.get("failed", 0))
            results["submitted_count"] = submitted_count
            results["deferred_count"] = deferred_count
            results["failed_count"] = failed_count
            results["execution_report"] = exec_report
            results["submitted_orders"] = await self._xtquant_executor.query_all_orders()

            # 2026-12-14 新增：提交完、查账户/对账之前，先给成交回报留一点
            # 时间落地（见 __init__ 的 _settle_poll_rounds 说明）。没有真的
            # 提交出任何订单时不需要等（例如全部延后到连续竞价/全部被拒）。
            await self._wait_for_settlement(submitted_count > 0)

            logger.info("\n" + "=" * 60)
            logger.info("第三步：📊 账户查询")
            logger.info("=" * 60)

            account_info = self._xtquant_executor.get_account_info()
            if account_info:
                logger.info(f"   现金: {account_info['cash']:.0f}")
                logger.info(f"   总资产: {account_info['total_value']:.0f}")
            else:
                logger.warning("   ⚠️ 账户信息不可用（QMT 未连接）")

            results["account_info"] = account_info

            logger.info("\n" + "=" * 60)
            logger.info("第四步：💼 持仓查询")
            logger.info("=" * 60)

            positions = self._xtquant_executor.get_positions()
            if positions is None:
                logger.error("提交后无法刷新券商持仓，不做空仓对账")
                results["current_positions"] = None
                results["reconciliation"] = {
                    "status": "error",
                    "error": "提交后无法刷新券商持仓",
                }
            else:
                logger.info(f"   当前持仓: {len(positions)} 只股票")
                results["current_positions"] = positions

                logger.info("\n" + "=" * 60)
                logger.info("第五步：🔍 目标 vs 券商对账")
                logger.info("=" * 60)

                reconcile_result = self._trade_settlement.reconcile_target_vs_broker(
                    target_lots,
                    positions,
                )
                results["reconciliation"] = reconcile_result

            cash = float((account_info or {}).get("cash", 0.0) or 0.0)
            total_value = float((account_info or {}).get("total_value", 0.0) or 0.0)
            if failed_count > 0:
                status = "failed"
                error = (
                    f"有 {failed_count} 笔订单提交失败（策略={current_strategy}，"
                    f"提交 {submitted_count}，推迟 {deferred_count}）"
                )
            elif deferred_count > 0:
                status = "partial"
                error = (
                    f"本时段推迟 {deferred_count} 笔订单未提交（策略={current_strategy}，"
                    f"已提交 {submitted_count}），需连续竞价或尾盘再跑"
                )
            elif submitted_count > 0 or len(orders) == 0:
                status = "success"
                error = None
            else:
                status = "failed"
                error = f"已生成 {len(orders)} 笔订单但提交 0 笔（策略={current_strategy}）"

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
                f"对账 {summary['statistics']['reconciliation_status']}"
            )

            self._pipeline_result = summary
            return summary

        except Exception as e:
            logger.error(f"❌ 管道执行失败: {e}", exc_info=True)
            return {"status": "failed", "error": str(e)}

    async def run_session(
        self,
        target_positions: pd.DataFrame,
        current_positions: Optional[pd.DataFrame] = None,
        trade_date: Optional[str] = None,
        price_map: Optional[Dict[str, float]] = None,
        total_capital: Optional[float] = None,
        strategy: Optional[str] = None,
        clocks: Optional[List] = None,
        prices_at=None,
        sleeper=None,
    ) -> Dict:
        """09:30 提交目标仓，之后每个给定时刻跑日内风控。

        clocks 为空时按上海时间从现在走到 15:00，每 5 分钟一拍。
        测试传入 clocks，就不睡真实时间。
        """
        from datetime import time as time_obj

        from zstock.order_management.intraday import IntradayBook

        if self._intraday is None:
            self._intraday = IntradayBook()
        times = list(clocks) if clocks else await self._live_clocks(sleeper)
        if not times:
            return {"status": "failed", "error": "没有可执行的时刻"}
        opened = await self.execute_full_pipeline(
            target_positions,
            current_positions=current_positions,
            trade_date=trade_date,
            price_map=price_map,
            total_capital=total_capital,
            strategy=strategy,
        )
        if opened.get("status") == "failed" and "Mock" in str(opened.get("error") or ""):
            return opened
        day = str(trade_date or times[0].strftime("%Y-%m-%d"))[:10]
        self._arm_intraday(target_positions, price_map or {}, day)
        # 2026-12-10 新增默认行情源：之前这里 prices_at 没有默认值，
        # 调用方（测试/intraday_sim.py）必须自己喂行情；生产这条链路一直没有
        # 入口调用 run_session，就是因为少这一步——没人愿意每次都手写一个取
        # 行情的回调。现在默认用券商批量最新价，覆盖当前持仓 + 今天目标代码
        # （这两者正是 IntradayBook 真正会用到价格的范围），调用方仍可以传
        # 自己的 prices_at 覆盖这个默认值（测试就是这么做的，传固定价格表）。
        if prices_at is None:
            prices_at = self._default_prices_at
        applied: List[dict] = []

        # 2026-12-11 新增：这个循环会一直跑到 15:00（真实下单场景下是几个
        # 小时），之前完全不检查 web/backend/job_store 的终止标记——点"终止"
        # 只会弹出"终止中，等待当前批次结束后停止"，但没有任何代码会真的
        # 停下来，只能等到 15:00 自然收尾。这里和其它长任务同一个模式：
        # 延迟 import，CLI/测试直接跑（没有 web 进程）时 ImportError 直接
        # 放行。检查到终止直接让异常往上抛——不补做尾盘撤单/买回，终止请求
        # 之后的真实状态要靠人去 QMT 客户端核对，不能假装"安全收尾"。
        def _abort_checkpoint() -> None:
            try:
                from web.backend.job_store import check_job_aborted

                check_job_aborted()
            except ImportError:
                return

        for now in times[1:]:
            if now.time() >= time_obj(15, 0):
                break
            _abort_checkpoint()
            prices = dict(price_map or {})
            if prices_at is not None:
                prices.update(prices_at(now) or {})
            # 每次 tick 前先轮询券商回报，把 Mongo 里的订单状态推进到最新——
            # 没有这一步，_open_order_rows() 读到的永远是提交时的 pending，
            # 14:00 重挂/14:50 撤单买回会把早就成交完的订单当成还没成交，重复
            # 下单。轮询失败（网络等）只记日志，不能让一次失败打断整条 tick
            # 循环（poll_broker_reports 内部已经兜底，这里再加一层防御）。
            try:
                await self._xtquant_executor.poll_broker_reports()
            except Exception:
                logger.exception("intraday tick 轮询券商回报失败，本次 tick 按旧状态继续")
            actions = self._intraday.tick(now, prices, await self._open_order_rows())
            applied.extend(await self._dispatch_intraday(actions, day))
            if sleeper is not None:
                await sleeper(0)
        result: Dict[str, Any] = {"status": opened.get("status"), "open": opened, "intraday": applied}
        if opened.get("status") == "failed":
            # 2026-12-10 修复：开盘下单失败时（比如收市后点了这个按钮），之前
            # 这里只把失败的 opened 原样塞进 "open" 字段，顶层 result 本身没有
            # error——调用方（web/signal_service.py::run_order_session 包成
            # job.result.session）如果只看 session.error（和 execute_orders
            # 的 session.execution.error 是对称结构），永远读不到这条信息，
            # UI 上只会显示"status=failed"，看不出具体原因。实测过一次：
            # 20:44 收市后点按钮，日志里明明写着"市场已关闭或午休，拒绝提交
            # 订单"，前端提示却是空的。
            result["error"] = opened.get("error")
        return result

    async def _live_clocks(self, sleeper) -> List:
        import asyncio
        from datetime import datetime, time as time_obj

        wait = sleeper or asyncio.sleep
        now = self._execution_strategy._now_shanghai() or datetime.now()
        clocks = [now]
        close_at = time_obj(15, 0)
        stop_after = time_obj(14, 50)
        while True:
            now = self._execution_strategy._now_shanghai() or datetime.now()
            if now.time() >= close_at:
                break
            nxt = self._next_five(now)
            if nxt.time() > stop_after and now.time() >= stop_after:
                break
            delay = max(0.0, (nxt - now).total_seconds())
            await wait(delay)
            clocks.append(nxt)
            if nxt.time() >= stop_after:
                break
        return clocks

    @staticmethod
    def _next_five(now):
        from datetime import timedelta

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
        positions = self._xtquant_executor.get_positions() or []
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
        """run_session 没传 prices_at 时的默认行情源：当前持仓 + 今天目标代码
        的券商批量最新价。只覆盖 IntradayBook 真正会用到价格的两类代码——
        不拉全市场行情，调用成本随持仓/目标数量线性增长，不会随便放大。
        单次取价失败（网络抖动等）记日志，返回空字典让这一拍的 tick 空转，
        不中断整条 run_session 循环（下一拍 5 分钟后重试）。
        """
        if self._intraday is None:
            return {}
        codes = sorted(set(self._intraday.lots.keys()) | set(self._intraday.day_target))
        if not codes:
            return {}
        try:
            return self._xtquant_executor.get_price_map(codes)
        except Exception:
            logger.exception("run_session 默认行情源取价失败，本次 tick 空转")
            return {}

    async def _open_order_rows(self) -> List[dict]:
        try:
            docs = await self._xtquant_executor.query_all_orders()
        except Exception:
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
                    # 2026-12-14 新增：之前这里不传 filled_volume，intraday.py
                    # 的 14:00 重挂（on_resubmit）只能拿到原始委托量，一笔部分
                    # 成交的单子会被按全量重挂——doc 里本来就有这个字段
                    # （broker.py::on_trade/on_order_status 会写），之前只是
                    # 没有读出来传下去。
                    "filled_volume": doc.get("filled_volume") or 0,
                }
            )
        return rows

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

    async def _dispatch_intraday(self, actions: List[dict], day: str) -> List[dict]:
        from zstock.common.entity.order_entity import Order

        done = []
        for action in actions:
            kind = str(action.get("action") or "")
            if kind == "cancel":
                order_id = str(action.get("order_id") or "")
                if order_id:
                    await self._xtquant_executor.cancel_order(order_id)
                done.append(action)
                continue
            if kind == "cancel_then_resubmit":
                # 2026-12-14 新增：14:00 重挂（intraday.py::on_resubmit）现在把
                # 撤单和重新挂单合成一个原子动作——真实QMT的撤单是异步且可能
                # 失败的（涨跌停锁死、已成交后剩余部分不可撤），之前撤单结果
                # 被直接丢弃、resubmit无条件照样发出去，撤单失败时旧单还在
                # 场内有效，两笔委托同时生效会超买超卖。这里先等撤单结果，
                # 失败就不再提交新单，只记录这个动作本身（调用方/日志能看到
                # "本来想重挂但撤单失败，旧单还在场"这件事，不会悄悄两笔并存
                # 也不会悄悄一笔都不剩）。
                order_id = str(action.get("order_id") or "")
                cancel_ok = True
                if order_id:
                    cancel_ok = await self._xtquant_executor.cancel_order(order_id)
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
                await self._xtquant_executor.submit_order(order)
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
            await self._xtquant_executor.submit_order(order)
            done.append(action)
        return done

