"""影子账存储层单测用的内存仓储备件。

2026-12-27 起影子账快照 / 调仓回执落 PostgreSQL（表 ``shadow_snapshots`` /
``shadow_receipts``，仓储见 ``zstock/data_management/stores/shadow_store.py``），
兼容薄层 ``zstock/data_management/shadow_store.py`` 只做参数校验与异常兜底，
真正的读写全部委托给 ``stores.shadow_store.*_sync``（异步版只是 ``run_sync`` 包装）。

测试里若真的连库，会写到共享的测试库表、用例之间互相污染；历史做法是注入
pymongo 风格的内存 FakeDB（``shadow_store._db_override``）。现在改为在仓储函数
这一层替换：``FakeShadowStore`` 用纯内存字典复刻 ``stores/shadow_store`` 的语义
（按交易日整份覆盖、按日期升序、``before`` 严格早于、回执 ``patch`` 顶层键合并），
``install(monkeypatch)`` 把这些函数打到 ``stores.shadow_store`` 模块上。

用法::

    from test.shadow_store_fake import install_fake_shadow_store

    db = install_fake_shadow_store(monkeypatch)
    shadow_store.save_snapshot({"trade_date": "2026-12-15", ...})
    assert shadow_store.load_snapshot("2026-12-15")["trade_date"] == "2026-12-15"
"""
from __future__ import annotations

import copy
from datetime import date
from typing import Any, Dict, List, Optional

from zstock.data_management.db.errors import DataIntegrityError

_STORE_MODULE = "zstock.data_management.stores.shadow_store"


def _normalize_day(value: Any) -> Optional[str]:
    """与仓储层 ``_normalize_day`` 同口径：YYYY-MM-DD / YYYYMMDD / ISO 时间戳 → ISO 日期。"""
    raw = str(value or "").strip()
    if not raw:
        return None
    if len(raw) == 8 and raw.isdigit():
        raw = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    day = raw[:10]
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    return day


class FakeShadowStore:
    """内存版影子账仓储（接口与 ``stores.shadow_store`` 同名同参）。"""

    def __init__(self) -> None:
        self.snapshots: Dict[str, Dict[str, Any]] = {}
        self.receipts: Dict[str, Dict[str, Any]] = {}

    # ---------------------------------------------------------------- 快照
    def save_snapshot_sync(self, payload: Dict[str, Any]) -> None:
        day = _normalize_day((payload or {}).get("trade_date"))
        if not day:
            raise DataIntegrityError("影子账快照缺 trade_date，拒写")
        doc = {k: copy.deepcopy(v) for k, v in dict(payload).items() if k != "_id"}
        doc["trade_date"] = day
        self.snapshots[day] = doc

    def load_snapshot_sync(self, day: str) -> Optional[Dict[str, Any]]:
        key = _normalize_day(day)
        if not key or key not in self.snapshots:
            return None
        return copy.deepcopy(self.snapshots[key])

    def list_snapshots_sync(self) -> List[Dict[str, Any]]:
        return [copy.deepcopy(self.snapshots[k]) for k in sorted(self.snapshots)]

    def latest_snapshot_sync(self, before: Optional[str] = None) -> Optional[Dict[str, Any]]:
        key = _normalize_day(before) if before else None
        keys = [k for k in sorted(self.snapshots) if (key is None or k < key)]
        if not keys:
            return None
        return copy.deepcopy(self.snapshots[keys[-1]])

    def previous_snapshot_sync(self, day: str) -> Optional[Dict[str, Any]]:
        return self.latest_snapshot_sync(before=day)

    # ---------------------------------------------------------------- 回执
    def save_receipt_sync(self, payload: Dict[str, Any]) -> None:
        day = _normalize_day((payload or {}).get("snapshot_date"))
        if not day:
            raise DataIntegrityError("调仓回执缺 snapshot_date，拒写")
        doc = {k: copy.deepcopy(v) for k, v in dict(payload).items() if k != "_id"}
        doc["snapshot_date"] = day
        self.receipts[day] = doc

    def load_receipt_sync(self, day: str) -> Optional[Dict[str, Any]]:
        key = _normalize_day(day)
        if not key or key not in self.receipts:
            return None
        return copy.deepcopy(self.receipts[key])

    def list_receipts_sync(self) -> List[Dict[str, Any]]:
        return [copy.deepcopy(self.receipts[k]) for k in sorted(self.receipts)]

    def delete_receipts_sync(self, day: str) -> int:
        key = _normalize_day(day)
        if not key:
            return 0
        doomed = [
            k
            for k, doc in self.receipts.items()
            if k == key
            or _normalize_day(doc.get("execution_date")) == key
            or _normalize_day((doc.get("payload") or {}).get("execution_date")) == key
        ]
        for k in doomed:
            del self.receipts[k]
        return len(doomed)

    def patch_receipt_sync(self, day: str, fields: Dict[str, Any]) -> None:
        key = _normalize_day(day)
        if not key:
            raise DataIntegrityError("调仓回执缺 snapshot_date，拒写")
        patch = {k: copy.deepcopy(v) for k, v in dict(fields).items() if k not in ("_id", "snapshot_date")}
        doc = self.receipts.setdefault(key, {"snapshot_date": key})
        doc.update(patch)
        doc["snapshot_date"] = key

    # ---------------------------------------------------------------- async 包装
    async def save_snapshot(self, payload: Dict[str, Any]) -> None:
        self.save_snapshot_sync(payload)

    async def load_snapshot(self, day: str) -> Optional[Dict[str, Any]]:
        return self.load_snapshot_sync(day)

    async def list_snapshots(self) -> List[Dict[str, Any]]:
        return self.list_snapshots_sync()

    async def latest_snapshot(self, before: Optional[str] = None) -> Optional[Dict[str, Any]]:
        return self.latest_snapshot_sync(before)

    async def previous_snapshot(self, day: str) -> Optional[Dict[str, Any]]:
        return self.previous_snapshot_sync(day)

    async def save_receipt(self, payload: Dict[str, Any]) -> None:
        self.save_receipt_sync(payload)

    async def load_receipt(self, day: str) -> Optional[Dict[str, Any]]:
        return self.load_receipt_sync(day)

    async def list_receipts(self) -> List[Dict[str, Any]]:
        return self.list_receipts_sync()

    async def delete_receipts(self, day: str) -> int:
        return self.delete_receipts_sync(day)

    async def patch_receipt(self, day: str, fields: Dict[str, Any]) -> None:
        self.patch_receipt_sync(day, fields)

    # ---------------------------------------------------------------- 安装
    def install(self, monkeypatch) -> "FakeShadowStore":
        import importlib

        module = importlib.import_module(_STORE_MODULE)
        for name in (
            "save_snapshot_sync", "load_snapshot_sync", "list_snapshots_sync",
            "latest_snapshot_sync", "previous_snapshot_sync",
            "save_receipt_sync", "load_receipt_sync", "list_receipts_sync",
            "delete_receipts_sync", "patch_receipt_sync",
            "save_snapshot", "load_snapshot", "list_snapshots", "latest_snapshot",
            "previous_snapshot", "save_receipt", "load_receipt", "list_receipts",
            "delete_receipts", "patch_receipt",
        ):
            monkeypatch.setattr(module, name, getattr(self, name))
        # 兼容层模块以 ``_store.<fn>`` 方式调用；个别单测会 monkeypatch 兼容层本身，
        # 这里同时记录安装点，方便断言"确实走了内存库"。
        self._monkeypatch = monkeypatch
        return self


def install_fake_shadow_store(monkeypatch, store: Optional[FakeShadowStore] = None) -> FakeShadowStore:
    """把 ``stores.shadow_store`` 的全部读写函数替换为内存实现，返回该内存库。"""
    return (store or FakeShadowStore()).install(monkeypatch)
