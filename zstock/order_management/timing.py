"""
下单时段策略

实现不同的订单执行策略：
1. 开盘集合竞价：09:15-09:20 可申报可撤单，09:20-09:25 可申报不可撤单；
                 09:25-09:30 为静默期（不受理任何委托）。集合竞价必须限价。
2. 连续竞价 TWAP：09:30-11:30 / 13:00-14:57 分时段分批买入
3. 收盘集合竞价：14:57-15:00（沪深主板/科创板/创业板/北交所均从 14:57 开始），
                 必须限价，禁止市价单。
"""

import asyncio
import logging
import time
from typing import Dict, List, Optional, Callable
from datetime import datetime, time as time_obj

try:
    from zoneinfo import ZoneInfo
    _CN_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    _CN_TZ = None

logger = logging.getLogger(__name__)


class ExecutionStrategy:
    """
    执行策略管理器

    职责：
    - 根据时间段选择执行策略
    - 管理不同策略的执行参数
    - 记录策略执行历史

    时段划分（严格按上交所/深交所规则）：
      09:15-09:20  开盘集合竞价，可申报可撤单（auction_sell / limit only）
      09:20-09:25  开盘集合竞价，可申报不可撤单（auction_sell / limit only）
      09:25-09:30  静默期，交易所不受理任何委托 → strategy='closed'
      09:30-11:30  上午连续竞价 TWAP
      11:30-13:00  午间休市
      13:00-14:57  下午连续竞价 TWAP
      14:57-15:00  收盘集合竞价，limit only（沪深主板/创业板/科创板/北交所自
                    2018-08-20 起统一为 14:57 起 3 分钟集合竞价）
    """

    # 时间常量（严格按交易所规则拆分，禁止把 14:55 当作收盘集合竞价起点）
    MARKET_OPEN_AUCTION_START = time_obj(9, 15)   # 开盘集合竞价开始
    MARKET_OPEN_AUCTION_CANCELABLE_END = time_obj(9, 20)  # 09:20 起集合竞价单不可撤
    MARKET_OPEN_AUCTION_END = time_obj(9, 25)     # 集合竞价申报截止（09:25-09:30 静默）
    MARKET_OPEN = time_obj(9, 30)                 # 连续竞价开始
    LUNCH_START = time_obj(11, 30)
    LUNCH_END = time_obj(13, 0)
    TWAP_END = time_obj(14, 50)            # 14:50 起交给日内风控撤单，不再拆新的 TWAP
    MARKET_CLOSE_AUCTION_START = time_obj(14, 57)  # 收盘集合竞价：严格 14:57 开始
    MARKET_CLOSE_AUCTION_END = time_obj(15, 0)
    MARKET_CLOSE = time_obj(15, 0)
    A_SHARE_LOT = 100

    def __init__(
        self,
        twap_slices: int = 5,
        twap_interval_seconds: int = 30,
        settle_poll_rounds: int = 3,
        settle_poll_interval_seconds: float = 2.0,
        open_auction_mode: bool = False,
        auction_wide_price: bool = False,
        buy_cap_at_open: bool = False,
        cash_shortage_deferred: bool = False,
    ):
        """初始化执行策略管理器

        Args:
            twap_slices:           TWAP 分批数，默认 5 批
            twap_interval_seconds: 每批间隔秒数，默认 30 秒（测试时传 0）
            settle_poll_rounds:    先卖后买之间，等卖单成交回报落地的轮询次数。
                2026-12-14 新增（第三方代码审查报告claim 2/4，已核实）：之前
                卖单提交完立刻用"卖单全额委托金额"当成已到账现金去算买单
                预算，不管卖单真的成交没有——停牌/涨跌停锁死/部分成交都会让
                这个假设落空，买单因此超发、被柜台拒单或资金不足裁量执行。
                根因是从提交订单到继续下一步之间，全链路没有任何等待/轮询
                成交回报的同步点。这里在卖单提交之后、买单提交之前插入一段
                有限轮询（调用 poll_broker_reports 推进订单状态机），给
                刚提交的卖单一个机会真正成交，而不是假设立即成交。默认
                3 轮（测试传 0 跳过，保持既有用例确定性、不受真实sleep拖慢）。
            settle_poll_interval_seconds: 每轮轮询之间的等待秒数，默认 2 秒。
            open_auction_mode: 早盘 09:15 集合竞价经柜台报单：不轮询等卖单成交，买单不足现金时记推迟。
            auction_wide_price: 集合竞价宽价报价（09:15~09:25 用）。集合竞价是统一价撮合，
                报价只决定能否成交、不决定成交价，所以卖单报跌停价、买单报涨停价以保证
                以开盘价成交（只要开盘价没封死在板上）。缺涨跌停价时退回昨收±10%估算，
                仍缺则不动原价。涨跌停裁剪由 broker._ensure_limit_price 兜底，不废单。
            buy_cap_at_open: 买单限价不高于开盘价（min(开盘价, 现价)），用于 9:25 起补发不追高。
            cash_shortage_deferred: 现金不足时一律记为 deferred（不记 failed）。
                用于 9:25~11:30 补发推迟买单：补发批次只有买单腿、没有卖单腿，
                余额不足通常只是卖单回款尚未落地，不是硬失败；按推迟处理等下一拍
                再试，不能判成"买单未提交"硬失败。默认 False 保持普通下单路径行为。
        """
        self.auction_wide_price = bool(auction_wide_price)
        self.buy_cap_at_open = bool(buy_cap_at_open)
        self.cash_shortage_deferred = bool(cash_shortage_deferred)
        self.twap_slices = twap_slices
        self.twap_interval_seconds = twap_interval_seconds
        self.settle_poll_rounds = int(settle_poll_rounds)
        self.settle_poll_interval_seconds = float(settle_poll_interval_seconds)
        self.open_auction_mode = bool(open_auction_mode)
        self.strategy_history = []
        self.execution_stats = {
            'auction_sell_count': 0,
            'twap_sell_count': 0,
            'twap_buy_count': 0,
            'final_buy_count': 0,
        }

        logger.info("✅ ExecutionStrategy 初始化完成")

    def _now_shanghai(self) -> Optional[datetime]:
        """上海时间。没有时区数据时返回 None，调用方必须拒绝下单。"""
        if _CN_TZ is None:
            logger.error("缺少 Asia/Shanghai 时区，拒绝按本机时间判断交易时段")
            return None
        return datetime.now(_CN_TZ)

    def _now_local(self) -> Optional[time_obj]:
        """上海当地时间的时分秒。测试可以替换这个方法。"""
        now_dt = self._now_shanghai()
        if now_dt is None:
            return None
        return now_dt.time()

    def _in_open_auction_silent_window(self) -> bool:
        """09:25-09:30 交易所主机不收买卖申报（券商柜台可能暂存）。"""
        now = self._now_local()
        if now is None:
            return False
        return self.MARKET_OPEN_AUCTION_END <= now < self.MARKET_OPEN

    def get_current_strategy(self) -> str:
        """
        获取当前应该使用的策略

        Returns:
            str: 策略名称
                'auction_sell': 开盘集合竞价卖出（09:15-09:25，仅限价）
                'twap_buy':     连续竞价 TWAP（09:30-11:30 / 13:00-14:50）
                'limit':        14:50-14:57 只挂整笔限价，不再拆批
                'final':        收盘集合竞价（14:57-15:00，仅限价）
                'closed':       非交易时段（含 09:25-09:30 交易所不接收申报时段与午休）
        """
        using_live_clock = (
            getattr(self._now_local, "__func__", None) is ExecutionStrategy._now_local
        )
        if using_live_clock:
            now_dt = self._now_shanghai()
            if now_dt is None:
                return 'closed'
            from zstock.common.utils.common_utils import trading_day_status

            # 是否开市只看 trade_calendar。日历未覆盖时按休市处理，避免假期误下单。
            if trading_day_status(now_dt.date().isoformat()) is not True:
                return 'closed'
        now = self._now_local()
        if now is None:
            return 'closed'

        # 09:15-09:25 开盘集合竞价（09:20 后不可撤单，此策略无撤单动作，
        # 因此可将 09:15-09:25 视为一个整体处理）
        if self.MARKET_OPEN_AUCTION_START <= now < self.MARKET_OPEN_AUCTION_END:
            return 'auction_sell'
        # 09:25-09:30：交易所主机不接收买卖申报（上交所交易规则 3.3.1 的
        # 接受申报时段不含这 5 分钟；深交所官方答复"本所交易系统不接收买卖
        # 申报"）。券商柜台是否暂存投资者委托取决于柜台设置——手机 APP 此时
        # 能挂单是柜台暂存、9:30 再报交易所，不是交易所即时受理，也不成交。
        # 这里按"交易所不受理"的保守口径返回 closed；确需在此时段经 QMT
        # 柜台报单的调用方（如 09:25 早盘任务）显式传 strategy 绕过本判定。
        if self.MARKET_OPEN_AUCTION_END <= now < self.MARKET_OPEN:
            return 'closed'
        if self.LUNCH_START <= now < self.LUNCH_END:
            return 'closed'
        # 连续竞价：09:30-11:30 与 13:00-14:50。14:50 之后不再拆 TWAP。
        if self.MARKET_OPEN <= now < self.TWAP_END:
            return 'twap_buy'
        if self.TWAP_END <= now < self.MARKET_CLOSE_AUCTION_START:
            return 'limit'
        # 收盘集合竞价：14:57 至 15:00 之前。15:00:00 已过申报截止。
        if self.MARKET_CLOSE_AUCTION_START <= now < self.MARKET_CLOSE:
            return 'final'
        return 'closed'

    async def execute_with_strategy(self, orders: List, executor: object,
                            strategy: Optional[str] = None) -> Dict:
        """
        根据策略执行订单。

        Returns:
            submitted: 本轮真正新提交的次数（TWAP 按批次计）
            reused: 命中已有桥序号/已终态而跳过重发的次数（不是新提交，也不算失败）
            deferred: 本时段故意未提交（如集合竞价的买单）
            failed: 应提交但失败或被跳过的原始订单数
        """
        if not strategy:
            strategy = self.get_current_strategy()

        logger.info(f"使用策略执行: {strategy}")

        empty = {"submitted": 0, "reused": 0, "deferred": 0, "failed": 0}

        if strategy == 'auction_sell':
            return await self._execute_auction_sell(orders, executor)
        if strategy == 'twap_buy':
            return await self._execute_twap_buy(orders, executor)
        if strategy == 'limit':
            return await self._execute_final_orders(orders, executor)
        if strategy == 'final':
            return await self._execute_final_orders(orders, executor)
        if strategy == 'closed':
            logger.error("市场已关闭，无法执行订单")
            empty["failed"] = len(orders)
            return empty

        logger.error(f"未知的执行策略: {strategy}")
        empty["failed"] = len(orders)
        return empty

    async def _execute_auction_sell(self, orders: List, executor: object) -> Dict:
        """开盘集合竞价：只提交卖单；买单记为 deferred。

        集合竞价必须使用限价委托——市价单在集合竞价段会被交易所拒收。
        因此这里对卖单强制 price_type='limit'，price 缺省时保留原报价，
        由 executor 侧兜底为对手价/上一收盘价。
        """
        logger.info("集合竞价卖出策略（限价单，禁市价）")

        sell_orders = [o for o in orders if o.direction == 'sell']
        buy_orders = [o for o in orders if o.direction == 'buy']
        report = {"submitted": 0, "reused": 0, "deferred": len(buy_orders), "failed": 0}
        if buy_orders:
            # 买单在集合竞价段推迟到连续竞价/尾盘，属正常业务分支
            logger.info(
                "集合竞价时段只提交卖单，%d 笔买单推迟到连续竞价/尾盘",
                len(buy_orders),
            )

        for order in sell_orders:
            # 集合竞价强制限价
            if getattr(order, 'price_type', 'limit') != 'limit':
                order.price_type = 'limit'
            outcome = await self._submit(executor, order)
            if outcome == "submitted":
                report["submitted"] += 1
                self.execution_stats['auction_sell_count'] += 1
            elif outcome == "reused":
                report["reused"] += 1
            else:
                report["failed"] += 1

        logger.info(
            "集合竞价卖出: 提交 %s / 失败 %s / 推迟买单 %s",
            report["submitted"],
            report["failed"],
            report["deferred"],
        )
        return report

    @staticmethod
    async def _submit(executor: object, order) -> str:
        """调用 submit_order，返回 submitted / reused / failed。

        broker 的幂等守卫复用已有桥序号时会返回那个（负数）队列序号，用真值
        判断会当成一次成功提交，重复触发任务就出现"提交 12 笔"的虚报。这里
        用 last_submit_was_reused() 把"已有委托、跳过重发"单独归类，既不虚增
        submitted 也不误判 failed。注入的测试桩没有这个标记时行为与原来一致。
        """
        result = await executor.submit_order(order)
        try:
            from zstock.order_management.broker import last_submit_was_reused

            if last_submit_was_reused():
                return "reused"
        except ImportError:
            pass
        return "submitted" if result else "failed"

    def _reprice_from_open(self, orders: List, executor: object) -> None:
        """订单重定限价（仅当调用方显式开启，早盘/补发互斥）：

        - auction_wide_price：集合竞价宽价。集合竞价（09:15~09:25）是统一价撮合，
          报价只决定能否成交、不决定成交价，故卖报跌停价、买报涨停价，保证以开盘价
          成交（开盘价没封死在板上时）。涨跌停价取行情 highLimit/lowLimit；缺则用
          昨收×(1±10%) 估算（科创/创业板按 20%，见 limit_ratio）；仍缺则不动原价。
        - buy_cap_at_open：买单限价封顶 min(开盘价, 现价)，9:25 起补发不追高。

        涨跌停裁剪统一交给 broker._ensure_limit_price（clamp_price_to_limits），
        这里不裁，避免两处规则不一致；超涨跌停的价会被截到边界，不会变废单。
        """
        if not self.auction_wide_price and not self.buy_cap_at_open:
            return
        get_quotes = getattr(executor, "get_quote_map", None)
        if not callable(get_quotes):
            return
        codes = sorted({str(getattr(o, "stock_code", "")) for o in orders if getattr(o, "stock_code", "")})
        if not codes:
            return
        try:
            quotes = get_quotes(codes) or {}
        except Exception:
            logger.exception("开盘价重定价取行情失败，沿用订单原价")
            return

        from zstock.common.utils.common_utils import limit_price, limit_ratio

        for o in orders:
            code = str(getattr(o, "stock_code", ""))
            q = quotes.get(code) or {}
            op = float(q.get("open") or 0.0)
            last = float(q.get("lastPrice") or 0.0)
            pre_close = float(q.get("lastClose") or 0.0)
            high_limit = float(q.get("highLimit") or 0.0)
            low_limit = float(q.get("lowLimit") or 0.0)
            direction = str(getattr(o, "direction", "")).lower()
            if direction == "buy" and self.buy_cap_at_open:
                # 补发不追高：有开盘价就用 min(open, last)，否则用现价，都没有则不动
                candidates = [p for p in (op, last) if p > 0]
                if candidates:
                    o.price = round(min(candidates), 3)
                    logger.info("补发买单限价封顶 %s %.3f（开盘 %.3f/现价 %.3f）",
                                code, o.price, op, last)
            elif self.auction_wide_price:
                # 集合竞价宽价：报价只决定能否成交，按开盘价撮合 → 报边界价保成交
                if direction == "buy":
                    px = high_limit or (
                        limit_price(pre_close, limit_ratio(code), up=True, code=code)
                        if pre_close > 0 else 0.0
                    )
                else:
                    px = low_limit or (
                        limit_price(pre_close, limit_ratio(code), up=False, code=code)
                        if pre_close > 0 else 0.0
                    )
                if px and px > 0:
                    o.price = round(px, 3)
                    logger.info("集合竞价宽价报价 %s %s %.3f（涨停 %.3f/跌停 %.3f/昨收 %.3f）",
                                code, direction, o.price, high_limit, low_limit, pre_close)

    @staticmethod
    def _prefill_buy_prices(buy_orders: List, executor: object) -> None:
        """订单生成阶段限价常为空（日志里的 "limit价 None"），批次订单继承
        空价会让实时现金检查整层失效（px=0 → 不比较、也不扣本地预算）。
        提交前用 executor 的批量行情补一次最新价；broker 侧
        _ensure_limit_price 随后还会裁剪到涨跌停区间，这里只做估算。
        """
        missing = [o for o in buy_orders if not getattr(o, "price", None)]
        if not missing:
            return
        get_price_map = getattr(executor, "get_price_map", None)
        if not callable(get_price_map):
            return
        try:
            prices = get_price_map([o.stock_code for o in missing]) or {}
        except Exception:
            logger.exception("补批次订单限价失败，实时现金检查按原价推进")
            return
        for o in missing:
            try:
                px = float(prices.get(o.stock_code) or 0.0)
            except (TypeError, ValueError):
                px = 0.0
            if px > 0:
                o.price = px

    async def _wait_for_sell_settlement(self, executor: object) -> None:
        """卖单提交之后、买单提交之前，给成交回报留一点时间落地。

        2026-12-14 新增：有限轮询 poll_broker_reports（存在就调，不存在的
        注入executor——比如测试里的纸面执行器——直接跳过，不强求所有调用方
        都实现这个方法）。轮询失败只记日志，不能让一次网络抖动打断整条
        提交流程。
        """
        poll = getattr(executor, "poll_broker_reports", None)
        if not callable(poll):
            return
        for _ in range(max(0, self.settle_poll_rounds)):
            try:
                await poll()
            except Exception:
                logger.exception("等待卖单成交回报时轮询失败，继续按已知状态推进")
            if self.settle_poll_interval_seconds > 0:
                await asyncio.sleep(self.settle_poll_interval_seconds)

    @staticmethod
    def _real_time_cash(executor: object) -> Optional[float]:
        """实时现金余额——用于在提交每一批买单前兜底检查，不依赖订单生成
        阶段"卖单全额回款当已到账现金"那个预估（见 orders.py::_cap_buys_to_
        cash 的同一条claim 4）。取不到账户信息时返回 None，调用方不做这层
        检查（不能因为查不到账户信息就直接拒绝所有买单，账户信息查询失败
        有自己独立的处理路径）。注入的测试桩/简化执行器没有这个方法时
        （比如只实现了submit_order的StubExecutor），直接跳过，不当异常处理。
        """
        get_info = getattr(executor, "get_account_info", None)
        if not callable(get_info):
            return None
        try:
            info = get_info()
        except Exception:
            logger.exception("实时现金检查：获取账户信息失败")
            return None
        if not info:
            return None
        try:
            return float(info.get("cash") or 0.0)
        except (TypeError, ValueError):
            return None

    async def _execute_twap_buy(self, orders: List, executor: object) -> Dict:
        """连续竞价：先提交全部卖单，再按 100 股整手 TWAP 买单。"""
        logger.info("TWAP 连续竞价（先卖后买）")

        sell_orders = [o for o in orders if o.direction == "sell"]
        buy_orders = [o for o in orders if o.direction == "buy"]
        report = {
            "submitted": 0,
            "reused": 0,
            "deferred": 0,
            "failed": 0,
            "failure_details": [],
        }

        # 开盘价定价（仅调用方显式开启时生效）：早盘抢成交用 ±bps，补发用封顶开盘价。
        self._reprice_from_open(orders, executor)

        def _fail(detail: str) -> None:
            report["failure_details"].append(detail)

        def _defer(detail: str) -> None:
            report["failure_details"].append(detail)

        for order in sell_orders:
            outcome = await self._submit(executor, order)
            if outcome == "submitted":
                report["submitted"] += 1
                self.execution_stats["twap_sell_count"] += 1
            elif outcome == "reused":
                report["reused"] += 1
            else:
                report["failed"] += 1
                _fail(f"{order.stock_code} 卖单未能提交到 QMT（见上方 broker 日志）")

        # 只有本轮真的新提交了卖单，才有"先卖后买等成交回报"这层顺序依赖；
        # 重复触发时卖单全部命中已有桥序号、跳过重发，不必白等 3 轮 × 2 秒。
        new_sell_submits = report["submitted"]
        if sell_orders:
            logger.info("已提交卖单 %s（新提交 %s / 复用 %s），失败 %s",
                        len(sell_orders), new_sell_submits,
                        report["reused"], report["failed"])

        if not buy_orders:
            logger.info("无买入订单")
            return report

        # 9:15 集合竞价不再一刀切推迟全部买单：现金足以覆盖的买单在首拍一并报出，
        # 抢开盘时间优先；只有现金不足、依赖卖单回款的买单才留到 9:25 起补发
        # （集合竞价成交当日回款即可用，仅成交回报推送有秒级延迟）。
        # 判断依据就是下面逐笔的 real_cash 检查（sell_not_settled / skip_sell_wait）。
        self._prefill_buy_prices(buy_orders, executor)
        skip_sell_wait = self.open_auction_mode or self._in_open_auction_silent_window()
        if new_sell_submits > 0 and not skip_sell_wait:
            await self._wait_for_sell_settlement(executor)
        had_sell_batch = bool(sell_orders)
        real_cash = self._real_time_cash(executor)
        if real_cash is not None:
            logger.info("买入前实时现金检查：%.0f", real_cash)

        TWAP_SLICES = self.twap_slices
        TWAP_INTERVAL = self.twap_interval_seconds

        for order in buy_orders:
            batches = self._lot_batches(order.volume, TWAP_SLICES, self.A_SHARE_LOT)
            if not batches:
                logger.error(
                    "%s 买单量 %s 无法按 100 股整手下单，跳过",
                    order.stock_code,
                    order.volume,
                )
                report["failed"] += 1
                _fail(
                    f"{order.stock_code} 买单未提交：数量 {order.volume} 无法拆成 100 股整手"
                )
                continue

            all_ok = True
            deferred_order = False
            for batch_idx, batch_qty in enumerate(batches):
                # 不拆批时直接用父单 order_id 报柜台，避免库里 created 父单 + _B0 pending 双行。
                if len(batches) == 1:
                    batch_order = order
                else:
                    batch_order = self._create_batch_order(order, batch_idx, batch_qty)
                if real_cash is not None:
                    px = float(batch_order.price or 0.0)
                    cost = batch_order.volume * px
                    if px > 0 and cost > real_cash + 1e-6:
                        sell_not_settled = had_sell_batch and (
                            new_sell_submits > 0 or report["reused"] > 0
                        )
                        if sell_not_settled or skip_sell_wait or self.cash_shortage_deferred:
                            logger.error(
                                "%s 第 %s 批金额 %.0f 超过实时可用现金 %.0f，"
                                "等待卖单回款或静默期/补发不追单，推迟该标的买单",
                                order.stock_code, batch_idx, cost, real_cash,
                            )
                            report["deferred"] += 1
                            _defer(
                                f"{order.stock_code} 买单推迟：第 {batch_idx + 1} 批约需 "
                                f"{cost:.0f} 元，可用现金 {real_cash:.0f} 元"
                                f"（等待卖单回款或现金补足；9:25~11:30 窗口内下一拍再试）"
                            )
                            deferred_order = True
                            all_ok = True
                            break
                        logger.error(
                            "%s 第 %s 批金额 %.0f 超过实时可用现金 %.0f"
                            "（卖单可能未完全成交/资金不足），跳过该标的剩余分批",
                            order.stock_code, batch_idx, cost, real_cash,
                        )
                        _fail(
                            f"{order.stock_code} 买单未提交：第 {batch_idx + 1} 批约需 "
                            f"{cost:.0f} 元，账户可用现金仅 {real_cash:.0f} 元"
                            f"（卖单回款可能尚未到账或已被冻结）"
                        )
                        all_ok = False
                        break
                outcome = await self._submit(executor, batch_order)
                if outcome == "submitted":
                    report["submitted"] += 1
                    self.execution_stats["twap_buy_count"] += 1
                    # 提交成功即认为这笔金额被"占用"——真实broker在接受委托
                    # 时就会冻结对应资金，不是等成交才扣，这里同步扣减本地
                    # 跟踪值，避免同一笔现金被后面的批次/标的重复计入预算。
                    if real_cash is not None:
                        px = float(batch_order.price or 0.0)
                        real_cash -= batch_order.volume * px
                elif outcome == "reused":
                    # 复用已有委托：资金在首次提交时就已冻结，不重复计入
                    # 本轮 submitted，也不再扣一次本地预算。
                    report["reused"] += 1
                else:
                    all_ok = False
                    logger.error(
                        "%s 第 %s 批失败，停止该标的后续分批",
                        order.stock_code, batch_idx,
                    )
                    _fail(
                        f"{order.stock_code} 买单第 {batch_idx + 1} 批提交失败（见 broker 日志）"
                    )
                    break

                if batch_idx < len(batches) - 1 and TWAP_INTERVAL > 0:
                    await asyncio.sleep(TWAP_INTERVAL)
                    if self.get_current_strategy() != "twap_buy":
                        logger.error(
                            "%s 已离开连续竞价，停止剩余分批", order.stock_code
                        )
                        all_ok = False
                        break

            if not all_ok and not deferred_order:
                report["failed"] += 1

        logger.info(
            "TWAP 结束: 提交 %s / 复用 %s / 推迟 %s / 失败 %s",
            report["submitted"],
            report["reused"],
            report["deferred"],
            report["failed"],
        )
        return report

    async def _execute_final_orders(self, orders: List, executor: object) -> Dict:
        """收盘集合竞价（14:57-15:00）：提交剩余买卖单，强制限价。

        - 收盘集合竞价必须使用限价单，市价单会被交易所拒收
        - 买单必须 100 股整手
        """
        logger.info("收盘集合竞价补单策略（限价单，禁市价）")
        report = {"submitted": 0, "reused": 0, "deferred": 0, "failed": 0}

        for order in orders:
            if order.direction == "buy":
                if order.volume < self.A_SHARE_LOT or order.volume % self.A_SHARE_LOT != 0:
                    logger.error(
                        "%s 尾盘买单量 %s 非整手，跳过",
                        order.stock_code,
                        order.volume,
                    )
                    report["failed"] += 1
                    continue
            # 收盘集合竞价强制限价（无论买卖）
            if getattr(order, 'price_type', 'limit') != 'limit':
                order.price_type = 'limit'
            outcome = await self._submit(executor, order)
            if outcome == "submitted":
                report["submitted"] += 1
                self.execution_stats['final_buy_count'] += 1
            elif outcome == "reused":
                report["reused"] += 1
            else:
                report["failed"] += 1

        logger.info(
            "尾盘补单: 提交 %s / 失败 %s",
            report["submitted"],
            report["failed"],
        )
        return report

    def _create_batch_order(self, original_order, batch_idx: int, batch_volume: int):
        """
        创建分批订单

        Args:
            original_order: 原始订单
            batch_idx: 批次索引
            batch_volume: 批次数量

        Returns:
            Order: 新的分批订单
        """
        from zstock.common.entity.order_entity import Order

        batch_id = f"{original_order.order_id}_B{batch_idx}"

        batch_order = Order(
            order_id=batch_id,
            stock_code=original_order.stock_code,
            direction=original_order.direction,
            volume=batch_volume,
            price_type=original_order.price_type,
            price=original_order.price,
        )

        return batch_order

    def _get_strategy_stats(self) -> dict:
        """获取策略执行统计"""
        return self.execution_stats.copy()

    def _reset_stats(self) -> None:
        """重置统计信息"""
        for key in self.execution_stats:
            self.execution_stats[key] = 0

        logger.info("✅ 执行统计已重置")

    @staticmethod
    def _lot_batches(volume: int, slices: int, lot: int = 100) -> List[int]:
        """把股数切成不超过 slices 批，每批都是 lot 的整数倍。

        买单不足一手则返回空列表（由调用方跳过），避免拆出 20/60 这种废单。
        """
        if volume <= 0 or slices <= 0 or lot <= 0:
            return []
        if volume < lot or volume % lot != 0:
            return []
        n = min(slices, volume // lot)
        chunk = (volume // n) // lot * lot
        if chunk < lot:
            return [volume]
        batches = [chunk] * n
        batches[-1] += volume - chunk * n
        return [b for b in batches if b > 0]
