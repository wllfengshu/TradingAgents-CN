"""
QMT 工具模块。交易和实时行情走本机 HTTP 桥，不连接 miniQMT / XtQuantTrader。

桥约定（与 D:\\GJZQqmt\\1-脚本\\HTTP桥_API.py 一致）：
    POST http://127.0.0.1:18766/rpc
    Header: X-Token
    Body: {"id":1,"method":"...","params":{...}}

历史 K 线和资金流不在桥上，由 stockdb_utils 读取。
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Dict, List, Optional

from zstock.common.entity.account_entity import AccountInfo, Position
from zstock.common.utils.common_utils import normalize_code

logger = logging.getLogger(__name__)

_BRIDGE_SCRIPT = os.environ.get(
    "QMT_BRIDGE_SCRIPT", r"D:\GJZQqmt\1-脚本\HTTP桥_API.py"
)
# 桥在 QMT“模型交易”里的策略名，用来在引擎日志里认出它
_BRIDGE_STRATEGY = os.environ.get("QMT_BRIDGE_STRATEGY", "桥接")
_DEFAULT_HOST = os.environ.get("QMT_BRIDGE_HOST", "127.0.0.1")
_DEFAULT_PORT = int(os.environ.get("QMT_BRIDGE_PORT", "18766"))

# xtquant 常量：买 23 / 卖 24；最新价 5 / 限价 11。与桥的 price_type 表一致。
_STOCK_BUY = 23
_STOCK_SELL = 24
_LATEST_PRICE = 5
_FIX_PRICE = 11


def _read_bridge_setting(name: str) -> str:
    env = os.environ.get(f"QMT_BRIDGE_{name}")
    if env:
        return env
    try:
        with open(_BRIDGE_SCRIPT, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        return ""
    matched = re.search(rf"^{name}\s*=\s*['\"]([^'\"]+)['\"]", text, re.M)
    return matched.group(1) if matched else ""


def to_qmt_code(code: str) -> str:
    """6 位代码补成桥使用的 600000.SH / 159915.SZ。已带后缀的原样返回。"""
    raw = (code or "").strip().upper()
    if "." in raw:
        return raw
    c = normalize_code(raw)
    # 399xxx 深证指数 → .SZ（必须在 4/8/92 北交所判断之前，否则会被误标 .BJ）
    if c.startswith("399"):
        return c + ".SZ"
    # 北交所：4xxxxx / 8xxxxx / 92xxxx（92 须先于「9→SH」的 B 股规则）
    if c.startswith(("4", "8")) or c.startswith("92"):
        return c + ".BJ"
    if c.startswith(("5", "6", "9", "11", "204")):
        return c + ".SH"
    return c + ".SZ"


class QMTUtil:
    """通过 HTTP 桥访问国金 QMT。使用前调用 connect()。"""

    _instance = None
    _lock = None

    def __new__(cls, install_path: str = None, account_id: str = None, session_id: int = 9999):
        if cls._instance is None:
            import threading
            if cls._lock is None:
                cls._lock = threading.Lock()
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super(QMTUtil, cls).__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, install_path: str = None, account_id: str = None, session_id: int = 9999):
        if self._initialized:
            return
        self.install_path = install_path or r"D:\GJZQqmt\国金证券QMT交易端2"
        self.account_id = account_id or _read_bridge_setting("ACCOUNT_ID")
        self.session_id = session_id
        self.host = _DEFAULT_HOST
        self.port = _DEFAULT_PORT
        self.token = os.environ.get("QMT_BRIDGE_TOKEN") or _read_bridge_setting("TOKEN")
        self._connected = False
        self._rpc_id = 0
        self._initialized = True

    def connect(self) -> bool:
        """确认桥在监听。桥进程由 QMT 端内策略提供，这里只发 ping。"""
        if not self.token:
            logger.error("未找到桥 Token。设置环境变量 QMT_BRIDGE_TOKEN，或保留 HTTP桥_API.py")
            return False
        try:
            payload = self.rpc("ping")
        except Exception as e:
            logger.error("QMT 桥连接失败: %s", e)
            self._connected = False
            return False
        self._connected = True
        logger.info(
            "QMT 桥已连接: http://%s:%s account=%s ping=%s",
            self.host, self.port, self.account_id, payload,
        )
        return True

    def disconnect(self) -> None:
        self._connected = False
        logger.info("QMT 桥客户端已断开（不关闭端内桥）")

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.disconnect()
        return False

    def _require_connection(self) -> None:
        if not self._connected:
            raise RuntimeError("QMT 桥未连接，请先调用 connect()")

    def rpc(self, method: str, params: Optional[dict] = None, timeout: float = 8.0) -> object:
        """POST /rpc。成功返回 result；桥返回 ok=false 时抛出 RuntimeError。"""
        self._rpc_id += 1
        body = json.dumps(
            {"id": self._rpc_id, "method": method, "params": params or {}},
            ensure_ascii=False,
        ).encode("utf-8")
        url = f"http://{self.host}:{self.port}/rpc"
        request = urllib.request.Request(url, data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Token", self.token)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"QMT 桥 HTTP {e.code}: {detail}") from e
        if not isinstance(raw, dict) or not raw.get("ok"):
            message = raw.get("error") if isinstance(raw, dict) else raw
            raise RuntimeError(f"QMT 桥 {method} 失败: {message}")
        return raw.get("result")

    def live_mode(self) -> Optional[bool]:
        """桥策略在 QMT 里是不是实盘运行：True / False，读不到返回 None。

        QMT 的“模型交易”每次重启都会回到模拟信号模式，此时 passorder 照样返回 0，
        但委托不会送到柜台。桥查不到这个开关，只能读 QMT 当天的引擎日志。
        """
        from datetime import datetime

        path = os.path.join(
            self.install_path, "userdata", "log",
            f"XtClient_Formula_{datetime.now():%Y%m%d}.log",
        )
        mode: Optional[bool] = None
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    # requestID 为空的那行是策略刚启动时的初始状态
                    if "changeTradeType requestID:" in line and (
                        _BRIDGE_STRATEGY in line or "requestID:," in line
                    ):
                        mode = "bTrade:true" in line
        except OSError:
            return None
        return mode

    def get_account_info(self) -> AccountInfo:
        self._require_connection()
        asset = self.rpc("query_stock_asset", {"account_id": self.account_id})
        if not isinstance(asset, dict):
            logger.error("query_stock_asset 无数据，使用默认值")
            return AccountInfo(cash=0.0, total_value=0.0)
        return AccountInfo(
            cash=float(asset.get("cash") or 0.0),
            total_value=float(asset.get("total_asset") or asset.get("balance") or 0.0),
            frozen_cash=float(asset.get("frozen_cash") or 0.0),
        )

    def get_positions(self) -> List[Position]:
        self._require_connection()
        rows = self.rpc("query_stock_positions", {"account_id": self.account_id})
        if not isinstance(rows, list):
            raise RuntimeError("持仓查询没有返回列表，拒绝当成空仓")
        positions: List[Position] = []
        valid_codes: List[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            volume = int(float(row.get("volume") or 0))
            if volume <= 0:
                continue
            code = str(row.get("stock_code") or "")
            market_value = float(row.get("market_value") or 0.0)
            can_use = row.get("can_use_volume")
            try:
                can_use_n = int(float(can_use)) if can_use is not None else volume
            except (TypeError, ValueError):
                can_use_n = volume
            can_use_n = max(0, min(can_use_n, volume))
            positions.append(Position(
                code=code,
                name="",
                volume=volume,
                can_use_volume=can_use_n,
                cost_price=float(row.get("open_price") or 0.0),
                current_price=(market_value / volume) if volume else 0.0,
            ))
            valid_codes.append(code)

        # 用实时 tick 回填最新价，避免用市值/持仓量反推不准
        if valid_codes:
            quotes = self.get_realtime_quote(valid_codes)
            for pos in positions:
                tick = quotes.get(pos.code)
                if tick and tick.get("lastPrice", 0) > 0:
                    pos.current_price = tick["lastPrice"]

        logger.info("查询持仓: %d 只", len(positions))
        # 持仓明细必须落日志：早盘/盘中任务按当前持仓决定买卖，只有"共 N 只"
        # 的概要无法核对持仓对不对、成本/现价有没有取到。
        for pos in positions:
            logger.info(
                "  持仓 %s 总量=%d 可用=%d 成本=%.3f 现价=%.3f 市值=%.2f",
                pos.code, pos.volume, pos.can_use_volume,
                pos.cost_price, pos.current_price, pos.market_value,
            )
        return positions

    def get_realtime_quote(self, codes: List[str]) -> Dict[str, Dict]:
        """批量最新价 + 涨跌停价。

        2026-12-09 对着真实桥核实过：`ContextInfo.get_full_tick()` 返回的字段是
        `time, timetag, lastPrice, open, high, low, lastClose, amount, volume,
        pvolume, stockStatus, openInt, settlementPrice, lastSettlementPrice,
        askPrice, bidPrice, askVol, bidVol`——**没有 highLimit/lowLimit**，之前
        这里读 `tick.get("highLimit")` 永远是 0，等于"涨停不买/跌停不卖"这道
        安全阀在真实桥上从没生效过。改成用 `lastClose` + `limit_ratio(code)`
        自己按板块规则算（主板10%/ST 5%/科创板20%/创业板按生效日期10%或20%/
        北交所30%）。这里没有拿到个股名称，无法判断是否ST，统一按非ST算——
        真正是ST的股票，这里算出的涨跌停价会比真实值宽（10% vs 5%），
        最坏情况是我们自己按这个价提交的订单被交易所按真实涨跌停拒单，
        不会导致价格错误成交。
        若未来桥真的开始返回 highLimit/lowLimit（字段名对得上），优先用桥给的值。
        """
        from zstock.common.utils.common_utils import limit_price, limit_ratio

        self._require_connection()
        qmt_codes = [to_qmt_code(code) for code in codes]
        try:
            ticks = self.rpc("get_full_tick", {"codes": qmt_codes}) or {}
        except Exception as e:
            logger.error("获取实时行情失败: %s", e)
            return {}
        if not isinstance(ticks, dict):
            return {}
        result: Dict[str, Dict] = {}
        for original, qmt_code in zip(codes, qmt_codes):
            tick = ticks.get(qmt_code) or ticks.get(original) or {}
            if not isinstance(tick, dict):
                continue
            last = tick.get("lastPrice", tick.get("last_price", 0.0))

            raw_high = tick.get("highLimit") or tick.get("high_limit")
            raw_low = tick.get("lowLimit") or tick.get("low_limit")
            if raw_high and float(raw_high) > 0:
                high_limit = float(raw_high)
            else:
                try:
                    pre_close = float(tick.get("lastClose") or 0.0)
                except (TypeError, ValueError):
                    pre_close = 0.0
                ratio = limit_ratio(original)
                computed = limit_price(pre_close, ratio, up=True, code=original) if pre_close > 0 else float("nan")
                high_limit = computed if computed == computed else 0.0  # nan 兜底为 0
            if raw_low and float(raw_low) > 0:
                low_limit = float(raw_low)
            else:
                try:
                    pre_close = float(tick.get("lastClose") or 0.0)
                except (TypeError, ValueError):
                    pre_close = 0.0
                ratio = limit_ratio(original)
                computed = limit_price(pre_close, ratio, up=False, code=original) if pre_close > 0 else float("nan")
                low_limit = computed if computed == computed else 0.0

            try:
                open_px = float(tick.get("open") or 0.0)
            except (TypeError, ValueError):
                open_px = 0.0
            try:
                pre_close_out = float(tick.get("lastClose") or 0.0)
            except (TypeError, ValueError):
                pre_close_out = 0.0
            result[original] = {
                "lastPrice": float(last or 0.0),
                "open": open_px,
                "lastClose": pre_close_out,
                "highLimit": high_limit,
                "lowLimit": low_limit,
                # 优先给 epoch 毫秒（真实桥格式，_quote_date_is_stale 已支持解析），
                # 拿不到再退回 timetag 字符串。
                "time": tick.get("time") or tick.get("timetag") or "",
            }
        return result

    def query_orders(self, cancelable_only: bool = False) -> list:
        self._require_connection()
        return self.rpc(
            "query_stock_orders",
            {"account_id": self.account_id, "cancelable_only": cancelable_only},
        ) or []

    def query_trades(self) -> list:
        self._require_connection()
        return self.rpc("query_stock_trades", {"account_id": self.account_id}) or []

    def buy(
        self,
        code: str,
        amount: float,
        price: Optional[float] = None,
        remark: str = "AI量化买入",
        volume: Optional[int] = None,
    ) -> Optional[int]:
        self._require_connection()
        current_price = price
        if current_price is None:
            tick = self.get_realtime_quote([code]).get(code, {})
            current_price = float(tick.get("lastPrice") or 0.0)
            if current_price <= 0:
                logger.error("无法获取 %s 当前价格，取消买入", code)
                return None
        from zstock.common.utils.common_utils import buy_shares

        if volume is not None:
            volume = buy_shares(code, int(volume))
        else:
            volume = buy_shares(code, int(amount / current_price))
        if volume <= 0:
            logger.error("买入金额 %s 不足以购买 1 手 %s（价格=%s），跳过", amount, code, current_price)
            return None
        price_type = _FIX_PRICE if price is not None else _LATEST_PRICE
        order_price = price if price is not None else current_price
        return self._submit_order(code, _STOCK_BUY, volume, price_type, order_price, remark)

    def sell(
        self,
        code: str,
        price: Optional[float] = None,
        volume: Optional[int] = None,
        remark: str = "AI量化卖出",
    ) -> Optional[int]:
        self._require_connection()
        qmt_code = to_qmt_code(code)
        if volume is None:
            pos = next((p for p in self.get_positions() if p.code in (code, qmt_code)), None)
            if pos is None or pos.volume <= 0:
                logger.error("未持有 %s，跳过卖出", code)
                return None
            volume = pos.volume
        sell_price = price
        if sell_price is None:
            tick = self.get_realtime_quote([code]).get(code, {})
            sell_price = float(tick.get("lastPrice") or 0.0)
            if sell_price <= 0:
                logger.error("无法获取 %s 当前价格，取消卖出", code)
                return None
        price_type = _FIX_PRICE if price is not None else _LATEST_PRICE
        return self._submit_order(code, _STOCK_SELL, int(volume), price_type, sell_price, remark)

    def _submit_order(
        self,
        code: str,
        order_type: int,
        volume: int,
        price_type: int,
        price: float,
        remark: str,
    ) -> Optional[int]:
        try:
            result = self.rpc("order_stock", {
                "account_id": self.account_id,
                "stock_code": to_qmt_code(code),
                "order_type": order_type,
                "order_volume": int(volume),
                "price_type": price_type,
                "price": float(price),
                "strategy_name": "ai_quant",
                "order_remark": remark,
            })
        except Exception as e:
            logger.error("下单 %s 失败: %s", code, e)
            return None
        if not isinstance(result, dict):
            return None
        order_id = result.get("order_id")
        logger.info(
            "下单已入桥队列: %s x%s @ %.2f order_id=%s",
            code, volume, price, order_id,
        )
        try:
            return int(order_id)
        except (TypeError, ValueError):
            return None

    def cancel_order(self, xt_order_id: int) -> bool:
        self._require_connection()
        try:
            result = self.rpc("cancel_order_stock", {
                "account_id": self.account_id,
                "order_id": str(xt_order_id),
            })
            logger.info("撤单已入桥队列: order_id=%s result=%s", xt_order_id, result)
            return True
        except Exception as e:
            logger.error("撤单 %s 失败: %s", xt_order_id, e)
            return False

