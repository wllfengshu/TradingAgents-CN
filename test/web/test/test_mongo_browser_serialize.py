"""mongo_browser._serialize：2026-12-11 实测触发——/api/mongo/query 查
zstock_ohlcv 时 500，根因是某些文档的 amplitude（振幅）字段是 NaN（停牌/零
成交量算不出来），Starlette 默认 JSONResponse 用 allow_nan=False 的严格
json.dumps，遇到 NaN/Inf 直接抛 ValueError。这是个通用的"浏览任意集合"接口，
NaN 可能出现在嵌套 dict/list 里，不能只处理顶层字段。
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone

from bson import ObjectId

from web.backend.routers.mongo_browser import _serialize


def test_top_level_nan_becomes_none():
    doc = {"code": "600000", "amplitude": float("nan"), "close": 10.5}
    out = _serialize(doc)
    assert out["amplitude"] is None
    assert out["close"] == 10.5
    # 必须真的能用严格模式 json.dumps(allow_nan=False) 序列化（这正是
    # Starlette JSONResponse 用的模式，之前这里就是在这一步炸的）。
    json.dumps(out, allow_nan=False)


def test_infinity_becomes_none():
    doc = {"ratio": float("inf"), "neg_ratio": float("-inf")}
    out = _serialize(doc)
    assert out["ratio"] is None
    assert out["neg_ratio"] is None
    json.dumps(out, allow_nan=False)


def test_nan_inside_nested_dict_and_list():
    doc = {
        "code": "600000",
        "detail": {"amplitude": float("nan"), "ok": True},
        "history": [{"amplitude": float("nan")}, {"amplitude": 1.2}],
    }
    out = _serialize(doc)
    assert out["detail"]["amplitude"] is None
    assert out["detail"]["ok"] is True
    assert out["history"][0]["amplitude"] is None
    assert out["history"][1]["amplitude"] == 1.2
    json.dumps(out, allow_nan=False)


def test_finite_floats_pass_through_unchanged():
    doc = {"close": 10.5, "volume": 0.0, "neg": -3.2}
    out = _serialize(doc)
    assert out["close"] == 10.5
    assert out["volume"] == 0.0
    assert out["neg"] == -3.2


def test_objectid_and_datetime_still_handled():
    oid = ObjectId()
    dt = datetime(2026, 12, 11, tzinfo=timezone.utc)
    out = _serialize({"_id": oid, "created_at": dt})
    assert out["_id"] == str(oid)
    assert out["id"] == str(oid)
    assert out["created_at"] == dt.isoformat()


def test_no_regression_without_any_nan():
    doc = {"code": "600000", "close": 10.5, "name": "浦发银行"}
    out = _serialize(doc)
    assert out["code"] == "600000"
    assert out["close"] == 10.5
    assert out["name"] == "浦发银行"
