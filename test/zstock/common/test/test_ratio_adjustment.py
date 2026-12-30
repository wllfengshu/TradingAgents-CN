"""等比前复权：不用 stockdb 自带 qfq，按除权日自己折算。"""

from __future__ import annotations

import pandas as pd
import pytest

from zstock.common.utils import stockdb_utils as su
from zstock.common.utils.common_utils import is_limit_up, raw_price


def _bar(date, close, pct=None):
    return {"date": date, "open": close, "high": close, "low": close, "close": close,
            "volume": 100, "amount": 100 * close, "pre_close": 1.0, "pct_chg": pct}


BARS = [
    _bar(20260105, 10.0, 0.0),
    _bar(20260106, 11.0, 10.0),
    _bar(20260107, 5.5, 10.0),   # 10 转 10 + 派 1 元：参考价 5.0，实际涨 10%
    _bar(20260108, 5.5, 0.0),
]
EVENT = {"20260107": {"div": 1.0, "give": 0.0, "trans": 1.0}}


class _Sdk:
    class rd:  # noqa: N801
        calls = []

        @classmethod
        def get_data(cls, codes, start, end, fq, **_kw):
            cls.calls.append(fq)
            return {codes[0]: [b for b in BARS if int(start) <= b["date"] <= int(end)]}

        @staticmethod
        def get(_table, code):
            class _Q:
                def do(self):
                    return [[f"复权:{code}:{d}", v] for d, v in EVENT.items()]
            return _Q()


def test_adjusted_returns_match_official_pct_and_never_use_sdk_qfq():
    _Sdk.rd.calls.clear()
    frame = su.StockDbClient(sdk=_Sdk()).get_bars(["600000"], "2026-01-05", "2026-01-08")["600000"]
    assert set(_Sdk.rd.calls) == {"none"}
    returns = (frame["close"].pct_change() * 100).round(6).tolist()[1:]
    assert returns == pytest.approx([10.0, 10.0, 0.0])
    assert frame["close"].iloc[-1] == 5.5 and frame["adj_factor"].iloc[-1] == 1.0
    assert (frame["close"] / frame["adj_factor"]).tolist() == pytest.approx([10.0, 11.0, 5.5, 5.5])
    assert frame["pre_close"].iloc[2] == pytest.approx(frame["close"].iloc[1])


def test_partial_window_uses_latest_basis_and_reports_history_factor():
    client = su.StockDbClient(sdk=_Sdk())
    early = client.get_bars(["600000"], "2026-01-05", "2026-01-06")["600000"]
    assert early["adj_factor"].tolist() == pytest.approx([5.0 / 11.0] * 2)
    late = client.get_bars(["600000"], "2026-01-07", "2026-01-08")["600000"]
    assert late.attrs["factor_before"] == pytest.approx(5.0 / 11.0)
    assert client.get_bars(["600000"], "2026-01-08", "2026-01-08")["600000"].attrs["factor_before"] == 1.0


def test_fund_without_pct_uses_formula_and_rights_issue_uses_pct():
    split = [_bar(20260105, 2.0), _bar(20260106, 1.0)]
    assert su.ex_right_ratios(split, {"20260106": {"trans": 1.0}}) == [("2026-01-06", 0.5)]
    rights = [_bar(20260105, 10.0, 0.0), _bar(20260106, 9.0, -1.0)]
    ((day, ratio),) = su.ex_right_ratios(rights, {})
    assert day == "2026-01-06" and ratio == pytest.approx(9.0 / 0.99 / 10.0)


def test_small_dividend_and_unadjusted_official_pct():
    small = [_bar(20180523, 13.18, 0.0), _bar(20180524, 13.18, 0.304)]     # 只差 4 分，也要折算
    ((_, ratio),) = su.ex_right_ratios(small, {})
    assert ratio == pytest.approx(13.14 / 13.18, abs=1e-5)
    rounding = [_bar(20260105, 1512.0, 0.0), _bar(20260106, 1500.93, -0.73)]  # 两位小数的舍入误差
    assert su.ex_right_ratios(rounding, {}) == []
    missed = [_bar(20261125, 3.99, 0.0), _bar(20261126, 3.99, 0.0)]        # 官方涨跌幅漏扣分红
    ((_, ratio),) = su.ex_right_ratios(missed, {"20261126": {"div": 0.0596}})
    assert ratio == pytest.approx((3.99 - 0.0596) / 3.99)
    frame = pd.DataFrame({"trade_date": ["2026-11-25", "2026-11-26"], "close": [3.99, 3.99], "pct_chg": [0.0, 0.0]})
    out = su._apply_ratio_adjustment(frame, [("2026-11-26", ratio)], daily=True)
    assert out["pct_chg"].iloc[1] == pytest.approx(1.5165, abs=1e-3)


def test_future_or_suspended_ex_date():
    bars = [_bar(20260105, 2.0), _bar(20260109, 1.0)]
    assert su.ex_right_ratios(bars, {"20260107": {"trans": 1.0}}) == [("2026-01-09", 0.5)]
    assert su.ex_right_ratios(bars[:1], {"20260107": {"trans": 1.0}}) == []


def test_suspended_placeholder_rows_are_dropped():
    frame = pd.DataFrame({"open": [0.0, 5.0], "low": [0.0, 4.9], "close": [4.35, 5.0], "volume": [0.0, 100.0]})
    assert su._drop_suspended_placeholders(frame)["close"].tolist() == [5.0]
    assert su._drop_suspended_placeholders(frame.iloc[:1]).empty
    flat = pd.DataFrame({"open": [3.206, 0.821], "low": [3.206, 0.82], "close": [3.206, 0.836], "volume": [0.0, 100.0]})
    assert su._drop_suspended_placeholders(flat)["close"].tolist() == [0.836]
    assert len(su._drop_suspended_placeholders(flat, daily=False)) == 2
    assert len(su._drop_suspended_placeholders(flat.assign(volume=float("nan")))) == 2


def test_volume_over_uint32_is_restored_to_shares():
    frame = pd.DataFrame({
        "close": [1.2, 1.2, 1.2],
        "volume": [47216884.0, 4.0e9, 1000.0],       # 第一根溢出成手数；第三根量小，不动
        "amount": [4721688400 * 1.21, 4.0e9 * 1.2, 100000 * 1.2],
    })
    assert su._fix_volume_overflow(frame)["volume"].tolist() == [4721688400.0, 4.0e9, 1000.0]


def test_raw_price_restores_cent_exact_limit_check():
    factor = 0.83201
    pre, up = 10.01 * factor, 11.01 * factor
    assert is_limit_up("600000", raw_price(pre, factor), raw_price(up, factor), "2025-01-02")
    assert raw_price(5.0, None) == raw_price(5.0, float("nan")) == 5.0


@pytest.mark.asyncio
async def test_sync_rewrites_history_only_when_basis_changed(monkeypatch):
    from zstock.data_management.script import sync_ohlcv as so
    from zstock.data_management.stores import market_store

    async def _stored(_codes, _before):
        return {
            "600000": {"adj_factor": 1.0, "first_day": "2020-01-02"},
            "600001": {"adj_factor": 0.5, "first_day": "2020-01-02"},
            "600002": {"adj_factor": None, "first_day": "2020-01-02"},
        }

    loaded = []

    async def _write(df, codes, *_a, **_k):
        return len(df)

    scaled = []

    async def _scale(code, before, ratio):
        scaled.append((code, before, ratio))

    monkeypatch.setattr(market_store, "last_adj_factor_before", _stored)
    monkeypatch.setattr(market_store, "scale_ohlcv_history", _scale)
    monkeypatch.setattr(so, "_load_bars", lambda codes, s, e, **_k: loaded.append((codes[0], s)) or pd.DataFrame({"x": [1]}))
    monkeypatch.setattr(so, "_write_ohlcv_df", _write)
    n = await so._rewrite_rebased_history(
        {"600000": 0.5, "600001": 0.5, "600002": 0.5, "600003": 0.5}, "2026-01-05", "2026-01-08"
    )
    assert scaled == [("600000", "2026-01-05", 0.5)]      # 新口径：库内缩放
    assert n == 2 and loaded == [("600002", "2020-01-02")]  # 旧口径：整段重拉
