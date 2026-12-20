"""影子账存储层单测用的内存 FakeDB。

支持 shadow_store 用到的 pymongo 子集：db[col].replace_one / find_one / find，
以及 find 返回 cursor 的 .sort()。测试把它 monkeypatch 到 shadow_store._db_override，
所有通过 shadow_store 读写的消费模块（shadow/collectors/performance/orders/live_target）
自动走内存库，无需真实 MongoDB。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


class FakeCursor:
    def __init__(self, docs: List[Dict[str, Any]]):
        self._docs = list(docs)

    def sort(self, key: str, direction: int = 1):
        self._docs.sort(key=lambda d: d.get(key, ""), reverse=(direction < 0))
        return self

    def __iter__(self):
        return iter(self._docs)


class FakeCollection:
    def __init__(self):
        self.docs: Dict[Any, Dict[str, Any]] = {}

    def _match(self, doc: Dict[str, Any], query: Dict[str, Any]) -> bool:
        for k, cond in query.items():
            if k == "_id":
                if isinstance(cond, dict) and "$lt" in cond:
                    if not (doc.get("_id", "") < cond["$lt"]):
                        return False
                elif doc.get("_id") != cond:
                    return False
            elif doc.get(k) != cond:
                return False
        return True

    def replace_one(self, query: Dict[str, Any], doc: Dict[str, Any], upsert: bool = False):
        key = query.get("_id")
        if key is None:
            for k, v in list(self.docs.items()):
                if self._match(v, query):
                    self.docs[k] = dict(doc)
                    return
            if upsert:
                new_key = doc.get("_id", len(self.docs))
                self.docs[new_key] = dict(doc)
            return
        existed = key in self.docs
        self.docs[key] = dict(doc)
        return type("R", (), {"matched_count": int(existed)})()

    def find_one(self, query: Optional[Dict[str, Any]] = None, sort=None):
        query = query or {}
        cands = [d for d in self.docs.values() if self._match(d, query)]
        if sort:
            key, direction = sort[0] if isinstance(sort, list) else sort
            cands.sort(key=lambda d: d.get(key, ""), reverse=(direction < 0))
        return dict(cands[0]) if cands else None

    def find(self, query: Optional[Dict[str, Any]] = None):
        query = query or {}
        return FakeCursor([dict(d) for d in self.docs.values() if self._match(d, query)])


class FakeShadowDB:
    def __init__(self):
        self._cols: Dict[str, FakeCollection] = {}

    def __getitem__(self, name: str) -> FakeCollection:
        if name not in self._cols:
            self._cols[name] = FakeCollection()
        return self._cols[name]
