"""OrderManagementPipeline：失败路径与异常。"""

from __future__ import annotations

import pandas as pd
import pytest

from zstock.order_management.broker import XtQuantExecutor
from zstock.order_management.orders import OrderGenerator, TradeSettlement
from zstock.order_management.pipeline import OrderManagementPipeline
from zstock.order_management.timing import ExecutionStrategy
from test.order_management.test.conftest import FakeQMT


def _pipe(price_map, fake_db, capital=10_000_000, reconcile_after_execution=True,
          settle_poll_rounds=2):
    exe = XtQuantExecutor(
        qmt_util=FakeQMT(price_map, positions=[], capital=capital),
        allow_mock=True,
    )
    exe._db_service = fake_db
    return OrderManagementPipeline(
        order_generator=OrderGenerator(),
        xtquant_executor=exe,
        trade_settlement=TradeSettlement(),
        execution_strategy=ExecutionStrategy(twap_interval_seconds=0, settle_poll_rounds=0),
        allow_mock=True,
        database_service=fake_db,
        settle_poll_rounds=settle_poll_rounds,
        reconcile_after_execution=reconcile_after_execution,
    )


@pytest.mark.asyncio
async def test_pipeline_all_submits_fail(
    target_holdings, real_price_map, fake_db, initial_capital, monkeypatch
):
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)

    async def _fail(order):
        return None

    monkeypatch.setattr(pipe._xtquant_executor, "submit_order", _fail)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "failed"
    assert out["statistics"]["orders_failed"] >= 1


@pytest.mark.asyncio
async def test_pipeline_generate_exception(
    target_holdings, real_price_map, fake_db, initial_capital, monkeypatch
):
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)

    def boom(*a, **k):
        raise RuntimeError("gen boom")

    monkeypatch.setattr(pipe._order_generator, "generate_orders", boom)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "failed"
    assert "boom" in out["error"]


@pytest.mark.asyncio
async def test_pipeline_surfaces_internal_generate_orders_exception_not_no_orders(
    target_holdings, real_price_map, fake_db, initial_capital, monkeypatch
):
    """2026-12-14 修复claim 5：之前 generate_orders 内部真的抛异常（走的是
    方法自己的 try/except，不是上面那个monkeypatch整个方法替换掉的场景）
    和"目标已对齐不需要下单"一样返回[]，调用方只能看到status=no_orders，
    和真正算单崩溃的场景分不清。这里不替换整个方法，只让方法内部真实走到
    的一个依赖（_row_to_volume）抛异常，验证 generate_orders 自己的
    except块捕获之后，pipeline.py 能从 last_generation_error 读出来、
    正确标成 failed 而不是 no_orders。"""
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)

    def boom(row, price_map, total_capital):
        raise RuntimeError("row_to_volume boom")

    monkeypatch.setattr(OrderGenerator, "_row_to_volume", staticmethod(boom))
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "failed"
    assert "row_to_volume boom" in out["error"]
    assert pipe._order_generator.last_generation_error is not None


@pytest.mark.asyncio
async def test_pipeline_no_orders_when_genuinely_aligned_not_misreported_as_failed(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """反向确认：真的没有订单要生成（目标已对齐）时，last_generation_error
    应该是 None，状态仍然是 no_orders，不能被上面那条修复误伤成 failed。"""
    row = target_holdings.iloc[0]
    code = str(row["code"])
    lots = OrderGenerator().lots_from_positions(
        pd.DataFrame([{"code": code, "weight": float(row["weight"])}]),
        real_price_map,
        initial_capital,
    )
    vol = int(lots.iloc[0]["volume"])
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    from test.order_management.test.conftest import make_position

    pipe._xtquant_executor._qmt_util._positions = [make_position(code, vol, real_price_map[code])]
    target = pd.DataFrame([{"code": code, "weight": float(row["weight"])}])
    out = await pipe.execute_full_pipeline(
        target,
        current_positions=pd.DataFrame([{"stock_code": code, "volume": vol}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "no_orders"
    assert pipe._order_generator.last_generation_error is None


@pytest.mark.asyncio
async def test_empty_broker_positions_rejected_when_account_implies_holdings(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """2026-12-14 修复claim 1：券商持仓查询返回空列表，但账户现金明显少于
    总资产（意味着账户认为自己持有非现金资产）——这两者矛盾，大概率是持仓
    查询静默降级，不是真的空仓，必须拒绝，不能按空仓生成全量买单。"""
    from types import SimpleNamespace

    class InconsistentQMT(FakeQMT):
        def get_account_info(self):
            # 总资产 1000 万，现金只有 100 万——意味着账户认为自己持有
            # 900 万非现金资产，但 get_positions() 却返回空列表。
            return SimpleNamespace(cash=1_000_000.0, total_value=10_000_000.0, frozen_cash=0.0)

    exe = XtQuantExecutor(
        qmt_util=InconsistentQMT(real_price_map, positions=[], capital=initial_capital),
        allow_mock=True,
    )
    exe._db_service = fake_db
    pipe = OrderManagementPipeline(
        order_generator=OrderGenerator(),
        xtquant_executor=exe,
        trade_settlement=TradeSettlement(),
        execution_strategy=ExecutionStrategy(twap_interval_seconds=0, settle_poll_rounds=0),
        allow_mock=True,
        database_service=fake_db,
    )
    out = await pipe.execute_full_pipeline(
        target_holdings, trade_date="2024-01-02", price_map=real_price_map,
    )
    assert out["status"] == "failed"
    assert "静默降级" in out["error"]


@pytest.mark.asyncio
async def test_empty_broker_positions_accepted_when_cash_matches_total(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """现金和总资产一致（真正的全现金账户）时，空持仓列表应该照常被接受为
    真空仓，不应该被这条交叉验证误伤。"""
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] in {"success", "failed", "partial"}
    assert "静默降级" not in (out.get("error") or "")


@pytest.mark.asyncio
async def test_pipeline_codes_from_frame_edges():
    assert OrderManagementPipeline._codes_from_frame(None) == []
    assert OrderManagementPipeline._codes_from_frame(pd.DataFrame()) == []
    assert OrderManagementPipeline._codes_from_frame(
        pd.DataFrame({"code": ["603201", None, ""]})
    ) == ["603201"]


# ---------- 2026-12-17：早盘定点只判定提交结果，不做成交对账 ----------
@pytest.mark.asyncio
async def test_pipeline_skip_reconciliation_uses_submission_as_status(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """FakeQMT 提交后持仓仍为空（模拟刚报单还没成交）：关掉对账时应按委托
    提交结果判 success，对账状态标 skipped，不再被改写成 failed。"""
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital,
                 reconcile_after_execution=False)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "success"
    assert out["statistics"]["orders_submitted"] >= 1
    assert out["statistics"]["reconciliation_status"] == "skipped"
    assert out["results"]["reconciliation"]["status"] == "skipped"
    assert not out.get("error")


@pytest.mark.asyncio
async def test_pipeline_default_reconciliation_still_flags_drift(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """对照组：默认（订单页等调用方）保留对账口径，同样的持仓偏差仍标 failed。"""
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital,
                 settle_poll_rounds=0)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "failed"
    assert out["statistics"]["reconciliation_status"] == "error"


@pytest.mark.asyncio
async def test_pipeline_skip_reconciliation_still_fails_on_submit_errors(
    target_holdings, real_price_map, fake_db, initial_capital, monkeypatch
):
    """关掉对账不等于放弃提交失败判定：全部提交失败仍须 failed。"""
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital,
                 reconcile_after_execution=False)

    async def _fail(order):
        return None

    monkeypatch.setattr(pipe._xtquant_executor, "submit_order", _fail)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "failed"
    assert out["statistics"]["orders_failed"] >= 1


@pytest.mark.asyncio
async def test_pipeline_no_orders_skip_reconciliation(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """目标已对齐、无订单可生成时，关掉对账同样返回 skipped 而不是 error。"""
    row = target_holdings.iloc[0]
    code = str(row["code"])
    lots = OrderGenerator().lots_from_positions(
        pd.DataFrame([{"code": code, "weight": float(row["weight"])}]),
        real_price_map,
        initial_capital,
    )
    vol = int(lots.iloc[0]["volume"])
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital,
                 reconcile_after_execution=False)
    from test.order_management.test.conftest import make_position

    pipe._xtquant_executor._qmt_util._positions = [make_position(code, vol, real_price_map[code])]
    target = pd.DataFrame([{"code": code, "weight": float(row["weight"])}])
    out = await pipe.execute_full_pipeline(
        target,
        current_positions=pd.DataFrame([{"stock_code": code, "volume": vol}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "no_orders"
    assert out["statistics"]["reconciliation_status"] == "skipped"
    assert out["results"]["reconciliation"] == {"status": "skipped"}


@pytest.mark.asyncio
async def test_pipeline_all_reused_is_success_not_failed(
    target_holdings, real_price_map, fake_db, initial_capital, monkeypatch
):
    """幂等重跑：全部命中已有委托（submitted=0, reused>0）不能误判 failed。"""
    from zstock.order_management.broker import _submit_reused

    pipe = _pipe(real_price_map, fake_db, capital=initial_capital,
                 reconcile_after_execution=False)

    async def _reuse(order):
        _submit_reused.set(True)
        return -1  # 复用的桥队列序号，不是新提交

    monkeypatch.setattr(pipe._xtquant_executor, "submit_order", _reuse)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] == "success"
    assert out["statistics"]["orders_submitted"] == 0
    assert out["statistics"]["orders_reused"] >= 1

