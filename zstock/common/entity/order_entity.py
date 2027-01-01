import re
from datetime import datetime
from typing import Dict, List, Optional

from zstock.common.utils.common_utils import shanghai_now_iso

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COMPACT_DAY_RE = re.compile(r"(?:^|-)(\d{8})(?:-|$)")
_DASHED_DAY_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def _valid_day(text: str) -> Optional[str]:
    if not _DAY_RE.match(text or ""):
        return None
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return None
    return text


def trade_date_from_order_id(order_id: str) -> Optional[str]:
    """从订单号还原交易日。

    早盘单是 ``YYYYMMDD-代码-方向``，手动单是 ``MANUAL-YYYYMMDD-...``，
    盘中/午盘/尾盘单把日期写成 ``YYYY-MM-DD``。认不出时返回 None。
    """
    oid = str(order_id or "")
    dashed = _DASHED_DAY_RE.search(oid)
    if dashed:
        day = _valid_day(dashed.group(1))
        if day:
            return day
    compact = _COMPACT_DAY_RE.search(oid)
    if compact:
        raw = compact.group(1)
        return _valid_day(f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}")
    return None


def resolve_trade_date(order_id: str, payload: Optional[Dict] = None) -> Optional[str]:
    """订单交易日：已有字段优先，否则从订单号、再从创建时间还原。"""
    body = payload or {}
    existing = _valid_day(str(body.get("trade_date") or "")[:10])
    if existing:
        return existing
    from_id = trade_date_from_order_id(order_id or str(body.get("order_id") or ""))
    if from_id:
        return from_id
    created = _valid_day(str(body.get("created_at") or "")[:10])
    return created


class Order:
    """订单对象（父订单）。

    一个父订单对应影子账的一条记录（见 routers/orders.py 的 shadow_ref），
    但可以产生多笔委托、多笔成交：

      订单 Order  1 : N  委托 Commission
      委托 Commission  1 : N  成交 Fill

    委托台账内嵌在 ``commissions``（方案 B），成交台账内嵌在 ``fills``；
    顶层 ``xt_order_id`` / ``submitted_at`` / ``status`` / ``filled_volume``
    始终表示**最近一笔（活跃）委托**，保留给撤单、补发、按日守卫等既有链路，
    避免改动回报匹配以外的调用点。

    时间统一为上海时间 ISO（带 +08:00），见 common_utils.shanghai_now_iso。
    """

    def __init__(self, order_id: str, stock_code: str, direction: str,
                 volume: int, price_type: str = 'market', price: Optional[float] = None,
                 source: str = "", trade_date: Optional[str] = None):
        self.order_id = order_id
        self.stock_code = stock_code
        self.direction = direction
        self.volume = volume
        self.price_type = price_type
        self.price = price
        self.source = source  # 任务来源：morning_auction / intraday / noon / tail / deferred
        self.trade_date = trade_date
        self.status = 'created'
        self.filled_volume = 0
        self.filled_price = None
        self.fills: List[Dict] = []
        self.commissions: List[Dict] = []
        now_str = shanghai_now_iso()
        self.created_at = now_str
        self.updated_at = now_str

    def to_dict(self) -> Dict:
        # 总金额 = 数量 × 快照价；缺价时留 None（页面显示「—」，不伪造金额）。
        # 报单阶段若按集合竞价/涨跌停重定价，broker 会另行 $set price，
        # 这里记录的是订单生成那一刻的快照金额。
        amount = None
        if self.price is not None and self.volume:
            amount = round(float(self.volume) * float(self.price), 2)
        return {
            'order_id': self.order_id,
            'stock_code': self.stock_code,
            'direction': self.direction,
            'volume': self.volume,
            'price_type': self.price_type,
            'price': self.price,
            'amount': amount,
            'source': self.source,
            'trade_date': resolve_trade_date(
                self.order_id, {"trade_date": self.trade_date, "created_at": self.created_at}
            ),
            'status': self.status,
            'filled_volume': self.filled_volume,
            'filled_price': self.filled_price,
            'fills': self.fills,
            'commissions': self.commissions,
            'created_at': self.created_at,
            'updated_at': self.updated_at,
        }

    def __repr__(self) -> str:
        return f"Order({self.order_id}, {self.stock_code}, {self.direction}, {self.volume})"
