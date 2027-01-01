"""M4：合成资金流校验合力因子 raw 公式。"""

from __future__ import annotations

import numpy as np
import pytest

from zstock.common.utils.common_utils import WAN_TO_YUAN
from zstock.factor_management.factors_force import ForceFactors
from test.zstock.factor_management.test.conftest import make_ohlcv

N = 30
A = "600000"
B = "600001"
SEC = "SW2测试"


def _flow_days(dates, main_nets, turnover=1_000_000.0, **extra):
    rows = []
    for d, m in zip(dates, main_nets):
        row = {
            "trade_date": d,
            "main_net": m,
            "turnover": turnover,
            "m_net": extra.get("m_net", 1.0),
            "s_net": extra.get("s_net", 1.0),
            "xl_net": extra.get("xl_net", 5.0),
            "xl_buy_amount": extra.get("xl_buy_amount", 30.0),
            "l_buy_amount": extra.get("l_buy_amount", 10.0),
            "xl_sell_amount": extra.get("xl_sell_amount", 10.0),
            "l_sell_amount": extra.get("l_sell_amount", 10.0),
        }
        rows.append(row)
    return rows


def _setup():
    ohlcv_a = make_ohlcv(N, close=10.0, volume=2e6, amount=5_000_000.0, turnover=10.0)
    ohlcv_b = make_ohlcv(N, close=10.0, volume=2e6, amount=5_000_000.0, turnover=2.0)
    dates = ohlcv_a["trade_date"].iloc[-5:].tolist()
    last = dates[-1]
    flow = {
        A: _flow_days(dates, [8.0, 9.0, 10.0, 10.0, 10.0]),
        B: _flow_days(dates, [-1.0, -1.0, -1.0, -1.0, -1.0], xl_net=0.0),
    }
    cands = [
        {"code": A, "sector_code": SEC, "dragon_score": 80.0},
        {"code": B, "sector_code": SEC, "dragon_score": 60.0},
    ]
    ohlcv = {A: ohlcv_a, B: ohlcv_b}
    return cands, flow, ohlcv, last


def test_fcoop1_is_main_net_yuan_over_turnover():
    cands, flow, ohlcv, last = _setup()
    raw = ForceFactors.apply_cooperative_force_raw(
        cands, stock_flow_recent=flow, stock_ohlcv=ohlcv, trade_date=last
    )
    by_code = {r["code"]: r for r in raw}
    expected = 10.0 * WAN_TO_YUAN / 1_000_000.0
    assert by_code[A]["fcoop1_main_net_ratio"] == pytest.approx(expected)
    assert by_code[B]["fcoop1_main_net_ratio"] == pytest.approx(-1.0 * WAN_TO_YUAN / 1_000_000.0)


def test_fcoop2_main_retail_ratio():
    cands, flow, ohlcv, last = _setup()
    raw = ForceFactors.apply_cooperative_force_raw(
        cands, stock_flow_recent=flow, stock_ohlcv=ohlcv, trade_date=last
    )
    by_code = {r["code"]: r for r in raw}
    main = 10.0 * WAN_TO_YUAN
    retail = (1.0 + 1.0) * WAN_TO_YUAN
    assert by_code[A]["fcoop2_main_retail_ratio"] == pytest.approx(main / (main + abs(retail)))
    main_b = -1.0 * WAN_TO_YUAN
    retail_b = (1.0 + 1.0) * WAN_TO_YUAN
    assert by_code[B]["fcoop2_main_retail_ratio"] == pytest.approx(
        main_b / (abs(main_b) + abs(retail_b))
    )


def test_fcoop3_sustained_days_count_positive_main_net():
    cands, flow, ohlcv, last = _setup()
    raw = ForceFactors.apply_cooperative_force_raw(
        cands, stock_flow_recent=flow, stock_ohlcv=ohlcv, trade_date=last
    )
    by_code = {r["code"]: r for r in raw}
    assert by_code[A]["fcoop3_sustained_days"] == pytest.approx(5.0)
    assert by_code[A]["fcoop3_sustained_days_5d"] == pytest.approx(5.0)
    assert by_code[B]["fcoop3_sustained_days"] == pytest.approx(0.0)


def test_fcoop3_nan_when_history_shorter_than_window():
    ohlcv = make_ohlcv(N, close=10.0, amount=5_000_000.0, turnover=10.0)
    last = ohlcv["trade_date"].iloc[-1]
    flow = {A: _flow_days([last], [10.0])}
    raw = ForceFactors.apply_cooperative_force_raw(
        [{"code": A, "sector_code": SEC}],
        stock_flow_recent=flow,
        stock_ohlcv={A: ohlcv},
        trade_date=last,
    )
    assert np.isnan(raw[0]["fcoop3_sustained_days_5d"])


def test_fcoop4_turnover_quality_breakpoints():
    cands, flow, ohlcv, last = _setup()
    raw = ForceFactors.apply_cooperative_force_raw(
        cands, stock_flow_recent=flow, stock_ohlcv=ohlcv, trade_date=last
    )
    by_code = {r["code"]: r for r in raw}
    assert by_code[A]["fcoop4_turnover_quality"] == pytest.approx(1.0)  # 10% 最优
    assert by_code[B]["fcoop4_turnover_quality"] == pytest.approx(0.1)  # 2% 冷盘


def test_fcoop5_acceleration_and_fcoop6_fcoop7_fcoop8():
    cands, flow, ohlcv, last = _setup()
    raw = ForceFactors.apply_cooperative_force_raw(
        cands, stock_flow_recent=flow, stock_ohlcv=ohlcv, trade_date=last
    )
    by_code = {r["code"]: r for r in raw}
    # 今日 10、昨日 10 万 → 加速度 0
    assert by_code[A]["fcoop5_main_flow_acceleration"] == pytest.approx(0.0)
    assert by_code[A]["fcoop6_main_force_aggression"] == pytest.approx(40.0 / 20.0)
    assert by_code[A]["fcoop7_super_large_net_ratio"] == pytest.approx(5.0 * WAN_TO_YUAN / 1_000_000.0)
    ratios = [(m * WAN_TO_YUAN) / 1_000_000.0 for m in [8.0, 9.0, 10.0, 10.0, 10.0]]
    slope = float(np.polyfit(np.arange(5, dtype=float), ratios, 1)[0])
    assert by_code[A]["fcoop8_main_flow_trend_5d"] == pytest.approx(float(np.clip(slope, -1.0, 1.0)))


def test_lhb_bonus_base_and_net_buy_ratio():
    """2026-12-09 数据源从 akshare 切到 stockdb 后，lhb 记录只剩汇总字段
    net_buy_ratio（原来的 inst_buy_ratio/top1_buy_ratio 依赖席位明细，新
    数据源没有，见 factors_force.py 里的切换说明）。"""
    cands, flow, ohlcv, last = _setup()
    lhb = {
        A: [
            {
                "trade_date": last,
                "net_buy_ratio": 0.40,
            }
        ]
    }
    raw = ForceFactors.apply_cooperative_force_raw(
        cands, stock_flow_recent=flow, stock_ohlcv=ohlcv, stock_lhb_recent=lhb, trade_date=last
    )
    by_code = {r["code"]: r for r in raw}
    assert by_code[A]["longhu_board_bonus"] == pytest.approx(5.0 + 15.0)
    assert by_code[B]["longhu_board_bonus"] == pytest.approx(0.0)


def test_lhb_bonus_base_only_when_net_buy_ratio_below_threshold():
    cands, flow, ohlcv, last = _setup()
    lhb = {A: [{"trade_date": last, "net_buy_ratio": 0.10}]}
    raw = ForceFactors.apply_cooperative_force_raw(
        cands, stock_flow_recent=flow, stock_ohlcv=ohlcv, stock_lhb_recent=lhb, trade_date=last
    )
    by_code = {r["code"]: r for r in raw}
    assert by_code[A]["longhu_board_bonus"] == pytest.approx(5.0)


def test_lhb_bonus_ignores_future_dated_records():
    """2026-12-14 新增：lhb_bonus 现在接收 trade_date 并做防御性截断，不再
    只按"日期最大的那条"当最新——晚于截面日的龙虎榜记录（未来函数）必须
    被排除，哪怕它恰好是传入列表里日期最大的一条。之前两条真实调用路径
    （回测/实盘）都在上游先做过这次截断，这条测试直接测 lhb_bonus 本身，
    验证它现在不再依赖"上游一定做对"这个假设。"""
    cands, flow, ohlcv, last = _setup()
    # 截面日 last 当天净买额占比不够高（不加分）；"未来"一天（last 之后）
    # 净买额占比很高（会触发加分）——如果函数错误地用到了这条未来记录，
    # 加分会算出 5.0+15.0；正确截断后应该只看到 last 当天的 5.0。
    future = "2099-01-01"
    lhb = {
        A: [
            {"trade_date": last, "net_buy_ratio": 0.10},
            {"trade_date": future, "net_buy_ratio": 0.90},
        ]
    }
    raw = ForceFactors.apply_cooperative_force_raw(
        cands, stock_flow_recent=flow, stock_ohlcv=ohlcv, stock_lhb_recent=lhb, trade_date=last
    )
    by_code = {r["code"]: r for r in raw}
    assert by_code[A]["longhu_board_bonus"] == pytest.approx(5.0)

    # 不传 trade_date（旧调用方式）时保持原行为不变：按日期最大的那条
    # （未来那条）当最新，这是向后兼容的保证，不是本次修复要改变的行为。
    bonus_legacy = ForceFactors.lhb_bonus(A, lhb)
    assert bonus_legacy == pytest.approx(5.0 + 15.0)

    # 显式传 trade_date 时才做截断。
    bonus_truncated = ForceFactors.lhb_bonus(A, lhb, trade_date=last)
    assert bonus_truncated == pytest.approx(5.0)


def test_lhb_bonus_ignores_records_before_window_start():
    """过期上榜不能继续加分。窗口起始日之前的记录即使仍在传入列表里，也必须丢掉。"""
    stale = {
        A: [{"trade_date": "2009-07-30", "net_buy_ratio": 0.90}]
    }
    assert ForceFactors.lhb_bonus(
        A, stale, trade_date="2010-01-04", window_start="2009-12-22"
    ) == pytest.approx(0.0)
    fresh = {
        A: [{"trade_date": "2009-12-22", "net_buy_ratio": 0.90}]
    }
    assert ForceFactors.lhb_bonus(
        A, fresh, trade_date="2010-01-04", window_start="2009-12-22"
    ) == pytest.approx(20.0)


def test_lhb_recent_window_start_uses_trading_days():
    from zstock.factor_management.factors_force import lhb_recent_window_start

    calendar = [
        "2009-12-21", "2009-12-22", "2009-12-23", "2009-12-24", "2009-12-25",
        "2009-12-28", "2009-12-29", "2009-12-30", "2009-12-31", "2010-01-04",
        "2010-01-05",
    ]
    assert lhb_recent_window_start(calendar, "2010-01-04", days=10) == "2009-12-21"
    assert lhb_recent_window_start(calendar, "2010-01-05", days=10) == "2009-12-22"






def test_fcoop6_uses_stockdb_main_totals_before_split_amounts():
    from zstock.common.utils.stockdb_utils import _local_flow_row

    row = _local_flow_row("600519", {"date": 20261225, "main_in": 3.0e8, "main_out": 1.5e8})
    assert (row["main_buy_amount"], row["main_sell_amount"]) == (30000.0, 15000.0)
    assert ForceFactors.fcoop6_main_force_aggression([row]) == 2.0
    old = {"xl_buy_amount": 30.0, "l_buy_amount": 0.0, "xl_sell_amount": 10.0, "l_sell_amount": 0.0}
    assert ForceFactors.fcoop6_main_force_aggression([old]) == 3.0
    both = {**old, "main_buy_amount": None, "main_sell_amount": None}
    assert ForceFactors.fcoop6_main_force_aggression([both]) == 3.0
