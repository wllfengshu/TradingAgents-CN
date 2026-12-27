"""仓储层（``zstock.data_management.stores``）的内存替身。

2026-12-27 数据层收口到 PostgreSQL 之后，Web / 业务单测里大量原本注入
「假 pymongo Database」的用例改为在**仓储函数**这一层打桩：production 代码
一律通过 ``from zstock.data_management.stores import xxx_store`` 再以
``xxx_store.fn(...)`` 取属性，所以 ``monkeypatch.setattr(module, "fn", fake.fn)``
即可整体替换，既不连库、也不会把 UT 数据写进测试库表。

每个 Fake 类同时实现 async 版与 ``*_sync`` 版（与真实仓储同名同参），
``.install(monkeypatch)`` 一次性挂到对应仓储模块上，并返回自身供断言。
"""
from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, List, Optional

__all__ = [
    "FakeJobStore",
    "FakeOrderStore",
    "FakeMarketStore",
    "FakeFactorStore",
    "FakeReconStore",
    "FakeStrategyStore",
]


def _install_attrs(monkeypatch, module_path: str, fake: Any, names: Iterable[str]) -> None:
    import importlib

    module = importlib.import_module(module_path)
    for name in names:
        monkeypatch.setattr(module, name, getattr(fake, name))


# ====================================================================== jobs
_JOB_KEYS = (
    "id", "kind", "status", "message", "created_at", "started_at",
    "finished_at", "logs", "result", "params",
)


class FakeJobStore:
    """内存版 ``stores.job_store``（jobs + factor_evals）。"""

    def __init__(self) -> None:
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.evals: Dict[str, Dict[str, Any]] = {}
        self.deleted_batches: List[List[str]] = []
        self._next_eval_id = 1

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _job_out(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not doc:
            return None
        return {
            "id": str(doc.get("id")),
            "kind": doc.get("kind"),
            "status": doc.get("status"),
            "message": doc.get("message") or "",
            "created_at": doc.get("created_at") or "",
            "started_at": doc.get("started_at"),
            "finished_at": doc.get("finished_at"),
            "logs": list(doc.get("logs") or []),
            "result": doc.get("result"),
            "params": doc.get("params") or {},
        }

    def _sorted_jobs(self) -> List[Dict[str, Any]]:
        return sorted(
            self.jobs.values(),
            key=lambda d: (str(d.get("created_at") or ""), str(d.get("id") or "")),
            reverse=True,
        )

    # ------------------------------------------------------------ jobs
    def upsert_job_sync(self, doc: Dict[str, Any]) -> None:
        body = {k: copy.deepcopy(v) for k, v in dict(doc).items() if k in _JOB_KEYS or k == "updated_at"}
        body.setdefault("logs", [])
        body.setdefault("params", {})
        self.jobs[str(body.get("id"))] = body

    async def upsert_job(self, doc: Dict[str, Any]) -> None:
        self.upsert_job_sync(doc)

    def prune_scheduled_jobs_sync(self, kind: str, keep: int, *, scan_limit: int = 500) -> List[str]:
        cands = [
            d for d in self._sorted_jobs()
            if d.get("kind") == kind and (d.get("params") or {}).get("trigger") == "scheduled"
        ]
        doomed = [str(d["id"]) for d in cands[max(0, int(keep)): max(0, int(keep)) + max(0, int(scan_limit))]]
        self.deleted_batches.append(list(doomed))
        for jid in doomed:
            self.jobs.pop(jid, None)
        return doomed

    async def prune_scheduled_jobs(self, kind: str, keep: int, *, scan_limit: int = 500) -> List[str]:
        return self.prune_scheduled_jobs_sync(kind, keep, scan_limit=scan_limit)

    def list_jobs_sync(self, limit: int = 50) -> List[Dict[str, Any]]:
        return [o for o in (self._job_out(d) for d in self._sorted_jobs()[: int(limit)]) if o]

    async def list_jobs(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self.list_jobs_sync(limit)

    def get_job_sync(self, job_id: str) -> Optional[Dict[str, Any]]:
        return self._job_out(self.jobs.get(str(job_id)))

    async def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        return self.get_job_sync(job_id)

    def reap_orphan_jobs_sync(self, keep_ids: Optional[Iterable[str]], message: str, now_iso: str) -> int:
        keep = {str(i) for i in (keep_ids or [])}
        n = 0
        for jid, doc in self.jobs.items():
            if jid in keep:
                continue
            if doc.get("status") in ("queued", "running"):
                doc.update(status="error", message=message, finished_at=now_iso, updated_at=now_iso)
                n += 1
        return n

    async def reap_orphan_jobs(self, keep_ids: Optional[Iterable[str]], message: str, now_iso: str) -> int:
        return self.reap_orphan_jobs_sync(keep_ids, message, now_iso)

    def mark_job_error_sync(self, job_id: str, message: str, now_iso: str) -> Optional[Dict[str, Any]]:
        doc = self.jobs.get(str(job_id))
        if not doc:
            return None
        # 与 job_store.mark_job_error_sync 同步：只允许终止活跃任务
        if str(doc.get("status") or "") not in ("queued", "running"):
            return None
        doc.update(status="error", message=message, finished_at=now_iso, updated_at=now_iso)
        return self._job_out(doc)

    async def mark_job_error(self, job_id: str, message: str, now_iso: str) -> Optional[Dict[str, Any]]:
        return self.mark_job_error_sync(job_id, message, now_iso)

    # ------------------------------------------------------------ factor_evals
    @staticmethod
    def _eval_out(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return copy.deepcopy(doc) if doc else None

    def insert_factor_eval_sync(self, doc: Dict[str, Any]) -> str:
        eid = str(self._next_eval_id)
        self._next_eval_id += 1
        body = {k: copy.deepcopy(v) for k, v in dict(doc).items() if k not in ("id", "_id")}
        body["id"] = eid
        self.evals[eid] = body
        return eid

    async def insert_factor_eval(self, doc: Dict[str, Any]) -> str:
        return self.insert_factor_eval_sync(doc)

    def update_factor_eval_sync(self, eval_id: str, patch: Dict[str, Any]) -> None:
        doc = self.evals.get(str(eval_id))
        if doc is None:
            return
        doc.update(copy.deepcopy(patch))

    async def update_factor_eval(self, eval_id: str, patch: Dict[str, Any]) -> None:
        self.update_factor_eval_sync(eval_id, patch)

    def get_factor_eval_sync(self, eval_id: str) -> Optional[Dict[str, Any]]:
        return self._eval_out(self.evals.get(str(eval_id)))

    async def get_factor_eval(self, eval_id: str) -> Optional[Dict[str, Any]]:
        return self.get_factor_eval_sync(eval_id)

    def list_factor_evals_sync(self, limit: int = 30) -> List[Dict[str, Any]]:
        ordered = sorted(
            self.evals.values(),
            key=lambda d: (str(d.get("created_at") or ""), int(d.get("id") or 0)),
            reverse=True,
        )
        return [self._eval_out(d) for d in ordered[: int(limit)]]

    async def list_factor_evals(self, limit: int = 30) -> List[Dict[str, Any]]:
        return self.list_factor_evals_sync(limit)

    def install(self, monkeypatch) -> "FakeJobStore":
        _install_attrs(
            monkeypatch,
            "zstock.data_management.stores.job_store",
            self,
            [
                "upsert_job_sync", "upsert_job", "prune_scheduled_jobs_sync", "prune_scheduled_jobs",
                "list_jobs_sync", "list_jobs", "get_job_sync", "get_job",
                "reap_orphan_jobs_sync", "reap_orphan_jobs", "mark_job_error_sync", "mark_job_error",
                "insert_factor_eval_sync", "insert_factor_eval",
                "update_factor_eval_sync", "update_factor_eval",
                "get_factor_eval_sync", "get_factor_eval",
                "list_factor_evals_sync", "list_factor_evals",
            ],
        )
        return self


# ====================================================================== orders
from datetime import datetime as _dt, timedelta as _td, timezone as _tz


def _order_matches_day(doc: Dict[str, Any], day: str) -> bool:
    """与 ``order_store._day_cond`` 同口径：trade_date / order_id 前缀 / created_at 时间戳落上海自然日。"""
    text = str(day or "").strip()[:10]
    try:
        start = _dt.strptime(text, "%Y-%m-%d")
    except ValueError:
        return False
    end = start + _td(days=1)
    compact = text.replace("-", "")
    cn = _tz(_td(hours=8))
    if str(doc.get("trade_date") or "") == text:
        return True
    if str(doc.get("order_id") or "").startswith(compact):
        return True
    created = doc.get("created_at")
    if isinstance(created, _dt):
        parsed = created if created.tzinfo else created.replace(tzinfo=_tz.utc)
    elif isinstance(created, str) and len(created.strip()) >= 10:
        try:
            parsed = _dt.fromisoformat(created.strip().replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_tz.utc)
    else:
        parsed = None
    if parsed is None:
        return False
    return start.replace(tzinfo=cn) <= parsed < end.replace(tzinfo=cn)


class FakeOrderStore:
    """内存版 ``stores.order_store``（orders 表）。

    语义对齐 ``order_store.py``：``payload``（即本类 ``orders[order_id]`` 的 dict）是真源；
    ``claim_order`` 原子抢占（不存在→新建成功；存在且状态不在已占用集合→合并覆盖成功；
    否则失败）；``update_order`` 只在存在时合并；``*_if_status`` 是 CAS；
    ``find_by_xt`` 先查 commissions 台账再退回顶层 xt_order_id。
    """

    def __init__(self) -> None:
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.inserted: List[Dict[str, Any]] = []
        self.update_calls: List[tuple] = []   # (method, order_id, fields)
        self.claim_calls: List[tuple] = []

    # ------------------------------------------------------------ 内部
    def _copy(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        return copy.deepcopy(doc)

    def _merge(self, order_id: str, fields: Dict[str, Any], method: str = "update_order") -> int:
        oid = str(order_id)
        doc = self.orders.get(oid)
        if doc is None:
            return 0
        doc.update(copy.deepcopy(fields))
        self.update_calls.append((method, oid, copy.deepcopy(fields)))
        return 1

    # ------------------------------------------------------------ 读
    def get_order_sync(self, order_id: str) -> Optional[Dict[str, Any]]:
        doc = self.orders.get(str(order_id))
        return self._copy(doc) if doc is not None else None

    async def get_order(self, order_id: str) -> Optional[Dict[str, Any]]:
        return self.get_order_sync(order_id)

    def list_orders_sync(
        self,
        *,
        status: Optional[str] = None,
        code: Optional[str] = None,
        env: Optional[str] = None,
        trade_date: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        docs = list(self.orders.values())
        if status:
            docs = [d for d in docs if str(d.get("status") or "") == str(status)]
        if code:
            code6 = str(code).zfill(6)
            docs = [
                d for d in docs
                if str(d.get("stock_code") or "") == code6
                or str(d.get("code") or "") == code6
                or str(d.get("broker_code") or "").startswith(code6)
            ]
        if env:
            docs = [
                d for d in docs
                if str(d.get("env") or "") == str(env)
                or str(d.get("account_type") or "") == str(env)
                or str(d.get("mode") or "") == str(env)
            ]
        if trade_date and str(trade_date).strip():
            docs = [d for d in docs if _order_matches_day(d, str(trade_date))]
        docs.sort(key=lambda d: (str(d.get("created_at") or ""), str(d.get("order_id") or "")), reverse=True)
        return [self._copy(d) for d in docs[: max(1, int(limit))]]

    async def list_orders(self, **kwargs) -> List[Dict[str, Any]]:
        return self.list_orders_sync(**kwargs)

    def orders_on_day_sync(self, day: str) -> List[Dict[str, Any]]:
        docs = [d for d in self.orders.values() if _order_matches_day(d, day)]
        docs.sort(key=lambda d: (str(d.get("created_at") or ""), str(d.get("order_id") or "")))
        return [self._copy(d) for d in docs]

    async def orders_on_day(self, day: str) -> List[Dict[str, Any]]:
        return self.orders_on_day_sync(day)

    def count_orders_on_day_sync(self, day: str) -> int:
        return len(self.orders_on_day_sync(day))

    async def count_orders_on_day(self, day: str) -> int:
        return self.count_orders_on_day_sync(day)

    def delete_orders_on_day_sync(self, day: str) -> int:
        doomed = [oid for oid, d in self.orders.items() if _order_matches_day(d, day)]
        for oid in doomed:
            del self.orders[oid]
        return len(doomed)

    async def delete_orders_on_day(self, day: str) -> int:
        return self.delete_orders_on_day_sync(day)

    def all_orders_sync(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        docs = sorted(
            self.orders.values(),
            key=lambda d: (str(d.get("created_at") or ""), str(d.get("order_id") or "")),
        )
        if limit is not None:
            docs = docs[: int(limit)]
        return [self._copy(d) for d in docs]

    async def all_orders(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        return self.all_orders_sync(limit)

    def page_orders_sync(
        self, after_created: str = "", after_id: str = "", limit: int = 500
    ) -> List[Dict[str, Any]]:
        """键集分页（与 order_store.page_orders_sync 同语义）：(created_at, order_id) 升序。"""
        docs = sorted(
            self.orders.values(),
            key=lambda d: (str(d.get("created_at") or ""), str(d.get("order_id") or "")),
        )
        cursor = (str(after_created or ""), str(after_id or ""))
        rest = [
            d for d in docs
            if (str(d.get("created_at") or ""), str(d.get("order_id") or "")) > cursor
        ]
        return [self._copy(d) for d in rest[: max(1, int(limit))]]

    async def page_orders(
        self, after_created: str = "", after_id: str = "", limit: int = 500
    ) -> List[Dict[str, Any]]:
        return self.page_orders_sync(after_created, after_id, limit)

    def count_all_orders_sync(self) -> int:
        return len(self.orders)

    async def count_all_orders(self) -> int:
        return self.count_all_orders_sync()

    @staticmethod
    def _xt_ids(doc: Dict[str, Any]) -> List[str]:
        out = [str(c.get("xt_order_id")) for c in (doc.get("commissions") or []) if isinstance(c, dict)]
        if doc.get("xt_order_id") not in (None, "", 0):
            out.append(str(doc.get("xt_order_id")))
        return out

    def find_by_xt_sync(self, xt_order_id: int) -> Optional[Dict[str, Any]]:
        want = str(xt_order_id)
        for doc in self.orders.values():
            if any(str(c.get("xt_order_id")) == want for c in (doc.get("commissions") or []) if isinstance(c, dict)):
                return self._copy(doc)
        for doc in self.orders.values():
            if str(doc.get("xt_order_id")) == want and doc.get("xt_order_id") not in (None, ""):
                return self._copy(doc)
        return None

    async def find_by_xt(self, xt_order_id: int) -> Optional[Dict[str, Any]]:
        return self.find_by_xt_sync(xt_order_id)

    def find_by_xts_sync(self, xt_ids: Iterable[int]) -> List[Dict[str, Any]]:
        wants = {str(i) for i in xt_ids if i not in (None, "", 0)}
        if not wants:
            return []
        return [self._copy(d) for d in self.orders.values() if wants & set(self._xt_ids(d))]

    async def find_by_xts(self, xt_ids: Iterable[int]) -> List[Dict[str, Any]]:
        return self.find_by_xts_sync(xt_ids)

    # ------------------------------------------------------------ 写
    def claim_order_sync(self, order_id: str, fields: Dict[str, Any], claimed_statuses: Iterable[str]) -> bool:
        oid = str(order_id)
        blocked = {str(s) for s in claimed_statuses if s is not None}
        self.claim_calls.append((oid, copy.deepcopy(fields), sorted(blocked)))
        body = copy.deepcopy(fields)
        body.setdefault("order_id", oid)
        doc = self.orders.get(oid)
        if doc is None:
            body.setdefault("order_id", oid)
            self.orders[oid] = body
            self.inserted.append(copy.deepcopy(body))
            return True
        if str(doc.get("status") or "") in blocked:
            return False
        doc.update(body)
        return True

    async def claim_order(self, order_id: str, fields: Dict[str, Any], claimed_statuses: Iterable[str]) -> bool:
        return self.claim_order_sync(order_id, fields, claimed_statuses)

    def insert_order_if_absent_sync(self, order_id: str, doc: Dict[str, Any]) -> bool:
        oid = str(order_id)
        if oid in self.orders:
            return False
        body = copy.deepcopy(doc)
        body.setdefault("order_id", oid)
        self.orders[oid] = body
        self.inserted.append(copy.deepcopy(body))
        return True

    async def insert_order_if_absent(self, order_id: str, doc: Dict[str, Any]) -> bool:
        return self.insert_order_if_absent_sync(order_id, doc)

    def upsert_order_sync(self, order_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        oid = str(order_id)
        body = copy.deepcopy(fields)
        body.setdefault("order_id", oid)
        doc = self.orders.get(oid)
        if doc is None:
            self.orders[oid] = body
            self.inserted.append(copy.deepcopy(body))
            self.update_calls.append(("upsert_order", oid, copy.deepcopy(fields)))
            return self._copy(body)
        doc.update(body)
        self.update_calls.append(("upsert_order", oid, copy.deepcopy(fields)))
        return self._copy(doc)

    async def upsert_order(self, order_id: str, fields: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return self.upsert_order_sync(order_id, fields)

    def update_order_sync(self, order_id: str, fields: Dict[str, Any]) -> int:
        if not fields:
            return 0
        return self._merge(order_id, fields, "update_order")

    async def update_order(self, order_id: str, fields: Dict[str, Any]) -> int:
        return self.update_order_sync(order_id, fields)

    def update_order_if_status_sync(self, order_id: str, expected_status: str, fields: Dict[str, Any]) -> int:
        if not fields:
            return 0
        doc = self.orders.get(str(order_id))
        if doc is None or str(doc.get("status") or "") != str(expected_status):
            return 0
        return self._merge(order_id, fields, "update_order_if_status")

    async def update_order_if_status(self, order_id: str, expected_status: str, fields: Dict[str, Any]) -> int:
        return self.update_order_if_status_sync(order_id, expected_status, fields)

    def update_orders_matching_status_sync(
        self, order_ids: Iterable[str], expected_status: str, fields: Dict[str, Any]
    ) -> int:
        ids = [str(i) for i in order_ids]
        if not ids or not fields:
            return 0
        n = 0
        for oid in ids:
            doc = self.orders.get(oid)
            if doc is not None and str(doc.get("status") or "") == str(expected_status):
                doc.update(copy.deepcopy(fields))
                self.update_calls.append(("update_orders_matching_status", oid, copy.deepcopy(fields)))
                n += 1
        return n

    async def update_orders_matching_status(
        self, order_ids: Iterable[str], expected_status: str, fields: Dict[str, Any]
    ) -> int:
        return self.update_orders_matching_status_sync(order_ids, expected_status, fields)

    def merge_submission_sync(
        self,
        order_id: str,
        commission_id: str,
        commission_patch: Optional[Dict[str, Any]] = None,
        new_commission: Optional[Dict[str, Any]] = None,
        top_fields: Optional[Dict[str, Any]] = None,
        promote_from: Optional[str] = None,
        promote_to: Optional[str] = None,
        remove_commission: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """行锁内增量合并一次委托提交（与 order_store.merge_submission_sync 同语义）。"""
        oid = str(order_id)
        doc = self.orders.get(oid)
        if doc is None:
            return None
        payload = copy.deepcopy(doc)
        cid = str(commission_id or "")
        top = dict(top_fields or {})
        top.pop("status", None)
        if (
            promote_from is not None
            and promote_to is not None
            and str(payload.get("status") or "") == str(promote_from)
        ):
            payload["status"] = promote_to
        for key, value in top.items():
            if key == "created_at" and payload.get("created_at"):
                continue
            payload[key] = copy.deepcopy(value)
        commissions = [
            dict(c) for c in (payload.get("commissions") or []) if isinstance(c, dict)
        ]
        idx = next(
            (i for i, c in enumerate(commissions) if str(c.get("commission_id") or "") == cid),
            None,
        )
        if remove_commission:
            if idx is not None:
                commissions.pop(idx)
        else:
            if idx is None:
                entry = dict(new_commission or {})
                entry["commission_id"] = cid
                commissions.append(entry)
                idx = len(commissions) - 1
            if commission_patch:
                commissions[idx].update(copy.deepcopy(commission_patch))
        if commissions or payload.get("commissions") is not None:
            payload["commissions"] = commissions
        self.orders[oid] = payload
        self.update_calls.append(("merge_submission", oid, copy.deepcopy(commission_patch or {})))
        return self._copy(payload)

    async def merge_submission(
        self,
        order_id: str,
        commission_id: str,
        commission_patch: Optional[Dict[str, Any]] = None,
        new_commission: Optional[Dict[str, Any]] = None,
        top_fields: Optional[Dict[str, Any]] = None,
        promote_from: Optional[str] = None,
        promote_to: Optional[str] = None,
        remove_commission: bool = False,
    ) -> Optional[Dict[str, Any]]:
        return self.merge_submission_sync(
            order_id, commission_id, commission_patch, new_commission,
            top_fields, promote_from, promote_to, remove_commission,
        )

    def update_orders_sync(self, items) -> int:
        """批量合并写（同事务单条 UPDATE 的内存等价）：逐个订单合并并记 update_calls。"""
        n = 0
        for order_id, fields in items or []:
            if not fields:
                continue
            n += self._merge(order_id, fields)
        return n

    async def update_orders(self, items) -> int:
        return self.update_orders_sync(items)

    def install(self, monkeypatch) -> "FakeOrderStore":
        _install_attrs(
            monkeypatch,
            "zstock.data_management.stores.order_store",
            self,
            [
                "get_order_sync", "get_order", "list_orders_sync", "list_orders",
                "orders_on_day_sync", "orders_on_day",
                "count_orders_on_day_sync", "count_orders_on_day",
                "delete_orders_on_day_sync", "delete_orders_on_day",
                "all_orders_sync", "all_orders", "count_all_orders_sync", "count_all_orders",
                "page_orders_sync", "page_orders",
                "find_by_xt_sync", "find_by_xt", "find_by_xts_sync", "find_by_xts",
                "claim_order_sync", "claim_order",
                "insert_order_if_absent_sync", "insert_order_if_absent",
                "upsert_order_sync", "upsert_order",
                "update_order_sync", "update_order",
                "update_orders_sync", "update_orders",
                "update_order_if_status_sync", "update_order_if_status",
                "update_orders_matching_status_sync", "update_orders_matching_status",
                "merge_submission_sync", "merge_submission",
            ],
        )
        return self


# ================================================================ market
def _day_of(value: Any) -> str:
    return str(value or "")[:10]


class FakeMarketStore:
    """内存版 ``stores.market_store``：同步脚本写入口 + DataQueryService 读入口。

    数据都是普通 dict 行（与 PG 仓储返回的字段名一致），日期按 ``[:10]``
    比较（字符串区间即自然日区间）。``install(monkeypatch)`` 把全部方法挂到
    ``zstock.data_management.stores.market_store`` 模块上。
    """

    _PERSHARE_METRICS = frozenset(
        {"bps", "eps", "roe", "rev_growth", "profit_growth", "debt_ratio", "gross_margin"}
    )

    def __init__(self) -> None:
        self.ohlcv: List[Dict[str, Any]] = []
        self.stock_info_rows: List[Dict[str, Any]] = []
        self.capital_flow_rows_data: List[Dict[str, Any]] = []
        self.lhb_rows_data: List[Dict[str, Any]] = []
        self.sectors: List[Dict[str, Any]] = []
        self.pershare_rows_data: List[Dict[str, Any]] = []
        self.holder_rows_data: List[Dict[str, Any]] = []
        self.count_calls: List[tuple] = []

    # ------------------------------------------------------------ OHLCV 读
    def ohlcv_rows_sync(self, code, period, start_date, end_date):
        rows = [
            r for r in self.ohlcv
            if str(r.get("code")) == str(code)
            and str(r.get("period")) == str(period)
            and str(start_date) <= _day_of(r.get("trade_date")) <= str(end_date)
        ]
        rows.sort(key=lambda r: str(r.get("trade_date")))
        return [copy.deepcopy(r) for r in rows]

    async def ohlcv_rows(self, code, period, start_date, end_date):
        return self.ohlcv_rows_sync(code, period, start_date, end_date)

    def ohlcv_batch_chunk_sync(self, codes, period, start_date, end_date, columns=None):
        wanted = {str(c) for c in (codes or [])}
        rows = [
            r for r in self.ohlcv
            if str(r.get("code")) in wanted
            and str(r.get("period")) == str(period)
            and str(start_date) <= _day_of(r.get("trade_date")) <= str(end_date)
        ]
        rows.sort(key=lambda r: (str(r.get("code")), str(r.get("trade_date"))))
        if columns:
            allowed = {str(c) for c in columns if c}
            rows = [{k: v for k, v in r.items() if k in allowed} for r in rows]
        return [copy.deepcopy(r) for r in rows]

    async def ohlcv_batch_chunk(self, codes, period, start_date, end_date, columns=None):
        return self.ohlcv_batch_chunk_sync(codes, period, start_date, end_date, columns)

    def ohlcv_series_sync(self, code, period="D", columns=("trade_date", "close")):
        rows = [
            r for r in self.ohlcv
            if str(r.get("code")) == str(code) and str(r.get("period")) == str(period)
        ]
        rows.sort(key=lambda r: str(r.get("trade_date")))
        allowed = {str(c) for c in columns if c}
        return [{k: v for k, v in r.items() if k in allowed} for r in rows]

    async def ohlcv_series(self, code, period="D", columns=("trade_date", "close")):
        return self.ohlcv_series_sync(code, period, columns)

    # ------------------------------------------------------------ 交易日期
    def _all_days(self, period=None):
        return sorted({
            _day_of(r.get("trade_date")) for r in self.ohlcv
            if r.get("trade_date") and (period is None or str(r.get("period")) == str(period))
        })

    def latest_trade_date_sync(self, period="D", before=None):
        days = [d for d in self._all_days(period) if before is None or d < _day_of(before)]
        return days[-1] if days else ""

    async def latest_trade_date(self, period="D", before=None):
        return self.latest_trade_date_sync(period, before)

    def latest_trade_date_on_or_before_sync(self, day=None, period="D", code=None):
        days = [
            _day_of(r.get("trade_date")) for r in self.ohlcv
            if str(r.get("period")) == str(period)
            and (not code or str(r.get("code")) == str(code))
            and r.get("trade_date")
            and (day is None or _day_of(r.get("trade_date")) <= _day_of(day))
        ]
        return max(days) if days else ""

    async def latest_trade_date_on_or_before(self, day=None, period="D", code=None):
        return self.latest_trade_date_on_or_before_sync(day, period, code)

    def traded_codes_sync(self, start_date, end_date, period):
        end = str(end_date) if end_date is not None else str(start_date)
        codes = {
            str(r.get("code")) for r in self.ohlcv
            if str(r.get("period")) == str(period)
            and str(start_date) <= _day_of(r.get("trade_date")) <= end
            and r.get("code")
        }
        return sorted(codes)

    async def traded_codes(self, start_date, end_date, period):
        return self.traded_codes_sync(start_date, end_date, period)

    def trade_dates_sync(self, start_date, end_date, period="D"):
        return sorted({
            _day_of(r.get("trade_date")) for r in self.ohlcv
            if str(r.get("period")) == str(period)
            and str(start_date) <= _day_of(r.get("trade_date")) <= str(end_date)
        })

    async def trade_dates(self, start_date, end_date, period="D"):
        return self.trade_dates_sync(start_date, end_date, period)

    # ------------------------------------------------------------ 股票元数据
    def stock_info_sync(self, code):
        for r in self.stock_info_rows:
            if str(r.get("code")) == str(code):
                return copy.deepcopy(r)
        return None

    async def stock_info(self, code):
        return self.stock_info_sync(code)

    def all_stocks_sync(self):
        rows = sorted(self.stock_info_rows, key=lambda r: str(r.get("code")))
        return [copy.deepcopy(r) for r in rows]

    async def all_stocks(self):
        return self.all_stocks_sync()

    def stock_names_sync(self, codes):
        wanted = [str(c) for c in (codes or []) if c]
        out: Dict[str, str] = {}
        for c in wanted:
            for r in self.stock_info_rows:
                if str(r.get("code")) == c and str(r.get("name") or "").strip():
                    out[c] = str(r.get("name")).strip()
                    break
        for c in [c for c in wanted if c not in out]:
            rows = [
                r for r in self.ohlcv
                if str(r.get("code")) == c and str(r.get("name") or "").strip()
            ]
            if rows:
                rows.sort(key=lambda r: str(r.get("trade_date")), reverse=True)
                out[c] = str(rows[0].get("name")).strip()
        return out

    async def stock_names(self, codes):
        return self.stock_names_sync(codes)

    # ------------------------------------------------------------ 资金流
    def capital_flow_one_sync(self, code, trade_date, period):
        for r in self.capital_flow_rows_data:
            if (
                str(r.get("code")) == str(code)
                and _day_of(r.get("trade_date")) == _day_of(trade_date)
                and str(r.get("period")) == str(period)
            ):
                return copy.deepcopy(r)
        return None

    async def capital_flow_one(self, code, trade_date, period):
        return self.capital_flow_one_sync(code, trade_date, period)

    def capital_flow_rows_sync(
        self, codes, period, start_date, end_date, *, columns=None, descending=False
    ):
        wanted = {str(c) for c in (codes or [])}
        rows = [
            r for r in self.capital_flow_rows_data
            if str(r.get("code")) in wanted
            and str(r.get("period")) == str(period)
            and str(start_date) <= _day_of(r.get("trade_date")) <= str(end_date)
        ]
        if descending:
            rows.sort(key=lambda r: _day_of(r.get("trade_date")), reverse=True)
            rows.sort(key=lambda r: str(r.get("code")))
        else:
            rows.sort(key=lambda r: (str(r.get("code")), _day_of(r.get("trade_date"))))
        if columns:
            allowed = {str(c) for c in columns if c}
            rows = [{k: v for k, v in r.items() if k in allowed} for r in rows]
        return [copy.deepcopy(r) for r in rows]

    async def capital_flow_rows(
        self, codes, period, start_date, end_date, *, columns=None, descending=False
    ):
        return self.capital_flow_rows_sync(
            codes, period, start_date, end_date, columns=columns, descending=descending
        )

    # ------------------------------------------------------------ 龙虎榜
    def lhb_one_sync(self, code, trade_date):
        for r in self.lhb_rows_data:
            if str(r.get("code")) == str(code) and _day_of(r.get("trade_date")) == _day_of(trade_date):
                return copy.deepcopy(r)
        return None

    async def lhb_one(self, code, trade_date):
        return self.lhb_one_sync(code, trade_date)

    def lhb_rows_sync(self, codes, start_date, end_date, *, descending=False):
        wanted = {str(c) for c in (codes or [])}
        rows = [
            r for r in self.lhb_rows_data
            if str(r.get("code")) in wanted
            and str(start_date) <= _day_of(r.get("trade_date")) <= str(end_date)
        ]
        rows.sort(key=lambda r: _day_of(r.get("trade_date")), reverse=bool(descending))
        return [copy.deepcopy(r) for r in rows]

    async def lhb_rows(self, codes, start_date, end_date, *, descending=False):
        return self.lhb_rows_sync(codes, start_date, end_date, descending=descending)

    # ------------------------------------------------------------ 板块
    def sector_list_sync(self, prefix=None, source="xtquant", limit=10000):
        out = []
        for s in self.sectors:
            if str(s.get("source") or "") != str(source):
                continue
            code = str(s.get("sector_code") or "")
            if prefix and not code.startswith(str(prefix)):
                continue
            doc = {k: copy.deepcopy(v) for k, v in s.items() if k != "source"}
            doc["stocks"] = sorted(str(c) for c in (s.get("stocks") or []))
            out.append(doc)
        out.sort(key=lambda d: str(d.get("sector_code")))
        return out[: int(limit)]

    async def sector_list(self, prefix=None, source="xtquant", limit=10000):
        return self.sector_list_sync(prefix, source, limit)

    def _sector_codes(self, sector_code, source):
        for s in self.sectors:
            if (
                str(s.get("sector_code")) == str(sector_code)
                and str(s.get("source") or "") == str(source)
            ):
                return sorted(str(c) for c in (s.get("stocks") or []))
        return []

    def sector_members_sync(self, sector_code, source="xtquant"):
        codes = self._sector_codes(sector_code, source)
        return codes or None

    async def sector_members(self, sector_code, source="xtquant"):
        return self.sector_members_sync(sector_code, source)

    def sector_members_batch_sync(self, sector_codes, source="xtquant"):
        out: Dict[str, List[str]] = {}
        for sc in sector_codes or []:
            codes = self._sector_codes(sc, source)
            if codes:
                out[str(sc)] = codes
        return out

    async def sector_members_batch(self, sector_codes, source="xtquant"):
        return self.sector_members_batch_sync(sector_codes, source)

    # ------------------------------------------------------------ 基本面
    def pershare_rows_sync(self, asof_date=None):
        rows = [
            r for r in self.pershare_rows_data
            if r.get("bps") is not None
            and (asof_date is None or _day_of(r.get("ann_date")) <= _day_of(asof_date))
        ]
        if asof_date:
            rows.sort(key=lambda r: (str(r.get("ann_date")), str(r.get("code"))))
        else:
            rows.sort(key=lambda r: (str(r.get("code")), str(r.get("ann_date"))))
        return [copy.deepcopy(r) for r in rows]

    async def pershare_rows(self, asof_date=None):
        return self.pershare_rows_sync(asof_date)

    def pershare_field_rows_sync(self, field, asof_date=None):
        if field not in self._PERSHARE_METRICS:
            raise ValueError(f"fundamental_pershare 无字段: {field}")
        rows = [
            {
                "code": r.get("code"),
                "ann_date": r.get("ann_date"),
                field: r.get(field),
            }
            for r in self.pershare_rows_data
            if r.get(field) is not None
            and (asof_date is None or _day_of(r.get("ann_date")) <= _day_of(asof_date))
        ]
        rows.sort(key=lambda r: (str(r.get("code")), str(r.get("ann_date"))))
        return rows

    async def pershare_field_rows(self, field, asof_date=None):
        return self.pershare_field_rows_sync(field, asof_date)

    def holder_rows_sync(self, asof_date=None):
        rows = [
            r for r in self.holder_rows_data
            if asof_date is None or _day_of(r.get("ann_date")) <= _day_of(asof_date)
        ]
        if asof_date:
            rows.sort(key=lambda r: (str(r.get("end_date")), str(r.get("code"))))
        else:
            rows.sort(key=lambda r: (str(r.get("code")), str(r.get("end_date"))))
        return [copy.deepcopy(r) for r in rows]

    async def holder_rows(self, asof_date=None):
        return self.holder_rows_sync(asof_date)

    # ------------------------------------------------------------ 写入
    def upsert_ohlcv_records_sync(self, records, *, batch_size=5000):
        index = {
            (str(r.get("code")), _day_of(r.get("trade_date")), str(r.get("period"))): i
            for i, r in enumerate(self.ohlcv)
        }
        n = 0
        for rec in records or []:
            code = str(rec.get("code") or "").strip()
            day = _day_of(rec.get("trade_date"))
            period = str(rec.get("period") or "").strip()
            if not code or not day or not period:
                continue
            body = copy.deepcopy(dict(rec))
            body["code"] = code
            key = (code, day, period)
            if key in index:
                self.ohlcv[index[key]] = body
            else:
                index[key] = len(self.ohlcv)
                self.ohlcv.append(body)
            n += 1
        return n

    async def upsert_ohlcv_records(self, records, *, batch_size=5000):
        return self.upsert_ohlcv_records_sync(records, batch_size=batch_size)

    def upsert_capital_flow_records_sync(self, records, *, default_period=None, batch_size=2000):
        index = {
            (str(r.get("code")), _day_of(r.get("trade_date")), str(r.get("period"))): i
            for i, r in enumerate(self.capital_flow_rows_data)
        }
        n = 0
        for rec in records or []:
            code = str(rec.get("code") or "").strip()
            day = _day_of(rec.get("trade_date"))
            period = str(rec.get("period") or default_period or "").strip()
            if not code or not day or not period:
                continue
            body = copy.deepcopy(dict(rec))
            body["code"] = code
            body["period"] = period
            key = (code, day, period)
            if key in index:
                self.capital_flow_rows_data[index[key]] = body
            else:
                index[key] = len(self.capital_flow_rows_data)
                self.capital_flow_rows_data.append(body)
            n += 1
        return n

    async def upsert_capital_flow_records(self, records, *, default_period=None, batch_size=2000):
        return self.upsert_capital_flow_records_sync(
            records, default_period=default_period, batch_size=batch_size
        )

    def upsert_lhb_records_sync(self, records, *, batch_size=2000):
        index = {
            (str(r.get("code")), _day_of(r.get("trade_date"))): i
            for i, r in enumerate(self.lhb_rows_data)
        }
        n = 0
        for rec in records or []:
            code = str(rec.get("code") or "").strip()
            day = _day_of(rec.get("trade_date"))
            if not code or not day:
                continue
            body = copy.deepcopy(dict(rec))
            body["code"] = code
            key = (code, day)
            if key in index:
                self.lhb_rows_data[index[key]] = body
            else:
                index[key] = len(self.lhb_rows_data)
                self.lhb_rows_data.append(body)
            n += 1
        return n

    async def upsert_lhb_records(self, records, *, batch_size=2000):
        return self.upsert_lhb_records_sync(records, batch_size=batch_size)

    def replace_sector_source_sync(self, source, docs):
        incoming = []
        codes = set()
        members = 0
        for d in docs or []:
            sc = str(d.get("sector_code") or "").strip()
            if not sc:
                continue
            codes.add(sc)
            stocks: List[str] = []
            for c in d.get("stocks") or []:
                cs = str(c)
                if cs and cs not in stocks:
                    stocks.append(cs)
            members += len(stocks)
            body = copy.deepcopy(dict(d))
            body["sector_code"] = sc
            body["source"] = source
            body["stocks"] = stocks
            incoming.append(body)
        if not incoming:
            return {"written": 0, "deleted_stale": 0, "members": 0}
        stale = [
            s for s in self.sectors
            if s.get("source") == source and s.get("sector_code") not in codes
        ]
        # 整源替换：删掉该 source 下的全部旧记录（含不在本次 docs 里的过期项）
        self.sectors = [
            s for s in self.sectors
            if s.get("source") != source
        ]
        self.sectors.extend(incoming)
        return {"written": len(incoming), "deleted_stale": len(stale), "members": members}

    async def replace_sector_source(self, source, docs):
        return self.replace_sector_source_sync(source, docs)

    def count_ohlcv_day_sync(self, trade_date, period="D", *, exclude_codes=()):
        self.count_calls.append(("ohlcv", trade_date, period, tuple(exclude_codes or ())))
        excluded = {str(c) for c in (exclude_codes or ())}
        return sum(
            1 for r in self.ohlcv
            if str(r.get("period")) == str(period)
            and _day_of(r.get("trade_date")) == _day_of(trade_date)
            and str(r.get("code")) not in excluded
        )

    async def count_ohlcv_day(self, trade_date, period="D", *, exclude_codes=()):
        return self.count_ohlcv_day_sync(trade_date, period, exclude_codes=exclude_codes)

    def count_capital_flow_day_sync(self, trade_date, period=None):
        self.count_calls.append(("capital_flow", trade_date, period))
        return sum(
            1 for r in self.capital_flow_rows_data
            if _day_of(r.get("trade_date")) == _day_of(trade_date)
            and (period is None or str(r.get("period")) == str(period))
        )

    async def count_capital_flow_day(self, trade_date, period=None):
        return self.count_capital_flow_day_sync(trade_date, period)

    def install(self, monkeypatch) -> "FakeMarketStore":
        _install_attrs(
            monkeypatch,
            "zstock.data_management.stores.market_store",
            self,
            [
                "ohlcv_rows_sync", "ohlcv_rows",
                "ohlcv_batch_chunk_sync", "ohlcv_batch_chunk",
                "ohlcv_series_sync", "ohlcv_series",
                "latest_trade_date_sync", "latest_trade_date",
                "latest_trade_date_on_or_before_sync", "latest_trade_date_on_or_before",
                "traded_codes_sync", "traded_codes",
                "trade_dates_sync", "trade_dates",
                "stock_info_sync", "stock_info",
                "all_stocks_sync", "all_stocks",
                "stock_names_sync", "stock_names",
                "capital_flow_one_sync", "capital_flow_one",
                "capital_flow_rows_sync", "capital_flow_rows",
                "lhb_one_sync", "lhb_one",
                "lhb_rows_sync", "lhb_rows",
                "sector_list_sync", "sector_list",
                "sector_members_sync", "sector_members",
                "sector_members_batch_sync", "sector_members_batch",
                "pershare_rows_sync", "pershare_rows",
                "pershare_field_rows_sync", "pershare_field_rows",
                "holder_rows_sync", "holder_rows",
                "upsert_ohlcv_records_sync", "upsert_ohlcv_records",
                "upsert_capital_flow_records_sync", "upsert_capital_flow_records",
                "upsert_lhb_records_sync", "upsert_lhb_records",
                "replace_sector_source_sync", "replace_sector_source",
                "count_ohlcv_day_sync", "count_ohlcv_day",
                "count_capital_flow_day_sync", "count_capital_flow_day",
            ],
        )
        return self


# ================================================================ factors
class FakeFactorStore:
    """内存版 ``stores.factor_store``（因子预计算表读写）。"""

    def __init__(self) -> None:
        self.market: Dict[str, Dict[str, Any]] = {}
        self.factor_sectors: List[Dict[str, Any]] = []
        self.factor_dragons: List[Dict[str, Any]] = []
        self.factor_forces: List[Dict[str, Any]] = []

    def factor_market_one_sync(self, trade_date):
        doc = self.market.get(_day_of(trade_date))
        return copy.deepcopy(doc) if doc else None

    async def factor_market_one(self, trade_date):
        return self.factor_market_one_sync(trade_date)

    def factor_sector_rows_sync(self, trade_date):
        day = _day_of(trade_date)
        rows = [r for r in self.factor_sectors if _day_of(r.get("trade_date")) == day]
        rows.sort(key=lambda r: str(r.get("sector_code")))
        return [copy.deepcopy(r) for r in rows]

    async def factor_sector_rows(self, trade_date):
        return self.factor_sector_rows_sync(trade_date)

    def factor_dragon_rows_sync(self, trade_date, sector_codes=None):
        day = _day_of(trade_date)
        wanted = {str(c) for c in (sector_codes or [])}
        rows = [
            r for r in self.factor_dragons
            if _day_of(r.get("trade_date")) == day
            and (not wanted or str(r.get("sector_code")) in wanted)
        ]
        rows.sort(key=lambda r: (str(r.get("sector_code")), str(r.get("code")), str(r.get("id") or "")))
        return [copy.deepcopy(r) for r in rows]

    async def factor_dragon_rows(self, trade_date, sector_codes=None):
        return self.factor_dragon_rows_sync(trade_date, sector_codes)

    def factor_force_rows_sync(self, trade_date, codes=None):
        day = _day_of(trade_date)
        wanted = {str(c) for c in (codes or [])}
        rows = [
            r for r in self.factor_forces
            if _day_of(r.get("trade_date")) == day
            and (not wanted or str(r.get("code")) in wanted)
        ]
        rows.sort(key=lambda r: str(r.get("code")))
        return [copy.deepcopy(r) for r in rows]

    async def factor_force_rows(self, trade_date, codes=None):
        return self.factor_force_rows_sync(trade_date, codes)

    def factor_range_sync(self, kind, start_date, end_date):
        start, end = _day_of(start_date), _day_of(end_date)
        if kind == "market":
            source = sorted(self.market.values(), key=lambda r: _day_of(r.get("trade_date")))
        else:
            source = getattr(self, f"factor_{kind}s", [])
        rows = [r for r in source if start <= _day_of(r.get("trade_date")) <= end]
        return [copy.deepcopy(r) for r in rows]

    async def factor_range(self, kind, start_date, end_date):
        return self.factor_range_sync(kind, start_date, end_date)

    def install(self, monkeypatch) -> "FakeFactorStore":
        _install_attrs(
            monkeypatch,
            "zstock.data_management.stores.factor_store",
            self,
            [
                "factor_market_one_sync", "factor_market_one",
                "factor_sector_rows_sync", "factor_sector_rows",
                "factor_dragon_rows_sync", "factor_dragon_rows",
                "factor_force_rows_sync", "factor_force_rows",
                "factor_range_sync", "factor_range",
            ],
        )
        return self
