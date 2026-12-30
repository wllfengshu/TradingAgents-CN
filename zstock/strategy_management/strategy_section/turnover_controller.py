"""换手成本估算，以及"小额漂移不调仓"的判断。

国债、政金债、黄金按账务事实免佣，这是成本模型的固定规则（book_codes.FEE_FREE_CODES），不开放配置。
"""

from __future__ import annotations

import logging
from typing import Dict, Optional

import pandas as pd

from zstock.common.book_codes import FEE_FREE_CODES

logger = logging.getLogger(__name__)


def should_keep_positions(
    current: Dict[str, float],
    target: Dict[str, float],
    *,
    band: float,
    min_utilization: float,
) -> bool:
    """目标仓和当前仓差别足够小时返回 True（=今天不动）。

    风险腿（股票+行业 ETF）合计差、逐标的差都不超过 band，且没有标的要新进或清掉。
    灯色或波动档变化时调用方不会走到这里，必须调仓。
    """
    from zstock.strategy_management.market_book import needs_book_trade
    from zstock.strategy_management.sleeve_combine import is_risky

    risky_gap = sum(w for c, w in current.items() if is_risky(c)) - sum(
        w for c, w in target.items() if is_risky(c)
    )
    if abs(risky_gap) > band + 1e-12:
        return False
    return not needs_book_trade(
        current, target, band=band, min_utilization=min_utilization
    )



class TurnoverController:
    """换手成本估算。"""

    def __init__(
        self,
        fee_rate: float = 0.000085,
        stamp_tax: float = 0.0005,
        etf_fee_rate: Optional[float] = None,
        slippage_buy_bps: float = 0.0,
        slippage_low_vol_bps: float = 0.0,
    ):
        self.fee_rate = fee_rate  # 股票单边佣金（不含印花税）
        # 2026-12-12 新增：ETF 佣金率独立于股票——真实券商费率里两者本来就
        # 不一样（用户给的实际费率：股票万0.85、ETF万0.5），之前一直共用
        # 同一个 fee_rate 会系统性高估 ETF 这部分的换手成本。没有显式传入
        # 时落回 fee_rate，保持老调用方（没升级传参的脚本/单测）行为不变。
        self.etf_fee_rate = float(etf_fee_rate) if etf_fee_rate is not None else float(fee_rate)
        self.stamp_tax = float(stamp_tax)  # A 股卖出印花税（只加在卖出腿）
        self.slippage_buy_bps = float(slippage_buy_bps)  # 股票和行业 ETF，只在买入时收
        self.slippage_low_vol_bps = float(slippage_low_vol_bps)  # 国债和黄金，买卖各收一次
        logger.info(
            f"✅ TurnoverController 初始化完成: "
            f"fee={fee_rate} etf_fee={self.etf_fee_rate} stamp={self.stamp_tax} "
            f"slippage_buy_bps={self.slippage_buy_bps} "
            f"slippage_low_vol_bps={self.slippage_low_vol_bps}"
        )

    def _norm_code(self, code: object) -> str:
        s = str(code).replace(".0", "")
        return s.zfill(6) if s.isdigit() else s

    def is_fee_free(self, code: object) -> bool:
        """债/金免佣是账务事实（固定常量），策略配置不参与、也不可覆盖。"""
        return self._norm_code(code) in FEE_FREE_CODES


    def estimate_trading_costs(
        self,
        current_holdings: Optional[pd.DataFrame],
        new_holdings: pd.DataFrame,
        total_capital: float = 1e7,
    ) -> Dict:
        """估算换手成本。

        turnover = 0.5 * Σ|Δw|（单边换手口径）；
        佣金按标的分别计：国债/政金债/黄金（FEE_FREE_CODES 常量）佣金为 0，滑点照计；
        股票 = 买入权重 * fee_rate + 卖出权重 * (fee_rate + stamp_tax)；
        ETF（is_equity_etf）= 买入权重 * etf_fee_rate + 卖出权重 * etf_fee_rate
        （ETF 不收印花税，且 2026-12-12 起用独立于股票的 etf_fee_rate，不再
        共用同一个费率）。
        滑点（回测按次日开盘价成交，滑点只补实盘做不到开盘价的部分）：
        股票和行业 ETF 卖单走集合竞价、按开盘价成交，不收；买单多数要等卖出回款，
        9:30 后分批买，收 slippage_buy_bps。国债和黄金买卖各收 slippage_low_vol_bps。

        2026-12-12 新增 `sleeve_breakdown`：同一笔 merged 遍历里，按
        `sleeve_combine.sleeve_of` 把 turnover/cost_pct 再分到
        stock / industry_etf / low_vol_or_bond_or_gold 三类，供分腿记账
        用。只是把已经算出来的总量拆开看，不改变 turnover/cost_pct 这两个
        总量字段本身的计算方式或数值——旧调用方（忽略这个新键）行为不变。
        """
        cur = current_holdings if current_holdings is not None and not current_holdings.empty else pd.DataFrame(columns=['code', 'weight'])
        new = new_holdings if new_holdings is not None and not new_holdings.empty else pd.DataFrame(columns=['code', 'weight'])

        cur = cur.copy()
        new = new.copy()
        if not cur.empty:
            cur["code"] = cur["code"].map(self._norm_code)
        if not new.empty:
            new["code"] = new["code"].map(self._norm_code)

        merged = pd.merge(
            cur[['code', 'weight']].rename(columns={'weight': 'w_old'}),
            new[['code', 'weight']].rename(columns={'weight': 'w_new'}),
            on='code', how='outer',
        )
        merged = merged.infer_objects().fillna(0.0)
        delta = merged['w_new'] - merged['w_old']
        buy_w = float(delta.clip(lower=0.0).sum())
        sell_w = float((-delta).clip(lower=0.0).sum())
        turnover = 0.5 * float(delta.abs().sum())

        from zstock.common.utils.common_utils import is_equity_etf
        from zstock.strategy_management.sleeve_combine import sleeve_of

        cost_pct = 0.0
        charged_buy = 0.0
        charged_sell = 0.0
        sleeve_breakdown: Dict[str, Dict[str, float]] = {
            "stock": {"turnover": 0.0, "cost_pct": 0.0},
            "industry_etf": {"turnover": 0.0, "cost_pct": 0.0},
            "low_vol_or_bond_or_gold": {"turnover": 0.0, "cost_pct": 0.0},
        }
        for _, row in merged.iterrows():
            code = str(row["code"])
            change = float(row["w_new"] - row["w_old"])
            sleeve = sleeve_breakdown[sleeve_of(code)]
            sleeve["turnover"] += 0.5 * abs(change)
            fee_free = self.is_fee_free(code)
            # 2026-12-12：ETF 用自己的佣金率（etf_fee_rate），不再和股票共用
            # 同一个 fee_rate——两者买卖都不一样。印花税只有股票卖出才收，
            # ETF 不收。
            is_etf = is_equity_etf(code)
            buy_rate = self.etf_fee_rate if is_etf else self.fee_rate
            sell_rate = self.etf_fee_rate if is_etf else self.fee_rate + self.stamp_tax
            if fee_free:  # 只免佣金，滑点照计
                buy_rate = sell_rate = 0.0
            slip_bps = (
                self.slippage_low_vol_bps if fee_free
                else self.slippage_buy_bps if change > 0
                else 0.0
            )
            slip = abs(change) * slip_bps / 10000.0
            if change > 0:
                if not fee_free:
                    charged_buy += change
                c = change * buy_rate
                cost_pct += c
                sleeve["cost_pct"] += c
            elif change < 0:
                if not fee_free:
                    charged_sell += -change
                c = (-change) * sell_rate
                cost_pct += c
                sleeve["cost_pct"] += c
            if slip > 0:
                cost_pct += slip
                sleeve["cost_pct"] += slip
        return {
            'turnover': turnover,
            'cost_pct': cost_pct,
            'cost_amount': cost_pct * total_capital,
            'fee_rate': self.fee_rate,
            'etf_fee_rate': self.etf_fee_rate,
            'stamp_tax': self.stamp_tax,
            'slippage_buy_bps': self.slippage_buy_bps,
            'slippage_low_vol_bps': self.slippage_low_vol_bps,
            'buy_weight': buy_w,
            'sell_weight': sell_w,
            'charged_buy_weight': charged_buy,
            'charged_sell_weight': charged_sell,
            'sleeve_breakdown': sleeve_breakdown,
        }
