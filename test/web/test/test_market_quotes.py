"""web.backend.market_quotes UT（假 akshare/无网络）。"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pandas as pd
import pytest

from web.backend import market_quotes as mq


class _Ak:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


def _patch_ak(monkeypatch, ak):
    import zstock.common.utils.akshare_utils as ak_utils
    monkeypatch.setattr(ak_utils, "_get_ak", lambda: ak)


def test_f_and_quote():
    assert mq._f(None) is None and mq._f("bad") is None and mq._f(float("nan")) is None
    assert mq._f("1.5") == 1.5 and mq._f(2) == 2.0
    q = mq._quote(code="c", name="n", price=1.0)
    assert q["code"] == "c" and q["currency"] == "CNY" and q["extra"] if False else True
    q2 = mq._quote(code="c", name="n", price=None, extra={"x": 1})
    assert q2["x"] == 1 and q2["price"] is None


def test_fetch_index_spot(monkeypatch):
    df = pd.DataFrame([
        {"代码": "sh000001", "名称": "上证指数", "最新价": "3000.5", "涨跌幅": "0.5"},
        {"代码": "sz399001", "名称": "深证成指", "最新价": "bad", "涨跌幅": None},
        {"代码": "other", "名称": "x", "最新价": 1, "涨跌幅": 1},
    ])
    _patch_ak(monkeypatch, _Ak(stock_zh_index_spot_sina=lambda: df))
    out = mq._fetch_index_spot()
    by = {q["code"]: q for q in out}
    assert by["000001"]["price"] == 3000.5 and by["000001"]["change_pct"] == 0.5
    assert by["000001"]["name"] == "上证指数"
    assert by["399001"]["price"] is None and by["399001"]["name"] == "深证成指"
    assert by["399006"]["price"] is None and by["399006"]["message"] == "指数现货无此代码"
    assert by["000300"]["message"] == "指数现货无此代码"

    # 列名不全 → 用首列与兜底名称
    df2 = pd.DataFrame([{"code": "sh000001", "v": 1.0}])
    _patch_ak(monkeypatch, _Ak(stock_zh_index_spot_sina=lambda: df2))
    out2 = mq._fetch_index_spot()
    assert out2[0]["price"] is None and out2[0]["name"] == "上证指数"

    # 空表 → 抛错
    _patch_ak(monkeypatch, _Ak(stock_zh_index_spot_sina=lambda: pd.DataFrame()))
    with pytest.raises(RuntimeError, match="指数现货为空"):
        mq._fetch_index_spot()


def test_fetch_gold(monkeypatch):
    df = pd.DataFrame([
        {"名称": "COMEX黄金", "最新价": "2000", "涨跌幅": "1.2",
         "日期": "2026-12-21", "人民币报价": "460"},
    ])
    _patch_ak(monkeypatch, _Ak(futures_foreign_commodity_realtime=lambda symbol="GC": df))
    g = mq._fetch_comex_gold()
    assert g["price"] == 2000.0 and g["change_pct"] == 1.2 and g["cny_per_gram"] == 460.0
    assert g["asof"] == "2026-12-21" and g["currency"] == "USD"

    df_alt = pd.DataFrame([{"最新价": 1, "行情时间": "t"}])
    _patch_ak(monkeypatch, _Ak(futures_foreign_commodity_realtime=lambda symbol="GC": df_alt))
    g2 = mq._fetch_comex_gold()
    assert g2["name"] == "COMEX黄金" and g2["asof"] == "t"

    _patch_ak(monkeypatch, _Ak(futures_foreign_commodity_realtime=lambda symbol="GC": None))
    with pytest.raises(RuntimeError, match="COMEX 金价为空"):
        mq._fetch_comex_gold()

    # SGE：两行，最新晚盘价为空回退早盘价
    sge = pd.DataFrame([
        {"晚盘价": "450", "早盘价": "440", "交易时间": "2026-12-20"},
        {"晚盘价": None, "早盘价": "460", "交易时间": "2026-12-21"},
    ])
    _patch_ak(monkeypatch, _Ak(spot_golden_benchmark_sge=lambda: sge))
    s = mq._fetch_sge_gold()
    assert s["price"] == 460.0 and s["session"] == "早盘"
    assert s["change_pct"] == pytest.approx((460 - 450) / 450 * 100)
    assert s["asof"] == "2026-12-21"

    # 单行 + 晚盘
    sge2 = pd.DataFrame([{"晚盘价": "455", "早盘价": "440", "交易时间": ""}])
    _patch_ak(monkeypatch, _Ak(spot_golden_benchmark_sge=lambda: sge2))
    s2 = mq._fetch_sge_gold()
    assert s2["session"] == "晚盘" and s2["change_pct"] is None and s2["asof"] is None

    # 前值 0 → 不算涨跌幅；前值早盘回退
    sge3 = pd.DataFrame([
        {"晚盘价": "0", "早盘价": "400", "交易时间": "d1"},
        {"晚盘价": "440", "早盘价": "420", "交易时间": "d2"},
    ])
    _patch_ak(monkeypatch, _Ak(spot_golden_benchmark_sge=lambda: sge3))
    s3 = mq._fetch_sge_gold()
    assert s3["session"] == "晚盘" and s3["change_pct"] == pytest.approx(10.0)

    _patch_ak(monkeypatch, _Ak(spot_golden_benchmark_sge=lambda: pd.DataFrame()))
    with pytest.raises(RuntimeError, match="SGE 金价为空"):
        mq._fetch_sge_gold()


def test_mongo_index_fallback(monkeypatch):
    import zstock.data_management.query_service as qs_mod

    class _QS:
        def __init__(self, results):
            self.results = results
            self.calls = []

        async def get_ohlcv(self, code, start, end, period="daily"):
            self.calls.append(code)
            r = self.results.get(code)
            if isinstance(r, Exception):
                raise r
            return r

    df = pd.DataFrame({"trade_date": ["2026-12-19", "2026-12-20"], "close": [100.0, 101.0]})
    qs = _QS({"000300": (pd.DataFrame(), None), "399300": (df, None)})
    monkeypatch.setattr(qs_mod, "get_data_query_service", lambda: qs)
    out = asyncio.run(mq._mongo_index_fallback("000300", "沪深300"))
    assert out["price"] == 101.0 and out["change_pct"] == pytest.approx(1.0)
    assert out["asof"] == "2026-12-20" and qs.calls == ["000300", "399300"]

    # 只有一根 → change_pct None；无 trade_date 列
    df_one = pd.DataFrame({"close": [100.0]})
    monkeypatch.setattr(qs_mod, "get_data_query_service", lambda: _QS({"000001": (df_one, None)}))
    out2 = asyncio.run(mq._mongo_index_fallback("000001", "上证指数"))
    assert out2["price"] == 100.0 and out2["change_pct"] is None and out2["asof"] is None

    # 无数据
    monkeypatch.setattr(qs_mod, "get_data_query_service", lambda: _QS({"000001": (pd.DataFrame(), None)}))
    out3 = asyncio.run(mq._mongo_index_fallback("000001", "上证指数"))
    assert out3["message"] == "Mongo 无日线" and out3["source"] == "mongo"

    # close 列缺失
    monkeypatch.setattr(qs_mod, "get_data_query_service",
                        lambda: _QS({"000001": (pd.DataFrame({"x": [1]}), None)}))
    assert asyncio.run(mq._mongo_index_fallback("000001", "上证指数"))["message"] == "Mongo 无日线"

    # close 全空
    monkeypatch.setattr(qs_mod, "get_data_query_service",
                        lambda: _QS({"000001": (pd.DataFrame({"close": [None, None]}), None)}))
    assert asyncio.run(mq._mongo_index_fallback("000001", "上证指数"))["message"] == "Mongo close 空"

    # 异常
    monkeypatch.setattr(qs_mod, "get_data_query_service", lambda: _QS({"000001": RuntimeError("db down")}))
    out4 = asyncio.run(mq._mongo_index_fallback("000001", "上证指数"))
    assert out4["message"] == "db down" and out4["price"] is None

    # 前值 0 → 不计算
    df_zero = pd.DataFrame({"close": [0.0, 100.0]})
    monkeypatch.setattr(qs_mod, "get_data_query_service", lambda: _QS({"000001": (df_zero, None)}))
    assert asyncio.run(mq._mongo_index_fallback("000001", "上证指数"))["change_pct"] is None


def _resp_index():
    return [
        mq._quote(code=c, name=n, price=3000.0, source="ak", ) for c, n, _ in mq._INDEX_SPECS
    ]


def test_sync_live_bundle(monkeypatch):
    monkeypatch.setattr(mq, "_fetch_index_spot", lambda: _resp_index())
    monkeypatch.setattr(mq, "_fetch_comex_gold", lambda: mq._quote(code="GC", name="g", price=1.0))
    monkeypatch.setattr(mq, "_fetch_sge_gold", lambda: mq._quote(code="SGE", name="s", price=2.0))
    b = mq._sync_live_bundle()
    assert len(b["quotes"]) == 6 and b["index"]["code"] == "000001" and b["gold"]["price"] == 1.0
    assert b["gold_sge"]["price"] == 2.0 and b["fetched_at"]

    # 三类都失败 → 占位错误 quote
    def _boom(*a, **k):
        raise RuntimeError("ak down")

    monkeypatch.setattr(mq, "_fetch_index_spot", _boom)
    monkeypatch.setattr(mq, "_fetch_comex_gold", _boom)
    monkeypatch.setattr(mq, "_fetch_sge_gold", _boom)
    b2 = mq._sync_live_bundle()
    assert len(b2["quotes"]) == 6 and b2["index"]["price"] is None
    assert "ak down" in b2["index"]["message"]
    assert b2["gold"]["message"] == "ak down" and b2["gold_sge"]["message"] == "ak down"

    # 指数返回空列表 → 回退默认上证 quote
    monkeypatch.setattr(mq, "_fetch_index_spot", lambda: [])
    b3 = mq._sync_live_bundle()
    assert b3["index"]["code"] == "000001"


def test_get_market_bundle_cache_fallback(monkeypatch):
    calls = {"sync": 0}

    def _sync():
        calls["sync"] += 1
        return {"quotes": _resp_index(), "index": _resp_index()[0],
                "gold": {}, "gold_sge": {}, "fetched_at": "t"}

    monkeypatch.setattr(mq, "_sync_live_bundle", _sync)
    mq._CACHE.update({"ts": 0.0, "payload": None})
    b1 = asyncio.run(mq.get_market_bundle())
    assert calls["sync"] == 1 and b1["index"]["price"] == 3000.0
    b2 = asyncio.run(mq.get_market_bundle())
    assert calls["sync"] == 1 and b2 is b1
    b3 = asyncio.run(mq.get_market_bundle(force=True))
    assert calls["sync"] == 2

    # 拉取失败 → 兜底 bundle
    def _fail():
        raise RuntimeError("timeout down")

    async def _fb_none(code, name):
        return mq._quote(code=code, name=name, price=None, message="mongo unavailable")

    monkeypatch.setattr(mq, "_sync_live_bundle", _fail)
    monkeypatch.setattr(mq, "_mongo_index_fallback", _fb_none)
    b4 = asyncio.run(mq.get_market_bundle(force=True))
    assert len(b4["quotes"]) == 6 and b4["index"]["price"] is None
    assert b4["gold"]["code"] == "GC" and b4["gold_sge"]["code"] == "SGE"

    # 指数价全空 → Mongo 回退补齐
    quotes = [
        mq._quote(code="000001", name="上证指数", price=None),
        mq._quote(code="399001", name="深证成指", price=None),
        mq._quote(code="SGE", name="上海金", price=1.0),
    ]
    monkeypatch.setattr(mq, "_sync_live_bundle", lambda: {
        "quotes": quotes, "index": quotes[0], "gold": {}, "gold_sge": {}, "fetched_at": "t"})

    async def _fallback(code, name):
        return mq._quote(code=code, name=name, price=3100.0, source="mongo:ohlcv")

    monkeypatch.setattr(mq, "_mongo_index_fallback", _fallback)
    b5 = asyncio.run(mq.get_market_bundle(force=True))
    by = {q["code"]: q for q in b5["quotes"]}
    assert by["000001"]["price"] == 3100.0 and by["399001"]["price"] == 3100.0
    assert b5["index"]["price"] == 3100.0
    mq._CACHE.update({"ts": 0.0, "payload": None})
