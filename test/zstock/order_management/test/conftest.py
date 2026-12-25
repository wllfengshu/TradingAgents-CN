"""订单层夹具：目标持仓与价格来自策略层导出的真实截面 / OHLCV。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[4]
FIXTURES_DIR = PROJECT_ROOT / "test" / "zstock" / "strategy_management" / "test" / "fixtures"
SIGNAL_FIXTURE = FIXTURES_DIR / "score_signals_bundle.json"
OHLCV_FIXTURE = FIXTURES_DIR / "ohlcv_bundle.json"
PARAMS_PATH = PROJECT_ROOT / "zstock" / "common" / "config" / "strategy_params.json"


@pytest.fixture(scope="session")
def strategy_params() -> Dict[str, Any]:
    with open(PARAMS_PATH, encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="session")
def jan_signals() -> pd.DataFrame:
    if not SIGNAL_FIXTURE.is_file():
        pytest.skip("缺少策略层真实截面夹具")
    with open(SIGNAL_FIXTURE, encoding="utf-8") as f:
        bundle = json.load(f)
    recs = (bundle.get("days") or {}).get("2024-01-02", {}).get("records") or []
    df = pd.DataFrame(recs)
    if df.empty:
        pytest.skip("2024-01-02 截面为空")
    return df


@pytest.fixture(scope="session")
def ohlcv_by_code() -> Dict[str, pd.DataFrame]:
    if not OHLCV_FIXTURE.is_file():
        pytest.skip("缺少策略层 OHLCV 夹具")
    with open(OHLCV_FIXTURE, encoding="utf-8") as f:
        payload = json.load(f)
    return {code: pd.DataFrame(rows) for code, rows in (payload.get("by_code") or {}).items()}


@pytest.fixture(scope="session")
def real_price_map(jan_signals, ohlcv_by_code) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for code in jan_signals["code"].astype(str):
        df = ohlcv_by_code.get(code)
        if df is None or df.empty:
            continue
        day = df[df["trade_date"] == "2024-01-02"]
        row = day.iloc[0] if not day.empty else df.iloc[0]
        px = float(row["close"])
        if px > 0:
            out[code] = px
    if not out:
        pytest.skip("无法从真实 OHLCV 得到 2024-01-02 价格")
    return out


def _path_values(doc: Dict[str, Any], key: str) -> list:
    """取字段值列表；支持 "commissions.xt_order_id" 这类数组内字段路径。"""
    cur: Any = doc
    for part in key.split("."):
        if isinstance(cur, list):
            cur = [x.get(part) for x in cur if isinstance(x, dict)]
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return []
        if cur is None:
            return []
    return cur if isinstance(cur, list) else [cur]


def _matches(doc: Dict[str, Any], query: Optional[Dict[str, Any]]) -> bool:
    """最小 Mongo 查询语义模拟：等值 + $in/$nin + $or/$and + 数组内字段路径。"""
    for k, v in (query or {}).items():
        if k == "$or":
            if not any(_matches(doc, sub) for sub in (v or [])):
                return False
            continue
        if k == "$and":
            if not all(_matches(doc, sub) for sub in (v or [])):
                return False
            continue
        values = _path_values(doc, k)
        if isinstance(v, dict):
            if "$in" in v and not any(x in v["$in"] for x in values):
                return False
            if "$nin" in v and any(x in v["$nin"] for x in values):
                return False
        elif len(values) > 1:
            if v not in values:
                return False
        elif not values or values[0] != v:
            return False
    return True


class FakeDB:
    """注入订单落库，避免 UT 写真实 Mongo。"""

    def __init__(self):
        self.store: Dict[str, Dict[str, Any]] = {}
        self.inserted: List[Dict[str, Any]] = []

    async def insert_many(self, collection, documents):
        self.inserted.extend(documents)
        for d in documents:
            if d.get("order_id"):
                self.store[d["order_id"]] = dict(d)
        return [str(i) for i in range(len(documents))]

    async def insert_one(self, collection, document):
        self.inserted.append(document)
        if document.get("order_id"):
            self.store[document["order_id"]] = dict(document)
        return "fake-oid"

    async def query_one(self, collection, query=None, **kwargs):
        query = query or {}
        oid = query.get("order_id")
        if oid and oid in self.store and _matches(self.store[oid], query):
            return self.store[oid]
        for doc in self.store.values():
            if _matches(doc, query):
                return doc
        return None

    async def query(self, collection, query=None, **kwargs):
        query = query or {}
        docs = list(self.store.values())
        if not query:
            return docs
        return [d for d in docs if _matches(d, query)]

    def _find_oid(self, query: Optional[Dict[str, Any]]) -> Optional[str]:
        query = query or {}
        oid = query.get("order_id")
        if isinstance(oid, str) and oid in self.store and _matches(self.store[oid], query):
            return oid
        for o, doc in self.store.items():
            if _matches(doc, query):
                return o
        return None

    async def update_one(self, collection, query, update, upsert: bool = False):
        # 支持按 order_id / xt_order_id 等字段定位；兼容 $set / $setOnInsert / $push
        set_patch = update.get("$set") if isinstance(update, dict) and "$set" in update else None
        setoninsert = update.get("$setOnInsert") if isinstance(update, dict) else None
        push_patch = update.get("$push") if isinstance(update, dict) else None
        if set_patch and setoninsert:
            # 真实 Mongo 对同一路径同时出现在 $set 与 $setOnInsert 会报 code=40
            # ("Updating the path ... would create a conflict")；FakeDB 也照此拦截，
            # 避免测试放过实际一写就失败的更新语句（2026-12-22 的 created_at 事故）。
            conflict = sorted(set(set_patch) & set(setoninsert))
            if conflict:
                from pymongo.errors import OperationFailure

                raise OperationFailure(
                    f"Updating the path '{conflict[0]}' would create a conflict at '{conflict[0]}'"
                )
        if set_patch is None and setoninsert is None and push_patch is None:
            set_patch = update if isinstance(update, dict) else None

        oid = self._find_oid(query)
        if not oid:
            if not upsert:
                return 0
            # 模拟真实 Mongo 的 order_id 唯一索引：query 里显式给了 order_id，
            # 而这个 order_id 已经存在（只是没匹配上过滤条件，比如 status 不在
            # 允许抢占的集合里），再按同 id "新插入"就会撞唯一索引——不能像
            # 之前那样直接覆盖掉已有文档（会把 xt_order_id 等字段冲没）。
            candidate_id = query.get("order_id") if isinstance(query, dict) else None
            if candidate_id and candidate_id in self.store:
                from pymongo.errors import DuplicateKeyError

                raise DuplicateKeyError(f"E11000 duplicate key: order_id={candidate_id}")
            base = dict(setoninsert or {})
            base.update(set_patch or {})
            if isinstance(query, dict):
                for k, v in query.items():
                    if not isinstance(v, dict):
                        base.setdefault(k, v)
            oid = base.get("order_id") or f"up-{len(self.store)+1}"
            base.setdefault("order_id", oid)
            self.store[oid] = base
            self.inserted.append(dict(base))
            return 1
        if set_patch:
            self.store[oid].update(set_patch)
        if push_patch:
            for field, val in push_patch.items():
                arr = self.store[oid].setdefault(field, [])
                arr.append(val)
        return 1

    async def update_many(self, collection, query, update):
        set_patch = update.get("$set") if isinstance(update, dict) else None
        matched = [doc for doc in self.store.values() if _matches(doc, query or {})]
        for doc in matched:
            if set_patch:
                doc.update(set_patch)
        return len(matched)


class FakeQMT:
    """纸面 QMT：账户资金用策略初始资金，行情用真实收盘价，持仓可注入。"""

    def __init__(self, price_map: Dict[str, float], positions: Optional[List] = None, capital: float = 10_000_000):
        self._connected = True
        self.price_map = price_map
        self._positions = positions or []
        self.capital = capital
        self.submitted: List[Dict[str, Any]] = []
        # 轮询回报用：测试按需把这两个属性设成想模拟的桥返回值，默认空
        # （没有任何回报可轮询）。
        self.orders_raw: List[Dict[str, Any]] = []
        self.trades_raw: List[Dict[str, Any]] = []

    def connect(self) -> bool:
        self._connected = True
        return True

    def get_account_info(self):
        return SimpleNamespace(cash=self.capital, total_value=self.capital, frozen_cash=0.0)

    def get_positions(self):
        return self._positions

    def get_realtime_quote(self, codes: List[str]) -> Dict[str, Dict]:
        from zstock.common.utils.qmt_util import to_qmt_code
        from zstock.common.utils.common_utils import normalize_code

        out = {}
        for c in codes:
            pure = normalize_code(c)
            px = self.price_map.get(pure) or self.price_map.get(c)
            if px:
                out[c] = {"lastPrice": float(px)}
                out[to_qmt_code(pure)] = {"lastPrice": float(px)}
        return out

    def buy(self, code, amount, price=None, remark="", volume=None):
        self.submitted.append({"side": "buy", "code": code, "volume": volume, "amount": amount, "remark": remark})
        return 10001

    def sell(self, code, volume, price=None, remark=""):
        self.submitted.append({"side": "sell", "code": code, "volume": volume, "remark": remark})
        return 10002

    def cancel_order(self, xt_order_id):
        return True

    def query_orders(self, cancelable_only: bool = False):
        return list(self.orders_raw)

    def query_trades(self):
        return list(self.trades_raw)


def make_position(code: str, volume: int, price: float):
    return SimpleNamespace(
        code=code,
        volume=int(volume),
        cost_price=float(price),
        current_price=float(price),
    )


@pytest.fixture
def fake_db() -> FakeDB:
    return FakeDB()


def _score_weighted_holdings(
    signals_df: pd.DataFrame, max_holdings: int, max_weight_per_stock: float
) -> pd.DataFrame:
    """按分数从高到低取前 n 只，按分数比例分配权重，单票不超过 cap。

    只是本文件夹具用来构造一份真实的加权目标持仓，不是在测算法本身——
    PortfolioOptimizer 已删除（从未被 pipeline.py 消费，真正的仓位分配在
    sleeve_combine.py），这里保留等价的最小实现。
    """
    cap = float(max_weight_per_stock)
    df = signals_df.copy()
    if "final_score" not in df.columns:
        df["final_score"] = 0.0
    df = df.sort_values("final_score", ascending=False).reset_index(drop=True)
    n = min(len(df), max_holdings)
    if n == 0:
        return pd.DataFrame(columns=["code", "score", "weight"])
    df = df.head(n).copy()
    scores = df["final_score"].astype(float).values
    shifted = scores - scores.min() + 1e-6
    w = shifted / shifted.sum()
    for _ in range(10):
        over = w > cap + 1e-12
        if not over.any():
            break
        excess = (w[over] - cap).sum()
        w[over] = cap
        under = ~over
        if not under.any() or w[under].sum() <= 0:
            break
        w[under] = w[under] + excess * (w[under] / w[under].sum())
    w = np.clip(w, 0.0, cap)
    df["weight"] = w
    df = df[df["weight"] > 1e-6].copy()
    if df.empty:
        return pd.DataFrame(columns=["code", "score", "weight"])
    w = df["weight"].values
    n_eff = len(df)
    target_sum = min(1.0, n_eff * cap)
    wsum = float(w.sum())
    if wsum > 1e-9 and wsum < target_sum - 1e-9:
        w = w / wsum * target_sum
        df["weight"] = w
    if float(w.sum()) > 1.0 + 1e-9:
        df["weight"] = w / w.sum()
    return df[["code", "final_score", "weight"]].rename(columns={"final_score": "score"})


@pytest.fixture(scope="session")
def target_holdings(jan_signals, strategy_params) -> pd.DataFrame:
    cap = float(strategy_params["portfolio"]["max_weight_per_stock"])
    top_k = int(strategy_params["final_score"]["top_k"])
    hdf = _score_weighted_holdings(jan_signals, max_holdings=top_k, max_weight_per_stock=cap)
    if hdf is None or hdf.empty:
        pytest.skip("加权持仓为空")
    return hdf


@pytest.fixture(scope="session")
def initial_capital(strategy_params) -> float:
    return float(strategy_params["backtest"]["initial_capital"])
