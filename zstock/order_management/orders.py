"""
订单生成与对账

- OrderGenerator: 目标持仓 vs 当前持仓 → 订单列表；落库 created
- TradeSettlement: 券商持仓同步、目标股数 vs 券商对账
"""

import logging
import re
from datetime import datetime, timezone
from typing import Dict, List, Optional

import pandas as pd

from zstock.common.utils.common_utils import (
    buy_shares,
    normalize_code,
    sell_shares,
    shanghai_now_iso,
)
from zstock.common.entity.order_entity import Order
from zstock.data_management.stores import order_store

logger = logging.getLogger(__name__)

ORDER_COLLECTION_NAME = "orders"


class OrderGenerator:
    """订单黑盒：generate_orders / lots_from_positions / persist_orders。"""

    # 2026-12-12 新增：下单前最后一道硬性风控上限，独立于策略层自己的权重计算
    # （max_weight_per_stock / book_regime.max_weight 等都在 strategy_management 里，
    # 一旦那边的计算出 bug——比如本该 20% 却算成 60%，但仍 ≤100% 总资金，
    # _cap_buys_to_cash 这种"不超过总资产"的检查挡不住——这里再兜底砍一次。
    # 阈值按用户要求写死在这里：单股票 10%、单行业 ETF 20%。注意这比策略层自己
    # 设计的上限更紧（README 第 7/8 节：个股正常上限 20%、单只行业 ETF 上限 40%），
    # 所以不只是"异常才触发的安全阀"，正常运行时也会实际砍掉策略算出来的目标权重——
    # 这是故意的（用户要求），但意味着回测用的 20%/40% 上限和实盘实际能跑到的权重
    # 不是同一回事，解读实盘表现时要记得这一层。
    _HARD_STOCK_WEIGHT_CAP = 0.10
    _HARD_INDUSTRY_ETF_WEIGHT_CAP = 0.20

    def __init__(self):
        self.orders: Dict[str, Order] = {}
        self.trade_date: Optional[str] = None
        self.order_sequence = 0
        # 2026-12-14 新增（第三方代码审查报告claim 5，已核实）：generate_orders
        # 算单过程中真的抛异常时，和"目标已对齐、本来就不需要下单"一样都返回
        # 空列表[]——调用方（pipeline.py）单看返回值完全分不出这两种情况，
        # 日志只记一行 error 就过去了，上层把它当成"no_orders"这种偏正常的
        # 状态处理，不会主动触发实时告警。这里记一份最近一次算单异常的文本，
        # 调用方可以在拿到空列表后检查这个字段，判断"真的没有订单"还是
        # "算单崩了"，从而给出不同的status/告警。每次调用开头清空，不会把
        # 上一次的异常误判成这一次也失败了。
        self.last_generation_error: Optional[str] = None
        logger.info("✅ OrderGenerator 初始化完成")

    @staticmethod
    def _classify_code(stock_code: str) -> str:
        """stock / industry_etf / other（债券、黄金、银行、指数——不做硬顶，低波
        sleeve 本来就是防御/分散用的，不是这次风控要管的集中度风险）。"""
        from zstock.common.book_codes import (
            BANK,
            BOND,
            BOND_FALLBACK,
            BOND30,
            GOLD,
            INDEX_CODE,
            INDUSTRY_ETFS,
            POLICY,
        )

        code = normalize_code(stock_code)
        if code in INDUSTRY_ETFS:
            return "industry_etf"
        if code in {BOND, BOND_FALLBACK, BOND30, GOLD, POLICY, BANK, INDEX_CODE}:
            return "other"
        return "stock"

    @classmethod
    def _apply_hard_weight_caps(
        cls,
        target_positions: pd.DataFrame,
        price_map: Dict[str, float],
        total_capital: Optional[float],
        stock_cap: Optional[float] = None,
        industry_etf_cap: Optional[float] = None,
    ) -> pd.DataFrame:
        """下单前最后一道硬顶：单股票 ≤10%、单行业 ETF ≤20%。

        只砍超限部分，砍掉的权重不重新分配给别的标的——安全阀该做的是减少风险
        暴露，不该自己决定把省下来的钱挪去哪（那是策略层的职责，不该在执行层
        重新发明一套分配逻辑）。有 `weight` 列的行直接按权重砍；只有
        `target_shares` 的行，只在能用 price_map + total_capital 换算出权重时才
        检查——换算不出来时保持原值不动，不能因为"看不懂"就动它（缺价本身已经在
        `_row_to_volume` 里处理：跳过该标的，不当成 0 去清仓）。
        """
        if target_positions is None or target_positions.empty:
            return target_positions
        has_weight = "weight" in target_positions.columns
        has_shares = "target_shares" in target_positions.columns
        if not has_weight and not has_shares:
            return target_positions

        stock_cap = cls._HARD_STOCK_WEIGHT_CAP if stock_cap is None else float(stock_cap)
        industry_etf_cap = (
            cls._HARD_INDUSTRY_ETF_WEIGHT_CAP
            if industry_etf_cap is None
            else float(industry_etf_cap)
        )
        cap_total = float(total_capital) if total_capital and float(total_capital) > 0 else None

        df = target_positions.copy()
        for idx, row in df.iterrows():
            code = row.get("stock_code")
            if not code:
                continue
            kind = cls._classify_code(str(code))
            if kind == "other":
                continue
            cap = industry_etf_cap if kind == "industry_etf" else stock_cap

            # target_shares 优先于 weight（和 _row_to_volume 的既有取值顺序一致：
            # 两列都在时按 target_shares 算股数，weight 列被忽略）——这里的检查/
            # 改写也要按同一顺序，否则一行两列都填了的数据会被按 weight 误判。
            row_has_shares = has_shares and not pd.isna(row.get("target_shares"))
            row_has_weight = has_weight and not pd.isna(row.get("weight"))

            if row_has_shares:
                if not cap_total:
                    continue
                price = float(price_map.get(str(code), 0.0) or 0.0)
                if price <= 0:
                    continue  # 缺价，换算不出权重，保持原值不动
                try:
                    shares = float(row["target_shares"])
                except (TypeError, ValueError):
                    continue
                weight = (shares * price) / cap_total
                if weight <= cap + 1e-9:
                    continue
                logger.error(
                    "🛑 硬风控：%s(%s) 目标权重 %.2f%% 超过执行层硬顶 %.0f%%，"
                    "砍到上限后不重新分配给其他标的",
                    code, kind, weight * 100, cap * 100,
                )
                df.at[idx, "target_shares"] = buy_shares(
                    str(code), int((cap_total * cap) / price)
                )
                continue

            if row_has_weight:
                try:
                    weight = float(row["weight"])
                except (TypeError, ValueError):
                    continue
                if weight <= cap + 1e-9:
                    continue
                logger.error(
                    "🛑 硬风控：%s(%s) 目标权重 %.2f%% 超过执行层硬顶 %.0f%%，"
                    "砍到上限后不重新分配给其他标的",
                    code, kind, weight * 100, cap * 100,
                )
                df.at[idx, "weight"] = cap
        return df

    @staticmethod
    def _position_code_column(df: pd.DataFrame) -> str:
        if "stock_code" in df.columns:
            return "stock_code"
        if "code" in df.columns:
            return "code"
        raise KeyError("持仓 DataFrame 须包含 code 或 stock_code 列")

    @staticmethod
    def _normalize_positions_df(df: Optional[pd.DataFrame]) -> pd.DataFrame:
        """统一为 stock_code(6位) + volume/weight/target_shares 列。"""
        if df is None or df.empty:
            return pd.DataFrame(columns=["stock_code", "volume"])

        out = df.copy()
        code_col = OrderGenerator._position_code_column(out)
        if code_col != "stock_code":
            out = out.rename(columns={code_col: "stock_code"})
        out["stock_code"] = out["stock_code"].astype(str).map(normalize_code)
        return out

    @staticmethod
    def _extract_stock_code(row: pd.Series) -> Optional[str]:
        for col in ("stock_code", "code"):
            if col in row.index:
                val = row.get(col)
                if val is not None and str(val) not in ("", "nan", "None"):
                    return normalize_code(str(val))
        return None

    def generate_orders(
        self,
        target_positions: pd.DataFrame,
        current_positions: Optional[pd.DataFrame] = None,
        trade_date: Optional[str] = None,
        price_map: Optional[Dict[str, float]] = None,
        total_capital: Optional[float] = None,
        available_cash: Optional[float] = None,
    ) -> List[Order]:
        """根据目标/当前持仓生成订单列表。

        缺行情时跳过该标的、保留当前持仓，绝不把目标股数当成 0 去清仓。
        用 weight 换算时必须传入有效 total_capital，不再默认 1000 万。
        """
        from zstock.common.utils.common_utils import normalize_date

        logger.info("📋 开始生成订单")

        self.last_generation_error = None
        if trade_date is None:
            trade_date = pd.Timestamp.today().strftime("%Y-%m-%d")
        self.trade_date = normalize_date(trade_date)
        self.order_sequence = 0
        orders: List[Order] = []

        target_positions = self._normalize_positions_df(target_positions)
        if target_positions.empty:
            logger.error("⚠️ 目标持仓为空")
            return orders

        current_positions = self._normalize_positions_df(current_positions)
        raw_price_map = price_map or {}
        price_map = {}
        for k, v in raw_price_map.items():
            if v is None:
                continue
            try:
                px = float(v)
            except (TypeError, ValueError):
                continue
            if px > 0:
                price_map[normalize_code(k)] = px

        # 2026-12-12 新增：下单前最后一道硬性风控上限（单股票 10% / 单行业 ETF
        # 20%），独立于策略层自己算出来的目标权重——在这里砍，而不是在策略层，
        # 是为了就算策略层的权重计算真出 bug，这道检查也不会跟着被绕过。
        target_positions = self._apply_hard_weight_caps(
            target_positions, price_map, total_capital
        )

        try:
            current_map: Dict[str, int] = {}
            can_use_map: Dict[str, int] = {}
            for _, row in current_positions.iterrows():
                stock_code = row.get("stock_code")
                volume = int(row.get("volume", 0) or 0)
                if not stock_code:
                    continue
                current_map[str(stock_code)] = volume
                if "can_use_volume" in row.index and not pd.isna(row.get("can_use_volume")):
                    try:
                        can_use = int(row.get("can_use_volume"))
                    except (TypeError, ValueError):
                        can_use = volume
                else:
                    can_use = volume
                can_use_map[str(stock_code)] = max(0, min(can_use, volume))

            target_codes = set(target_positions["stock_code"].astype(str))
            current_codes = set(current_map.keys())

            sell_codes = current_codes - target_codes
            buy_codes = target_codes - current_codes
            adjust_codes = target_codes & current_codes

            logger.info(
                f"   卖出 {len(sell_codes)} / 买入 {len(buy_codes)} / 调仓 {len(adjust_codes)}"
            )

            for stock_code in sell_codes:
                vol = current_map.get(stock_code, 0)
                qty = sell_shares(
                    stock_code, vol, vol, can_use_map.get(stock_code, vol)
                )
                if qty > 0:
                    orders.append(self._create_order(stock_code, "sell", qty, "limit", price_map.get(normalize_code(stock_code))))

            skipped: List[str] = []

            for stock_code in adjust_codes:
                target_row = target_positions[target_positions["stock_code"] == stock_code]
                if target_row.empty:
                    continue
                target_vol = self._row_to_volume(
                    target_row.iloc[0], price_map, total_capital
                )
                if target_vol is None:
                    skipped.append(stock_code)
                    continue
                cur_vol = current_map.get(stock_code, 0)
                if target_vol < cur_vol:
                    qty = sell_shares(
                        stock_code,
                        cur_vol - target_vol,
                        cur_vol,
                        can_use_map.get(stock_code, cur_vol),
                    )
                    if qty > 0:
                        orders.append(self._create_order(stock_code, "sell", qty, "limit", price_map.get(normalize_code(stock_code))))

            for stock_code in buy_codes:
                target_row = target_positions[target_positions["stock_code"] == stock_code]
                if target_row.empty:
                    continue
                target_vol = self._row_to_volume(
                    target_row.iloc[0], price_map, total_capital
                )
                if target_vol is None:
                    skipped.append(stock_code)
                    continue
                if target_vol > 0:
                    orders.append(self._create_order(stock_code, "buy", target_vol, "limit", price_map.get(normalize_code(stock_code))))

            for stock_code in adjust_codes:
                if stock_code in skipped:
                    continue
                target_row = target_positions[target_positions["stock_code"] == stock_code]
                if target_row.empty:
                    continue
                target_vol = self._row_to_volume(
                    target_row.iloc[0], price_map, total_capital
                )
                if target_vol is None:
                    skipped.append(stock_code)
                    continue
                cur_vol = current_map.get(stock_code, 0)
                if target_vol > cur_vol:
                    qty = buy_shares(stock_code, target_vol - cur_vol)
                    if qty > 0:
                        orders.append(self._create_order(stock_code, "buy", qty, "limit", price_map.get(normalize_code(stock_code))))

            if skipped:
                logger.error(
                    "❌ 缺价或无法换算，已跳过（保留当前持仓，不清仓）: %s",
                    skipped,
                )

            orders = self._cap_buys_to_cash(
                orders, price_map, total_capital, available_cash
            )

            for order in orders:
                self.orders[order.order_id] = order

            logger.info(
                f"✅ 订单生成完成 共 {len(orders)} 个 ("
                f"卖出 {sum(1 for o in orders if o.direction == 'sell')}, "
                f"买入 {sum(1 for o in orders if o.direction == 'buy')})"
            )
            # 每笔订单明细必须落日志：早盘按影子账生成的单子是否正确（买卖方向、
            # 数量、限价）只有看到逐笔数据才能核对，概要的"共 N 个"不够。
            for order in orders:
                px = f"{order.price:.3f}" if isinstance(order.price, (int, float)) else "None"
                logger.info(
                    "  订单 %s %s %s x%d %s价 %s",
                    order.order_id, order.stock_code, order.direction,
                    order.volume, order.price_type, px,
                )
            return orders

        except Exception as e:
            logger.error(f"❌ 订单生成失败: {e}", exc_info=True)
            # 2026-12-14 新增：记下异常文本，调用方据此区分"算单真的崩了"
            # 和"目标已对齐、本来就不需要下单"——两者返回值都是空列表，
            # 调用方之前只能看日志，不会主动告警。
            self.last_generation_error = str(e)
            return []

    @staticmethod
    def _cap_buys_to_cash(
        orders: List[Order],
        price_map: Dict[str, float],
        total_capital: Optional[float],
        available_cash: Optional[float],
    ) -> List[Order]:
        """买单金额不超过可用现金 + 本批卖出回款。权重超过总资产的买单丢掉。"""
        if not orders:
            return orders
        sells = [o for o in orders if o.direction == "sell"]
        buys = [o for o in orders if o.direction == "buy"]
        if total_capital is not None and float(total_capital) > 0:
            cap = float(total_capital)
            kept = []
            for order in buys:
                px = float(price_map.get(order.stock_code, 0.0) or 0.0)
                if px > 0 and order.volume * px > cap * 1.001:
                    logger.error(
                        "买单 %s 金额 %.0f 超过总资产 %.0f，丢弃",
                        order.stock_code, order.volume * px, cap,
                    )
                    continue
                kept.append(order)
            buys = kept
        if available_cash is None:
            return sells + buys
        budget = max(0.0, float(available_cash))
        for order in sells:
            px = float(price_map.get(order.stock_code, 0.0) or 0.0)
            if px > 0:
                budget += order.volume * px
        need = 0.0
        priced: List[tuple] = []
        for order in buys:
            px = float(price_map.get(order.stock_code, 0.0) or 0.0)
            if px <= 0:
                logger.error("买单 %s 缺价，丢弃", order.stock_code)
                continue
            priced.append((order, px))
            need += order.volume * px
        if need <= budget + 1e-6 or need <= 0:
            return sells + [order for order, _px in priced]
        scale = budget / need
        logger.error(
            "买单金额 %.0f 超过可用 %.0f（含卖出回款），按 %.2f 缩小",
            need, budget, scale,
        )
        scaled: List[Order] = []
        for order, px in priced:
            qty = buy_shares(order.stock_code, int(order.volume * scale))
            if qty <= 0:
                logger.error("缩小后 %s 不足一手，跳过买入", order.stock_code)
                continue
            order.volume = qty
            scaled.append(order)
        return sells + scaled

    def _create_order(
        self,
        stock_code: str,
        direction: str,
        volume: int,
        price_type: str = "market",
        price: Optional[float] = None,
    ) -> Order:
        self.order_sequence += 1
        # order_id 必须是确定性的业务键（trade_date + code + direction），不能带
        # 随机 uuid 或自增序号：broker.submit_order 的幂等判断是"按 order_id 查库，
        # 已有同 id 就跳过重发"。如果每次调用 generate_orders() 都生成不同的
        # order_id（哪怕目标持仓和当前持仓完全没变），这个幂等判断就形同虚设——
        # 进程重启 / 调度与人工重复触发同一天的 pipeline，会把同样的买卖差额当成
        # "新订单"再提交一遍，导致仓位翻倍或超卖。同一天同一代码同一方向只应
        # 产出一笔父订单（sell_codes/buy_codes/adjust_codes 本身是按 code 去重的
        # 集合），TWAP 子批次在 order_id 后面另加 "_B{i}" 后缀，不受影响。
        # 当前系统只对接单一 QMT 账户（见 qmt_util.py 的 account_id），尚无多账户
        # 并发写同一 orders 表的场景；若未来接入多账户，这里要把
        # account_id 一并编进 key，否则不同账户会撞到同一个 order_id。
        order_id = f"{self.trade_date.replace('-', '')}-{normalize_code(stock_code)}-{direction[:1].upper()}"
        return Order(
            order_id=order_id,
            stock_code=normalize_code(stock_code),
            direction=direction,
            volume=volume,
            price_type=price_type,
            price=price,
            trade_date=self.trade_date,
        )

    @staticmethod
    def _row_to_volume(
        row: pd.Series,
        price_map: Dict[str, float],
        total_capital: Optional[float],
    ) -> Optional[int]:
        """从行数据中提取目标股数。优先 target_shares，否则 weight × 价格。

        返回 None 表示无法确定（缺价、缺资金等）。调用方必须跳过该标的，
        不得把 None 当成 0 股去生成卖单。
        """
        if "target_shares" in row.index and not pd.isna(row["target_shares"]):
            try:
                return max(int(row["target_shares"]), 0)
            except (TypeError, ValueError):
                logger.error("target_shares 无法解析，跳过该标的")
                return None

        if "weight" in row.index and not pd.isna(row["weight"]):
            try:
                weight = float(row["weight"])
            except (TypeError, ValueError):
                return None
            stock_code = OrderGenerator._extract_stock_code(row)
            if not stock_code:
                return None
            if weight <= 0:
                return 0
            if weight > 1.0 + 1e-6:
                logger.error("权重 %.2f 超过 100%%，拒绝换算股数: %s", weight, stock_code)
                return None
            if total_capital is None or total_capital <= 0:
                logger.error(
                    "缺少有效总资金，无法把 weight 换算成股数: %s", stock_code
                )
                return None
            price = float(price_map.get(stock_code, 0.0) or 0.0)
            if price <= 0:
                logger.error(
                    "缺少最新价，无法把 weight 换算成股数（跳过，不清仓）: %s",
                    stock_code,
                )
                return None
            shares = int((total_capital * weight) / price)
            notional = shares * price
            if notional > float(total_capital) * 1.001:
                logger.error(
                    "目标金额 %.0f 超过账户总资产 %.0f，拒绝: %s",
                    notional, float(total_capital), stock_code,
                )
                return None
            lot_shares = buy_shares(stock_code, shares)
            if lot_shares <= 0:
                logger.error(
                    "正权重整手后不足 1 手，跳过（不清仓）: %s weight=%s price=%s",
                    stock_code,
                    weight,
                    price,
                )
                return None
            return lot_shares
        if "volume" in row.index and not pd.isna(row["volume"]):
            try:
                return max(int(row["volume"]), 0)
            except (TypeError, ValueError):
                return None
        logger.error("目标行既无 target_shares 也无 weight，跳过")
        return None

    def lots_from_positions(
        self,
        positions: Optional[pd.DataFrame],
        price_map: Optional[Dict[str, float]] = None,
        total_capital: Optional[float] = None,
    ) -> pd.DataFrame:
        """目标持仓 → stock_code + volume（股）。换算失败的标的不出现在结果里。"""
        df = self._normalize_positions_df(positions)
        if df.empty:
            return pd.DataFrame(columns=["stock_code", "volume"])
        raw = price_map or {}
        px: Dict[str, float] = {}
        for k, v in raw.items():
            if v is None:
                continue
            try:
                price = float(v)
            except (TypeError, ValueError):
                continue
            if price > 0:
                px[normalize_code(k)] = price
        rows = []
        for _, row in df.iterrows():
            vol = self._row_to_volume(row, px, total_capital)
            if vol is None:
                continue
            rows.append({"stock_code": str(row["stock_code"]), "volume": int(vol)})
        if not rows:
            return pd.DataFrame(columns=["stock_code", "volume"])
        return pd.DataFrame(rows)

    def _get_orders(self, order_id: Optional[str] = None) -> List[Order]:
        if order_id:
            order = self.orders.get(order_id)
            return [order] if order else []
        return list(self.orders.values())

    def _update_order_status(
        self,
        order_id: str,
        status: str,
        filled_volume: int = 0,
        filled_price: Optional[float] = None,
    ) -> bool:
        order = self.orders.get(order_id)
        if not order:
            logger.error(f"❌ 订单不存在: {order_id}")
            return False
        order.status = status
        order.filled_volume = filled_volume
        order.filled_price = filled_price
        order.updated_at = shanghai_now_iso()
        logger.info(f"📝 订单状态更新: {order_id} → {status}")
        return True

    def _export_orders(self, format: str = "dataframe"):
        orders = list(self.orders.values())
        if format == "dataframe":
            data = [o.to_dict() for o in orders]
            return pd.DataFrame(data) if data else pd.DataFrame()
        if format == "list":
            return [o.to_dict() for o in orders]
        if format == "dict":
            return {o.order_id: o.to_dict() for o in orders}
        logger.error(f"❌ 未知的导出格式: {format}")
        return None

    # 已报出但未终结的状态：剩余量仍可能成交，补单时必须先扣掉
    _INFLIGHT_STATUSES = frozenset(
        {"submitting", "pending", "partial_filled", "pending_cancel", "cancel_failed"}
    )

    @classmethod
    def resolve_repeat_orders(
        cls,
        orders: List[Order],
        existing_docs: List[Dict],
        position_map: Optional[Dict[str, Dict[str, int]]] = None,
        target_map: Optional[Dict[str, int]] = None,
    ) -> tuple:
        """同一天同代码同方向再次下单时，区分「重复触发」和「真的还要再下一笔」。

        order_id 只含 日期-代码-方向，第二笔会命中第一笔的幂等守卫被跳过，还会
        被计成 reused（视为成功）。这里按当天已有的同族订单（父单、TWAP 子单
        ``_B{i}``、补单 ``-R{n}``）判断：

        - 没有同族记录，或都还是 created：原 order_id 不变（正常首次/重试）。
        - 有在途委托：只补「需要量 − 在途剩余量」；已被在途覆盖的不再下单，
          计入返回的 covered。
        - 前一笔已成交：持仓已经反映它，剩余差额是新需求，换新序号下单。
        - 最近一笔被拒/被撤且没有在途：沿用它的 order_id，由 submit_order 明确
          返回失败，不自动重发（当天是否重挂由调用方决定）。

        新序号形如 ``20260101-600000-R2-S``：仍以日期开头、以方向结尾（盘中
        补买按 ``-B`` 结尾识别买单），且由已有记录推出，并发触发会得到同一个 id，
        仍受数据库抢占保护。

        返回 (要提交的订单, 已被在途委托覆盖的订单数)。
        """
        position_map = position_map or {}
        target_map = target_map or {}
        out: List[Order] = []
        covered = 0
        for order in orders:
            day, code, side = order.order_id.split("-")[:3]
            pattern = re.compile(
                rf"^{re.escape(day)}-{re.escape(code)}(?:-R(\d+))?-{re.escape(side)}(?:_B\d+)?$"
            )
            family: List[tuple] = []
            for doc in existing_docs or []:
                hit = pattern.match(str(doc.get("order_id") or ""))
                if hit:
                    family.append((int(hit.group(1) or 1), doc))
            sent = [(seq, d) for seq, d in family if str(d.get("status") or "") != "created"]
            if not sent:
                out.append(order)
                continue

            inflight = 0
            for _seq, doc in sent:
                if str(doc.get("status") or "") in cls._INFLIGHT_STATUSES:
                    inflight += max(
                        0,
                        int(doc.get("volume") or 0) - int(doc.get("filled_volume") or 0),
                    )
            latest = max(seq for seq, _d in sent)
            if inflight <= 0:
                latest_statuses = {str(d.get("status") or "") for s, d in sent if s == latest}
                if latest_statuses & {"rejected", "cancelled"}:
                    order.order_id = cls._sequenced_order_id(day, code, side, latest)
                    out.append(order)
                    continue

            need = int(order.volume)
            pos = position_map.get(code) or {}
            if order.direction == "sell" and pos:
                # 卖单数量已被 can_use（扣掉在途冻结）封顶，要用持仓差额还原真实需求
                need = max(need, int(pos.get("volume", 0)) - int(target_map.get(code, 0)))
            extra = need - inflight
            if order.direction == "sell":
                volume = sell_shares(
                    code, extra, int(pos.get("volume", order.volume)),
                    int(pos.get("can_use_volume", order.volume)),
                )
            else:
                volume = buy_shares(code, min(extra, int(order.volume)))
            if volume <= 0:
                covered += 1
                logger.info(
                    "订单 %s 已被当天在途委托覆盖（需要 %s，在途 %s），不重复下单",
                    order.order_id, need, inflight,
                )
                continue
            old_id = order.order_id
            order.order_id = cls._sequenced_order_id(day, code, side, latest + 1)
            order.volume = volume
            logger.info(
                "当天 %s 已有委托，按剩余差额追加新订单 %s x%s（在途 %s）",
                old_id, order.order_id, volume, inflight,
            )
            out.append(order)
        return out, covered

    @staticmethod
    def _sequenced_order_id(day: str, code: str, side: str, seq: int) -> str:
        return f"{day}-{code}-{side}" if seq <= 1 else f"{day}-{code}-R{seq}-{side}"

    @staticmethod
    async def persist_orders(
        orders: List[Order], database_service=None, *, extra_fields: Optional[Dict] = None
    ) -> bool:
        """把订单落库为 created（幂等：$setOnInsert，不覆盖已存在文档）。

        与 XtQuantExecutor 共用 orders 表，按 order_id 幂等：
          created  (OrderGenerator.persist_orders)
              → pending  (submit_order 成功后写 xt_order_id/status)
              → filled / partial / cancelled / rejected

        extra_fields：补跑/回放等只落库不报单的场景写入的标记字段（如
        qmt_submitted=False / source=backfill）。同样走 $setOnInsert，绝不覆盖
        已存在的真实委托文档。
        """
        if not orders:
            return True
        try:
            for o in orders:
                doc = o.to_dict()
                # 落库必须是 created。对象默认若被写成 pending，提交侧会把它当成已发送而跳过。
                doc["status"] = "created"
                if not doc.get("trade_date") and self.trade_date:
                    doc["trade_date"] = self.trade_date
                if extra_fields:
                    doc.update(extra_fields)
                await order_store.insert_order_if_absent(doc["order_id"], doc)
            return True
        except Exception as e:
            logger.error(f"❌ 订单落库失败: {e}")
            return False

    @staticmethod
    async def mark_orders_not_submitted(
        orders: List[Order], reason: str, database_service=None
    ) -> None:
        """2026-12-10 新增：订单已经按 created 落库（persist_orders），但管道在
        真正调用 submit_order 之前就整体拒绝了（比如收市后点了下单按钮）——
        这批订单永远不会走到 pending，之前就一直留在 created，和"马上要提交"
        的订单在订单列表里完全看不出区别，列表会越攒越多这类死单。这里统一
        标成 rejected 并记下原因，状态机变成
        created → rejected（本函数）｜pending（真的提交了）→ filled/…
        失败只记日志，不抛出——这是收尾动作，不能让它反过来打断调用方已经
        要返回的失败结果。
        """
        if not orders:
            return
        order_ids = [o.order_id for o in orders]
        try:
            await order_store.update_orders_matching_status(
                order_ids,
                "created",
                {
                    "status": "rejected",
                    "reject_reason": reason,
                    "updated_at": shanghai_now_iso(),
                },
            )
        except Exception as e:
            logger.error(f"❌ 标记未提交订单失败: {e}")


class TradeSettlement:
    """
    成交回报处理器

    职责：
    - 监听和处理成交回报
    - 更新实际持仓
    - 计算执行成本和滑点
    - 记录成交明细

    属性：
        trades: 成交记录 {trade_id: trade_info}
        current_positions: 当前持仓
    """

    def __init__(self):
        """初始化成交回报处理器"""
        self.trades = {}  # {trade_id: trade_info}
        self.current_positions = {}  # {stock_code: volume}
        self.trade_sequence = 0

        logger.info("✅ TradeSettlement 初始化完成")

    def _handle_trade_report(self, order_id: str, filled_volume: int,
                           filled_price: float, order_direction: str,
                           stock_code: str) -> bool:
        """
        处理成交回报

        Args:
            order_id: 订单ID
            filled_volume: 成交数量
            filled_price: 成交价格
            order_direction: 交易方向（buy / sell）
            stock_code: 股票代码

        Returns:
            bool: 处理是否成功
        """
        try:
            logger.info(f"📥 处理成交回报: {order_id} {stock_code} "
                       f"{order_direction} x{filled_volume} @ {filled_price:.2f}")

            # ============================================================
            # 第一步：创建成交记录
            # ============================================================
            self.trade_sequence += 1
            trade_id = f"TRADE{self.trade_sequence:06d}"

            trade_info = {
                'trade_id': trade_id,
                'order_id': order_id,
                'stock_code': stock_code,
                'direction': order_direction,
                'volume': filled_volume,
                'price': filled_price,
                'amount': filled_volume * filled_price,
                'timestamp': shanghai_now_iso(),
            }

            self.trades[trade_id] = trade_info

            # ============================================================
            # 第二步：更新持仓
            # ============================================================
            self._update_position(stock_code, order_direction, filled_volume)

            # ============================================================
            # 第三步：计算滑点和成本
            # ============================================================
            # 滑点 = (成交价 - 预期价) / 预期价
            # 这里使用成交价格作为基准（实际应传入预期价格）
            trade_info['slippage'] = 0.0  # 待计算

            logger.info(f"✅ 成交回报处理完成: {trade_id}")

            return True

        except Exception as e:
            logger.error(f"❌ 成交回报处理失败: {e}")
            return False

    def _update_position(self, stock_code: str, direction: str, volume: int) -> None:
        """更新持仓"""
        current_volume = self.current_positions.get(stock_code, 0)

        if direction == 'buy':
            new_volume = current_volume + volume
        elif direction == 'sell':
            new_volume = max(0, current_volume - volume)
        else:
            logger.error(f"❌ 未知的交易方向: {direction}")
            return

        self.current_positions[stock_code] = new_volume

        logger.info(f"   持仓更新: {stock_code} {current_volume} → {new_volume}")

    def _reconcile_positions(self, xtquant_positions: List[Dict]) -> Dict:
        """
        对账：比较本地持仓和 XtQuant 持仓

        Args:
            xtquant_positions: XtQuant 返回的持仓列表

        Returns:
            Dict: 对账结果
                {
                    'matched': [...],       # 匹配的持仓
                    'discrepancies': [...], # 不一致的持仓
                    'status': 'ok' / 'warning' / 'error',
                }
        """
        logger.info("🔍 开始对账")

        # 创建 XtQuant 持仓字典（统一 6 位 code）
        from zstock.common.utils.common_utils import normalize_code

        xtquant_map = {
            normalize_code(p["code"]): int(p.get("volume", 0))
            for p in xtquant_positions
            if p.get("code")
        }

        matched = []
        discrepancies = []

        # 检查所有本地持仓
        for stock_code, local_volume in self.current_positions.items():
            xtquant_volume = xtquant_map.get(stock_code, 0)

            if local_volume == xtquant_volume:
                matched.append({
                    'stock_code': stock_code,
                    'local_volume': local_volume,
                    'xtquant_volume': xtquant_volume,
                    'status': 'matched',
                })
            else:
                discrepancies.append({
                    'stock_code': stock_code,
                    'local_volume': local_volume,
                    'xtquant_volume': xtquant_volume,
                    'difference': xtquant_volume - local_volume,
                    'status': 'discrepancy',
                })

                logger.error(f"   ⚠️ 持仓不一致: {stock_code} "
                             f"本地={local_volume}, XtQuant={xtquant_volume}")

        # 检查 XtQuant 中但本地没有的持仓
        for stock_code, xtquant_volume in xtquant_map.items():
            if stock_code not in self.current_positions:
                discrepancies.append({
                    'stock_code': stock_code,
                    'local_volume': 0,
                    'xtquant_volume': xtquant_volume,
                    'difference': xtquant_volume,
                    'status': 'unknown',
                })

                logger.error(f"   ⚠️ XtQuant 存在但本地不存在: {stock_code} "
                             f"x{xtquant_volume}")

        # 判断对账状态
        if not discrepancies:
            status = 'ok'
        elif len(discrepancies) <= len(matched):
            status = 'warning'
        else:
            status = 'error'

        result = {
            'matched_count': len(matched),
            'discrepancy_count': len(discrepancies),
            'matched': matched,
            'discrepancies': discrepancies,
            'status': status,
            'timestamp': shanghai_now_iso(),
        }

        logger.info(f"✅ 对账完成: {result['matched_count']} 正常, "
                   f"{result['discrepancy_count']} 异常, 状态={status}")

        return result

    def sync_positions_from_broker(self, broker_positions: List[Dict]) -> None:
        """用券商持仓初始化本地账本（对账前调用）。"""
        from zstock.common.utils.common_utils import normalize_code

        self.current_positions = {
            normalize_code(p["code"]): int(p.get("volume", 0))
            for p in broker_positions
            if p.get("code")
        }
        logger.info("📒 本地账本已从券商同步: %d 只", len(self.current_positions))

    def reconcile_target_vs_broker(
        self,
        target_lots: "pd.DataFrame",
        broker_positions: List[Dict],
    ) -> Dict:
        """对账：目标股数 vs 券商实际持仓。只吃 stock_code/code + volume。"""
        from zstock.common.utils.common_utils import normalize_code

        logger.info("🔍 目标持仓 vs 券商对账")

        lots: Dict[str, int] = {}
        if target_lots is not None and not target_lots.empty:
            code_col = "stock_code" if "stock_code" in target_lots.columns else "code"
            vol_col = "volume" if "volume" in target_lots.columns else "target_shares"
            for _, row in target_lots.iterrows():
                code = normalize_code(str(row[code_col]))
                try:
                    lots[code] = int(row[vol_col])
                except (TypeError, ValueError):
                    continue

        broker_map = {
            normalize_code(p["code"]): int(p.get("volume", 0))
            for p in broker_positions
            if p.get("code")
        }

        matched = []
        discrepancies = []

        for code, target_vol in lots.items():
            broker_vol = broker_map.get(code, 0)
            if target_vol == broker_vol:
                matched.append(
                    {"stock_code": code, "target_volume": target_vol, "broker_volume": broker_vol}
                )
            else:
                discrepancies.append(
                    {
                        "stock_code": code,
                        "target_volume": target_vol,
                        "broker_volume": broker_vol,
                        "difference": broker_vol - target_vol,
                    }
                )

        for code, broker_vol in broker_map.items():
            if code not in lots:
                discrepancies.append(
                    {
                        "stock_code": code,
                        "target_volume": 0,
                        "broker_volume": broker_vol,
                        "difference": broker_vol,
                        "status": "extra_holding",
                    }
                )

        if not discrepancies:
            status = "ok"
        elif len(discrepancies) <= len(matched):
            status = "warning"
        else:
            status = "error"

        result = {
            "matched_count": len(matched),
            "discrepancy_count": len(discrepancies),
            "matched": matched,
            "discrepancies": discrepancies,
            "status": status,
            "timestamp": shanghai_now_iso(),
        }
        logger.info(
            "✅ 目标对账: %d 一致, %d 偏差, status=%s",
            len(matched),
            len(discrepancies),
            status,
        )
        return result

    def _calculate_slippage(self, order_price: float, filled_price: float) -> float:
        """
        计算滑点

        滑点 = (成交价 - 订单价) / 订单价 × 100%

        Args:
            order_price: 订单价格
            filled_price: 成交价格

        Returns:
            float: 滑点（百分比）
        """
        if order_price <= 0:
            return 0.0

        slippage = (filled_price - order_price) / order_price * 100

        return round(slippage, 2)

    def _get_trades(self, trade_id: Optional[str] = None) -> List[Dict]:
        """
        获取成交记录

        Args:
            trade_id: 指定成交ID，如为 None 则返回所有

        Returns:
            List[Dict]: 成交记录列表
        """
        if trade_id:
            trade = self.trades.get(trade_id)
            return [trade] if trade else []

        return list(self.trades.values())

    def _export_trades(self, format: str = 'dataframe') -> object:
        """
        导出成交记录

        Args:
            format: 导出格式（dataframe / list）

        Returns:
            DataFrame 或 List
        """
        if format == 'dataframe':
            if not self.trades:
                return pd.DataFrame()
            return pd.DataFrame(list(self.trades.values()))

        elif format == 'list':
            return list(self.trades.values())

        else:
            logger.error(f"❌ 未知的导出格式: {format}")
            return None

    def _get_current_positions(self) -> Dict[str, int]:
        """获取当前持仓"""
        return self.current_positions.copy()

    def _export_positions(self, format: str = 'dataframe') -> object:
        """
        导出当前持仓

        Args:
            format: 导出格式（dataframe / dict）

        Returns:
            DataFrame 或 Dict
        """
        if format == 'dataframe':
            if not self.current_positions:
                return pd.DataFrame()

            data = [
                {'stock_code': code, 'volume': volume}
                for code, volume in self.current_positions.items()
            ]
            return pd.DataFrame(data)

        elif format == 'dict':
            return self.current_positions.copy()

        else:
            logger.error(f"❌ 未知的导出格式: {format}")
            return None
