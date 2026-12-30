"""日内风控决策内核（IntradayBook）——权威实现（web 层）。

日内逻辑全部在 web 层：zstock 只负责策略计算 / 影子账户持仓 / 单次下单执行，
不做任何日内风控。这里只做「决策」不下单：行情和委托由调用方传入，返回的
动作由调用方提交。盘中定时任务（intraday_0930.py）、全天会话编排
（web/backend/order_session.py）与三个回测脚本（intraday_sim /
intraday_backtest / intraday_grid）都复用这套类。

时刻（上海时间，每个交易日）：
  09:30 一次。调用方先跑策略，再把今天的目标代码交给 note_targets，并调 on_open。
  每 5 分钟。只做浮盈保护：成本价浮盈超过 profit_activate_pct 才开始跟踪当日峰值，
            之后从峰值回撤 profit_dd 就卖掉当前能卖的全部，锁定已经到手的利润。
  14:00（intraday 一拍触发 noon_resubmit）。未成交委托撤了以限价±0.2%重挂。
  14:50 一次。先撤销全部未成交。今天策略本来要买、盘中被风控卖掉的，再下一笔买回。

T+1 当天买入的份额卖不掉，也不记回补。T+0 当天买入的可以卖。
行业 ETF、国债、黄金按代码各有一行。表里没有的代码用股票默认值。
行内 `enabled`（默认 true）为 false 时代码完全跳过浮盈保护（2026-12-26 起国债
四只 511260/511010/511090/511520 置 enabled=false：国债是低波底仓，日内这点
小浮盈回撤卖出再买回只有来回成本，设计上不需要日内保护）。

2026-12-08 之前这里还有"持仓回撤"（比峰值跌 position_dd 就卖）和"日内回撤"
（比今天开盘跌 intraday_dd 就卖）两个无差别止损，用 intraday_backtest.py 实测
2025-01-02~2026-11-18 发现它们只会在震荡里反复触发日内进出、尾盘又买回来（买回
价平均比卖出价还贵），对最大回撤没有保护作用，净拖累两年收益约 9 个百分点，
所以整个删掉了，只保留这里的浮盈保护。

2026-12-08 当天还短暂删过"14:50 当天买回"这一段，理由是手续费拆分实验显示
"当天卖出、当天买回"的来回成本（买入+卖出手续费+印花税，约 0.35% 仓位价值）
吃掉了浮盈保护理论增量的 68%。但 2026-12-09 用 intraday_backtest.py 重新跑了
一次完整的两年回测对比才发现：删掉当天买回后，总收益从 10.53%（有当天买回）
掉到 4.03%（无当天买回），比什么都不做的基准 10.21% 还差 6pp 以上——A 股常见
"卖在高点后快速反弹"的行情下，不买回导致次日大概率错过反弹的损失，远大于当天
来回的手续费。于是把 14:50 买回这段加回来了，手续费拆分那个分析本身没错，
只是漏算了"隔夜不买回"这个决定本身的机会成本，不能只看手续费这一项。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, time as time_obj
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

# 日志前缀，便于在 trading_intraday 里 rg INTRADAY_PROFIT 做统计
_INTRADAY_PROFIT_LOG_TAG = "INTRADAY_PROFIT"

from zstock.common.utils.common_utils import normalize_code

# 2026-12-26（1.38.7）：浮盈保护参数属于 web 层日内风控，配置从 zstock 的
# strategy_params.json 迁到这里，zstock 策略配置不再含任何日内参数。
_RISK_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "intraday_risk.json"

_OPEN = time_obj(9, 30)
_LUNCH_START = time_obj(11, 30)
_LUNCH_END = time_obj(13, 0)
_RESUBMIT = time_obj(14, 0)
_CANCEL = time_obj(14, 50)
_CLOSE = time_obj(15, 0)


@dataclass
class RiskRow:
    name: str
    settle: str
    profit_activate_pct: float
    profit_dd: float
    limit_pct: float
    code: str = ""
    enabled: bool = True


@dataclass
class RiskTable:
    default: RiskRow
    codes: Dict[str, RiskRow]


def _as_enabled(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(value)


def _row_from(item: dict, code: str = "") -> RiskRow:
    return RiskRow(
        name=str(item.get("name") or code or "股票"),
        settle=str(item.get("settle") or "T1").upper(),
        profit_activate_pct=float(item["profit_activate_pct"]),
        profit_dd=float(item["profit_dd"]),
        limit_pct=float(item["limit_pct"]),
        code=normalize_code(code) if code else "",
        enabled=_as_enabled(item.get("enabled", True)),
    )


def protection_enabled() -> bool:
    """实盘盘中浮盈保护的总开关（intraday_risk.json 顶层 enabled，缺省为开）。

    2026-12-29 起关闭，原因见 JSON 里的 _comment_enabled。每次现读，改配置不用重启。
    回放和网格脚本不看这个开关，方便以后重新验证。
    """
    with open(_RISK_CONFIG_PATH, encoding="utf-8") as f:
        return _as_enabled(json.load(f).get("enabled", True))


def load_risk_table(params: Optional[dict] = None) -> RiskTable:
    """读取 web 层自己的浮盈保护表（web/backend/config/intraday_risk.json）。

    params 显式传入时用于测试注入：兼容直接传 {"default":..., "codes":...}，
    也兼容旧格式（整份含 "intraday_risk" 段的 dict）。
    """
    if params is None:
        with open(_RISK_CONFIG_PATH, "r", encoding="utf-8") as f:
            block = json.load(f) or {}
    else:
        block = (params or {}).get("intraday_risk") or params or {}
    default_raw = block.get("default")
    if not default_raw:
        raise KeyError("intraday_risk 缺少股票默认值 default")
    codes: Dict[str, RiskRow] = {}
    for item in block.get("codes") or []:
        code = normalize_code(str(item.get("code") or ""))
        if not code:
            raise KeyError("intraday_risk.codes 有一行没有代码")
        codes[code] = _row_from(item, code)
    return RiskTable(default=_row_from(default_raw), codes=codes)


def risk_row_for(code: str, table: RiskTable) -> RiskRow:
    return table.codes.get(normalize_code(str(code)), table.default)


def classify_profit_sell_scenario(
    peak_pnl_from_cost_pct: float,
    *,
    profit_activate_pct: float,
) -> str:
    """卖出路径归类（仅日志/统计，不影响下单）。"""
    activate = float(profit_activate_pct)
    margin = float(peak_pnl_from_cost_pct) - activate
    if margin <= 0.008:
        return "A_刚启动即回撤"
    if margin <= 0.03:
        return "B_小幅冲高后回撤"
    return "C_明显冲高后回撤"


def _pct_from_cost(price: float, cost: float) -> float:
    if cost <= 0:
        return 0.0
    return (float(price) - float(cost)) / float(cost)


def build_profit_log(
    code: str,
    lot: "_Lot",
    price: float,
    row: RiskRow,
    *,
    event: str,
    trade_date: str = "",
    slot: str = "",
    scenario: str = "",
    in_day_target: bool = False,
) -> Dict[str, Any]:
    cost = float(lot.cost or 0.0)
    px = float(price)
    peak = float(lot.profit_peak or 0.0) if lot.profit_on else 0.0
    pnl = _pct_from_cost(px, cost)
    peak_pnl = _pct_from_cost(peak, cost) if peak > 0 else 0.0
    dd = (peak - px) / peak if peak > 0 else 0.0
    return {
        "tag": _INTRADAY_PROFIT_LOG_TAG,
        "event": event,
        "trade_date": trade_date,
        "slot": slot,
        "code": normalize_code(code),
        "scenario": scenario,
        "cost": round(cost, 4),
        "price": round(px, 4),
        "profit_peak": round(peak, 4) if peak > 0 else None,
        "profit_on": bool(lot.profit_on),
        "pnl_from_cost_pct": round(pnl * 100.0, 4),
        "peak_pnl_from_cost_pct": round(peak_pnl * 100.0, 4),
        "drawdown_from_peak_pct": round(dd * 100.0, 4),
        "profit_activate_pct": round(float(row.profit_activate_pct) * 100.0, 4),
        "profit_dd_pct": round(float(row.profit_dd) * 100.0, 4),
        "in_day_target": bool(in_day_target),
    }


@dataclass
class _Lot:
    volume: int
    can_use: int
    cost: float
    profit_on: bool = False
    profit_peak: float = 0.0
    rebuy: int = 0


@dataclass
class IntradayBook:
    """纯决策。行情和委托由调用方传入，这里不下单。"""

    rows: RiskTable = field(default_factory=load_risk_table)
    lots: Dict[str, _Lot] = field(default_factory=dict)
    day_target: set = field(default_factory=set)
    _day: str = ""
    _resubmitted: bool = False
    _cancelled: bool = False
    _last_slot: Optional[datetime] = None

    def note_targets(self, codes: Iterable[str]) -> None:
        """09:30 策略要持有的代码。盘中卖掉这些，14:50 才买回。"""
        self.day_target = {normalize_code(str(c)) for c in codes if str(c).strip()}

    def sync(self, code: str, volume: int, can_use: int, cost: float) -> None:
        code = normalize_code(str(code))
        volume = int(volume)
        can_use = int(can_use)
        if volume <= 0:
            self.lots.pop(code, None)
            return
        lot = self.lots.get(code)
        if lot is None:
            self.lots[code] = _Lot(
                volume=volume,
                can_use=can_use,
                cost=float(cost),
            )
            return
        lot.volume = volume
        lot.can_use = can_use
        if cost > 0:
            lot.cost = float(cost)

    def on_open(self, prices: Dict[str, float], day: str) -> None:
        """09:30。清掉昨天的浮盈监听，今天重新从成本价判断要不要开始保护利润。"""
        self._day = day
        self._resubmitted = False
        self._cancelled = False
        self._last_slot = None
        for lot in self.lots.values():
            lot.profit_on = False
            lot.profit_peak = 0.0
            lot.rebuy = 0

    def tick(
        self,
        now: datetime,
        prices: Dict[str, float],
        open_orders: Optional[List[dict]] = None,
    ) -> List[dict]:
        """按时刻派发。09:30 的调仓不在这里，调用方先跑策略再 note_targets / on_open。"""
        open_orders = open_orders or []
        actions: List[dict] = []
        if self._session(now):
            actions.extend(self.on_prices(now, prices))
        t = now.time()
        if _RESUBMIT <= t < _CANCEL and not self._resubmitted:
            actions.extend(self.on_resubmit(open_orders, prices))
        if _CANCEL <= t < _CLOSE and not self._cancelled:
            actions.extend(self.on_cancel_and_rebuy(open_orders, prices))
        return actions

    def on_prices(self, now: datetime, prices: Dict[str, float]) -> List[dict]:
        """每 5 分钟。返回 sell 动作。午休和 09:30 之前不看。"""
        if not self._session(now) or self._slot(now) == self._last_slot:
            return []
        slot_dt = self._slot(now)
        self._last_slot = slot_dt
        slot_s = slot_dt.strftime("%Y-%m-%d %H:%M")
        trade_date = self._day or slot_dt.strftime("%Y-%m-%d")
        actions: List[dict] = []
        for code, lot in list(self.lots.items()):
            px = prices.get(code)
            if px is None or px <= 0 or lot.volume <= 0:
                continue
            px = float(px)
            row = risk_row_for(code, self.rows)
            if not row.enabled:
                continue
            was_on = lot.profit_on
            peak_before = float(lot.profit_peak or 0.0)
            reason = self._exit_reason(lot, px, row)
            if not was_on and lot.profit_on:
                plog = build_profit_log(
                    code,
                    lot,
                    px,
                    row,
                    event="arm",
                    trade_date=trade_date,
                    slot=slot_s,
                    in_day_target=normalize_code(code) in self.day_target,
                )
                logger.info("%s %s", _INTRADAY_PROFIT_LOG_TAG, plog)
            elif lot.profit_on and lot.profit_peak > peak_before + 1e-8:
                plog = build_profit_log(
                    code,
                    lot,
                    px,
                    row,
                    event="peak_update",
                    trade_date=trade_date,
                    slot=slot_s,
                    in_day_target=normalize_code(code) in self.day_target,
                )
                logger.debug("%s %s", _INTRADAY_PROFIT_LOG_TAG, plog)
            if reason is None:
                continue
            sell_vol = self._sellable(code, lot)
            if sell_vol <= 0:
                plog = build_profit_log(
                    code,
                    lot,
                    px,
                    row,
                    event="sell_skipped_t1",
                    trade_date=trade_date,
                    slot=slot_s,
                    in_day_target=normalize_code(code) in self.day_target,
                )
                logger.error("%s %s volume=0 can_use=%s", _INTRADAY_PROFIT_LOG_TAG, plog, lot.can_use)
                continue
            peak_pnl = _pct_from_cost(lot.profit_peak, lot.cost)
            scenario = classify_profit_sell_scenario(
                peak_pnl, profit_activate_pct=row.profit_activate_pct
            )
            plog = build_profit_log(
                code,
                lot,
                px,
                row,
                event="sell",
                trade_date=trade_date,
                slot=slot_s,
                scenario=scenario,
                in_day_target=normalize_code(code) in self.day_target,
            )
            logger.info("%s %s vol=%s", _INTRADAY_PROFIT_LOG_TAG, plog, sell_vol)
            actions.append(
                {
                    "action": "sell",
                    "code": code,
                    "volume": sell_vol,
                    "price": px,
                    "reason": reason,
                    "profit_log": plog,
                }
            )
            if code in self.day_target:
                lot.rebuy += sell_vol
            lot.can_use = max(0, lot.can_use - sell_vol)
            lot.volume = max(0, lot.volume - sell_vol)
            if lot.volume <= 0:
                lot.profit_on = False
        return actions

    def on_resubmit(self, orders: List[dict], prices: Dict[str, float]) -> List[dict]:
        """14:00。未成交单撤掉，按最新价再挂**剩余未成交的数量**。

        2026-12-14 修复两处真实bug（第三方代码审查报告claim 3，已核实）：
        1. 之前这里用 `order.get("volume")`——这是委托的原始总量，不是剩余
           未成交量。一笔部分成交（status="partial"）的单子，比如原始委托
           1000股、已成交600股，之前会按1000股重挂，等于给已经成交的600股
           又多挂了一遍，造成超买/超卖。现在改用 `volume - filled_volume`
           算出真正还没成交的部分，缺 `filled_volume` 字段时按0处理（向后
           兼容旧调用方，不会比之前更差）。剩余量 <=0（已经全部成交，只是
           券商状态还没被轮询更新成filled）时跳过，不生成任何动作。
        2. 之前cancel和resubmit是两个独立动作，撤单会不会真的成功完全不
           检查，resubmit照样无条件跟着发出去——真实QMT的撤单是异步且可能
           失败的（涨跌停锁死、已成交后剩余部分不可撤），撤单失败时旧单
           还在场内有效，resubmit又挂了一笔新的，两笔委托同时有效，等于
           超发。现在把cancel和resubmit合并成一个原子动作
           `cancel_then_resubmit`，调用方（web/backend/order_session.py::
           _dispatch_intraday）必须先等撤单结果，撤单失败就不再提交 resubmit
           那一腿。
        """
        if self._resubmitted:
            return []
        self._resubmitted = True
        actions: List[dict] = []
        for order in orders:
            code = normalize_code(str(order.get("code") or ""))
            px = prices.get(code)
            if not code or px is None or px <= 0:
                continue
            try:
                volume = int(order.get("volume") or 0)
            except (TypeError, ValueError):
                volume = 0
            try:
                filled = int(order.get("filled_volume") or 0)
            except (TypeError, ValueError):
                filled = 0
            remaining = volume - filled
            if remaining <= 0:
                continue
            actions.append(
                {
                    "action": "cancel_then_resubmit",
                    "code": code,
                    "order_id": order.get("order_id"),
                    "side": order.get("side"),
                    "volume": remaining,
                    "price": float(px),
                }
            )
        return actions

    def on_cancel_and_rebuy(self, orders: List[dict], prices: Dict[str, float]) -> List[dict]:
        """14:50。先撤光未成交，再把今天策略要的、盘中卖掉的买回来。"""
        if self._cancelled:
            return []
        self._cancelled = True
        actions: List[dict] = []
        for order in orders:
            actions.append(
                {
                    "action": "cancel",
                    "code": normalize_code(str(order.get("code") or "")),
                    "order_id": order.get("order_id"),
                }
            )
        for code, lot in self.lots.items():
            if lot.rebuy <= 0 or code not in self.day_target:
                continue
            px = prices.get(code)
            if px is None or px <= 0:
                continue
            actions.append(
                {
                    "action": "buy",
                    "code": code,
                    "volume": int(lot.rebuy),
                    "price": float(px),
                    "reason": "尾盘买回",
                }
            )
            lot.rebuy = 0
        return actions

    def _exit_reason(self, lot: _Lot, price: float, row: RiskRow) -> Optional[str]:
        """只做浮盈保护：成本价浮盈超过 profit_activate_pct 才开始跟踪当日峰值，
        之后从峰值回撤 profit_dd 就卖，锁定已经到手的利润。

        2026-12-08 之前这里还有"持仓回撤"（比峰值跌 position_dd 就卖）和
        "日内回撤"（比今天开盘跌 intraday_dd 就卖）两个无差别止损。用
        intraday_backtest.py 跑过 2025-01-02~2026-11-18 的 A/B：开着这两个的
        收益比关掉少 9 个百分点，最大回撤几乎没变（没防住真正的大跌），查成交发现
        它们在震荡里反复触发、尾盘又买回来，买回价平均比卖出价还贵，纯粹是来回
        交手续费，没有保护作用，所以整个删掉，只留这里的浮盈保护。
        """
        if not getattr(row, "enabled", True):
            return None
        if lot.cost <= 0 or lot.volume <= 0:
            return None
        pnl_pct = (price - lot.cost) / lot.cost
        if not lot.profit_on:
            if pnl_pct >= row.profit_activate_pct:
                lot.profit_on = True
                lot.profit_peak = price
            return None
        lot.profit_peak = max(lot.profit_peak, price)
        if lot.profit_peak > 0 and (lot.profit_peak - price) / lot.profit_peak >= row.profit_dd:
            return "盈利回撤"
        return None

    def _sellable(self, code: str, lot: _Lot) -> int:
        row = risk_row_for(code, self.rows)
        if row.settle == "T0":
            return lot.volume
        return max(0, min(lot.can_use, lot.volume))

    @staticmethod
    def _session(now: datetime) -> bool:
        t = now.time()
        if _OPEN <= t < _LUNCH_START:
            return True
        return _LUNCH_END <= t < _CLOSE

    @staticmethod
    def _slot(now: datetime) -> datetime:
        minute = (now.minute // 5) * 5
        return now.replace(minute=minute, second=0, microsecond=0)
