"""akshare_utils 离线：用真实 399300/个股夹具行喂 mock ak，不打外网。"""

from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from zstock.common.utils import akshare_utils as aku


@pytest.fixture(autouse=True)
def _reset_ak_cache(monkeypatch):
    monkeypatch.setattr(aku, "_ak", None)
    aku._spot_cache["data"] = None
    aku._spot_cache["ts"] = 0.0


def _hs300_as_ak_index(hs300_ohlcv: pd.DataFrame) -> pd.DataFrame:
    df = hs300_ohlcv.copy()
    df = df.rename(columns={"trade_date": "date"})
    if "amount" not in df.columns:
        df["amount"] = df.get("volume", 0)
    cols = [c for c in ("date", "open", "high", "low", "close", "volume", "amount") if c in df.columns]
    return df[cols]


def test_fetch_ohlcv_index_and_stock(hs300_ohlcv, stock_ohlcv_by_code, monkeypatch):
    idx = _hs300_as_ak_index(hs300_ohlcv)
    stock = stock_ohlcv_by_code["603201"].copy()
    stock_ak = stock.rename(columns={"trade_date": "date"})
    if "amount" not in stock_ak.columns:
        stock_ak["amount"] = stock_ak.get("volume", 0)
    stock_ak = stock_ak[
        [c for c in ("date", "open", "high", "low", "close", "volume", "amount") if c in stock_ak.columns]
    ]

    class FakeAk:
        # 新浪指数日线的函数名随 akshare 版本变化，fetch_index_daily 会先试
        # index_zh_daily_sina 再退回 stock_zh_index_daily（本机 1.18.94 只有后者）。
        def index_zh_daily_sina(self, symbol):
            assert "399300" in symbol
            return idx

        # 2026-12-11：akshare 1.20.46 起 stock_zh_a_daily 重命名为
        # stock_zh_a_hist_sina（多了一个 period 参数），fetch_ohlcv 已经
        # 跟着改名调用，这里的假 ak 也要用新名字，否则 AttributeError 会被
        # fetch_ohlcv 自己的 try/except 吞掉，返回空 DataFrame 让这条测试
        # 看起来像是"数据没取到"，而不是"假对象函数名过时"。
        def stock_zh_a_hist_sina(self, symbol, period, start_date, end_date, adjust):
            assert period == "daily"
            assert "603201" in symbol or "sh603201" == symbol
            return stock_ak

    monkeypatch.setattr(aku, "_get_ak", lambda: FakeAk())
    out_idx = aku.fetch_ohlcv("399300", "2024-01-02", "2024-01-16")
    assert not out_idx.empty
    assert (out_idx["code"] == "399300").all()
    assert "2024-01-02" in set(out_idx["trade_date"].astype(str))

    out_stk = aku.fetch_ohlcv("603201", "2024-01-02", "2024-01-16")
    assert not out_stk.empty
    assert (out_stk["code"] == "603201").all()

    # 000001 无前缀按股票路径（不是指数）
    class FakeAk2(FakeAk):
        def stock_zh_a_hist_sina(self, symbol, period, start_date, end_date, adjust):
            return stock_ak

        def index_zh_daily_sina(self, symbol):
            raise AssertionError("不应走指数接口")

    monkeypatch.setattr(aku, "_get_ak", lambda: FakeAk2())
    aku.fetch_ohlcv("000001", "2024-01-02", "2024-01-03")


def test_fetch_ohlcv_batch_and_empty(hs300_ohlcv, monkeypatch):
    assert aku.fetch_ohlcv_batch([], "2024-01-02", "2024-01-03").empty

    idx = _hs300_as_ak_index(hs300_ohlcv)

    class FakeAk:
        def stock_zh_a_spot_em(self):
            return pd.DataFrame({"代码": ["603201"], "名称": ["常润股份"]})

        def index_zh_daily_sina(self, symbol):
            return idx

        def stock_zh_a_hist_sina(self, symbol, period, start_date, end_date, adjust):
            return idx.rename(columns={"date": "date"})

    monkeypatch.setattr(aku, "_get_ak", lambda: FakeAk())
    batch = aku.fetch_ohlcv_batch(["399300", "603201"], "2024-01-02", "2024-01-10")
    assert not batch.empty
    assert set(batch["code"]) >= {"399300"}


def test_fetch_all_stocks_and_sector_helpers(monkeypatch, sector_list_sample=None):
    class FakeAk:
        def stock_info_a_code_name(self):
            return pd.DataFrame(
                [
                    {"code": "603201", "name": "常润股份"},
                    {"code": "000060", "name": "中金岭南"},
                    {"code": "", "name": "bad"},
                ]
            )

        def stock_board_concept_name_em(self):
            return pd.DataFrame(
                [{"板块名称": "贵金属", "板块代码": "BK1184"}]
            )

        def stock_board_industry_name_em(self):
            return pd.DataFrame(
                [{"板块名称": "汽车零部件", "板块代码": "BK0481"}]
            )

    monkeypatch.setattr(aku, "_get_ak", lambda: FakeAk())
    stocks = aku.fetch_all_stocks()
    codes = {s["code"] for s in stocks}
    assert "603201" in codes and "000060" in codes

    def _ok(func, *a, retries=2, delay=0, **k):
        return func(*a, **k)

    monkeypatch.setattr(aku, "_em_call", _ok)
    sectors = aku.fetch_sector_list("concept")
    assert sectors and sectors[0]["sector_type"] == "concept"
    assert aku._is_em_code("BK1184") is True
    assert aku._is_em_code("SW2出版") is False


def test_trade_status_single_and_batch(monkeypatch):
    spot = pd.DataFrame(
        [
            {
                "代码": "603201",
                "名称": "常润股份",
                "最新价": 12.0,
                "昨收": 10.0,
                "涨停价": 11.0,
                "跌停价": 9.0,
                "成交量": 1000,
                "成交额": 1e6,
            },
            {
                "代码": "000060",
                "名称": "*ST岭南",
                "最新价": 5.0,
                "昨收": 5.0,
                "涨停价": 0,
                "跌停价": 0,
                "成交量": 0,
                "成交额": 0,
            },
        ]
    )

    class FakeAk:
        def stock_individual_info_em(self, symbol):
            return pd.DataFrame(
                [
                    {"item": "股票简称", "value": "常润股份"},
                    {"item": "上市时间", "value": "2020-01-01"},
                ]
            )

        def stock_zh_a_spot_em(self):
            return spot

    monkeypatch.setattr(aku, "_get_ak", lambda: FakeAk())
    st = aku.fetch_trade_status("603201", "2024-01-02")
    assert st["code"] == "603201"
    # 与 batch 一致：最新价 >= 涨停价
    assert st["is_limit_up"] is True

    batch = aku.fetch_trade_status_batch(["603201", "000060"], "2024-01-02")
    assert batch["603201"]["is_limit_up"] is True
    assert batch["000060"]["is_st"] is True
    assert batch["000060"]["is_suspended"] is True


def test_fetch_index_daily_prefix_and_shape(hs300_ohlcv, monkeypatch):
    """fetch_index_daily：市场前缀推断（899→bj / 399→sz / 000→sh）与输出形状。

    新浪指数接口（index_zh_daily_sina / stock_zh_index_daily）返回列没有
    amount，输出也不应有 amount 列；899050（北证50）不在 is_index_code
    集合里，降级路径靠本函数直接取数。
    """
    df = hs300_ohlcv.copy().rename(columns={"trade_date": "date"})
    df = df[[c for c in ("date", "open", "high", "low", "close", "volume") if c in df.columns]]

    seen_symbols = []

    class FakeAk:
        def index_zh_daily_sina(self, symbol):
            seen_symbols.append(symbol)
            return df

    monkeypatch.setattr(aku, "_get_ak", lambda: FakeAk())

    out = aku.fetch_index_daily("899050", "2024-01-02", "2024-01-16")
    assert seen_symbols == ["bj899050"]
    assert not out.empty
    assert (out["code"] == "899050").all()
    assert "amount" not in out.columns
    assert "preClose" in out.columns
    # 日期过滤生效
    dates = set(out["trade_date"].astype(str))
    assert all("2024-01-02" <= d <= "2024-01-16" for d in dates)

    aku.fetch_index_daily("399300", "2024-01-02", "2024-01-16")
    aku.fetch_index_daily("SH000300", "2024-01-02", "2024-01-16")
    assert seen_symbols[-2:] == ["sz399300", "sh000300"]


def test_fetch_index_daily_legacy_func_name(hs300_ohlcv, monkeypatch):
    """只有旧名 stock_zh_index_daily 的 akshare（如 1.18.94）也要能取到指数。

    2026-12-15 指数降级整体失效就是写死新名 index_zh_daily_sina 导致的
    AttributeError——本机装的是 1.18.94，只有旧名。
    """
    df = hs300_ohlcv.copy().rename(columns={"trade_date": "date"})
    df = df[[c for c in ("date", "open", "high", "low", "close", "volume") if c in df.columns]]

    seen_symbols = []

    class LegacyAk:
        def stock_zh_index_daily(self, symbol):
            seen_symbols.append(symbol)
            return df

    monkeypatch.setattr(aku, "_get_ak", lambda: LegacyAk())
    out = aku.fetch_index_daily("399300", "2024-01-02", "2024-01-16")
    assert seen_symbols == ["sz399300"]
    assert not out.empty
    assert (out["code"] == "399300").all()


def test_fetch_index_daily_no_func_available(monkeypatch):
    """两个名字都不存在时返回空表而不是抛异常（降级失败由调用方按缺失处理）。"""

    class NoFuncAk:
        def stock_zh_a_spot_em(self):
            return pd.DataFrame()

    monkeypatch.setattr(aku, "_get_ak", lambda: NoFuncAk())
    assert aku.fetch_index_daily("399300", "2024-01-02", "2024-01-16").empty


def _index_rows(last_day: str, last_close: float):
    return pd.DataFrame(
        [
            {"date": "2024-01-15", "open": 10.0, "close": 10.5, "high": 10.8, "low": 9.9, "volume": 100000000},
            {"date": last_day, "open": 10.5, "close": last_close, "high": 11.0, "low": 10.4, "volume": 120000000},
        ]
    )


def test_fetch_index_daily_tx_fills_sina_lag(monkeypatch):
    """2026-12-16 事故：新浪当日滞后 → 腾讯源补齐最新交易日，volume ×100 对齐股口径。"""
    sina = _index_rows("2024-01-15", 10.5).iloc[:1].copy()
    # 腾讯接口的 amount 列其实是成交量（手），且多一个 T 日
    tx = pd.DataFrame(
        [
            {"date": "2024-01-15", "open": 10.0, "close": 10.5, "high": 10.8, "low": 9.9, "amount": 1000000.0},
            {"date": "2024-01-16", "open": 10.5, "close": 11.2, "high": 11.3, "low": 10.4, "amount": 1200000.0},
        ]
    )
    seen = []

    class FakeAk:
        def index_zh_daily_sina(self, symbol):
            seen.append(("sina", symbol))
            return sina

        def stock_zh_index_daily_tx(self, symbol, start_date, end_date):
            seen.append(("tx", symbol, start_date, end_date))
            return tx

    monkeypatch.setattr(aku, "_get_ak", lambda: FakeAk())
    out = aku.fetch_index_daily("399300", "2024-01-02", "2024-01-16")

    assert seen == [("sina", "sz399300"), ("tx", "sz399300", "20240102", "20240116")]
    assert set(out["trade_date"]) == {"2024-01-15", "2024-01-16"}
    assert "amount" not in out.columns  # 腾讯的 amount 是成交量，不能当成交额落库
    row = out[out["trade_date"] == "2024-01-16"].iloc[0]
    assert row["close"] == 11.2
    assert row["volume"] == 120000000  # 手 ×100 = 股
    assert row["preClose"] == 10.5  # 用新浪最后一日的 close 衔接
    # 新浪已有的日期不被腾讯覆盖（数值口径保持原样）
    old = out[out["trade_date"] == "2024-01-15"].iloc[0]
    assert old["volume"] == 100000000


def test_fetch_index_daily_tx_sole_source(monkeypatch):
    """新浪源完全不可用时，腾讯源单独兜底，不能因为主源失败就整体返回空。"""
    tx = pd.DataFrame(
        [
            {"date": "2024-01-15", "open": 10.0, "close": 10.5, "high": 10.8, "low": 9.9, "amount": 1000000.0},
            {"date": "2024-01-16", "open": 10.5, "close": 11.2, "high": 11.3, "low": 10.4, "amount": 1200000.0},
        ]
    )

    class FakeAk:
        def index_zh_daily_sina(self, symbol):
            raise RuntimeError("sina down")

        def stock_zh_index_daily_tx(self, symbol, start_date, end_date):
            return tx

    monkeypatch.setattr(aku, "_get_ak", lambda: FakeAk())
    out = aku.fetch_index_daily("399300", "2024-01-02", "2024-01-16")
    assert not out.empty
    assert set(out["trade_date"]) == {"2024-01-15", "2024-01-16"}
    assert out.iloc[-1]["preClose"] == 10.5
    assert out.iloc[-1]["volume"] == 120000000
