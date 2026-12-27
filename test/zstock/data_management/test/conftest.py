"""数据层夹具：从 Mongo 导出的真实样本文件（399300 日线 / 个股 OHLCV / 股票信息 / 板块列表）。

2026-12-27 存储层迁到 PostgreSQL 后，原来内存模拟 Mongo 驱动游标的
``FakeCursor`` / ``FakeCollection`` / ``FakeMongoDB`` / ``FakeDatabaseService``
（含 ``bson.ObjectId`` 引用）已全部删除：现在测试用 ``test/store_fakes.py`` 里的
内存仓储（``FakeMarketStore`` / ``FakeOrderStore`` 等）按仓储函数层注入，不再
模拟驱动游标；G1 架构门禁（``test/architecture/test_storage_boundary.py``）也会
拦住任何测试再引入 ``bson`` / ``pymongo`` / ``motor``。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[4]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
FACTOR_HS300 = PROJECT_ROOT / "test" / "zstock" / "factor_management" / "test" / "fixtures" / "hs300_ohlcv.json"
STRATEGY_OHLCV = PROJECT_ROOT / "test" / "zstock" / "strategy_management" / "test" / "fixtures" / "ohlcv_bundle.json"


@pytest.fixture(scope="session")
def hs300_rows() -> List[Dict[str, Any]]:
    path = FIXTURES / "hs300_ohlcv.json"
    if not path.is_file():
        path = FACTOR_HS300
    if not path.is_file():
        pytest.skip("缺少 399300 日线夹具")
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    rows = []
    for r in payload.get("rows") or []:
        doc = dict(r)
        doc["code"] = "399300"
        doc["period"] = "D"
        rows.append(doc)
    return rows


@pytest.fixture(scope="session")
def stock_ohlcv_docs() -> List[Dict[str, Any]]:
    if not STRATEGY_OHLCV.is_file():
        pytest.skip("缺少个股 OHLCV 夹具")
    with open(STRATEGY_OHLCV, encoding="utf-8") as f:
        payload = json.load(f)
    docs = []
    for code, rows in (payload.get("by_code") or {}).items():
        for r in rows:
            doc = dict(r)
            doc["code"] = code
            doc["period"] = "D"
            docs.append(doc)
    return docs


@pytest.fixture(scope="session")
def stock_info_sample() -> Dict[str, Any]:
    path = FIXTURES / "stock_info_sample.json"
    if not path.is_file():
        pytest.skip("缺少 stock_info 样本")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="session")
def sector_list_sample() -> Dict[str, Any]:
    path = FIXTURES / "sector_list_sample.json"
    if not path.is_file():
        pytest.skip("缺少板块列表样本")
    with open(path, encoding="utf-8") as f:
        return json.load(f)
