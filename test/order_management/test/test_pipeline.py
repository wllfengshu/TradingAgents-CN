"""执行管道：注入纸面 QMT / FakeDB，目标持仓来自真实截面。"""

import pandas as pd
import pytest

from zstock.order_management.timing import ExecutionStrategy
from zstock.order_management.orders import OrderGenerator, TradeSettlement
from zstock.order_management.pipeline import OrderManagementPipeline
from zstock.order_management.broker import XtQuantExecutor
from test.order_management.test.conftest import FakeQMT, make_position


def _pipe(price_map, fake_db, positions=None, capital=10_000_000, allow_mock=True, mock_mode=None):
    gen = OrderGenerator()
    exe = XtQuantExecutor(
        qmt_util=FakeQMT(price_map, positions=positions or [], capital=capital),
        allow_mock=allow_mock,
    )
    exe._db_service = fake_db
    if mock_mode is not None:
        exe.mock_mode = mock_mode
    return OrderManagementPipeline(
        order_generator=gen,
        xtquant_executor=exe,
        trade_settlement=TradeSettlement(),
        execution_strategy=ExecutionStrategy(twap_interval_seconds=0, settle_poll_rounds=0),
        allow_mock=allow_mock,
        database_service=fake_db,
    )


@pytest.mark.asyncio
async def test_empty_target_is_no_target(real_price_map, fake_db):
    pipe = _pipe(real_price_map, fake_db)
    out = await pipe.execute_full_pipeline(pd.DataFrame())
    assert out["status"] == "no_target"


@pytest.mark.asyncio
async def test_mock_without_allow_is_failed(real_price_map, fake_db, target_holdings):
    pipe = _pipe(real_price_map, fake_db, allow_mock=False, mock_mode=True)
    out = await pipe.execute_full_pipeline(target_holdings, trade_date="2024-01-02")
    assert out["status"] == "failed"
    assert "Mock" in out["error"]


@pytest.mark.asyncio
async def test_closed_market_refuses_submit(target_holdings, real_price_map, fake_db, initial_capital):
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="closed",
    )
    assert out["status"] == "failed"
    assert "关闭" in out["error"] or "午休" in out["error"]
    # 2026-12-10 修复：订单生成那一步已经把这批订单按 created 落库了；收市后
    # 拒绝提交不能让它们永远停在 created——订单列表里会分不出"马上要提交"和
    # "这批已经死了、今天不会再提交"。这里要落库成 rejected 并带上原因。
    assert fake_db.store, "订单应该已经落库"
    for doc in fake_db.store.values():
        assert doc["status"] == "rejected"
        assert "关闭" in doc.get("reject_reason", "") or "午休" in doc.get("reject_reason", "")


@pytest.mark.asyncio
async def test_twap_happy_path_from_empty_broker(target_holdings, real_price_map, fake_db, initial_capital):
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] in {"success", "failed"}
    assert out["statistics"]["orders_generated"] >= 1
    assert out["statistics"]["orders_submitted"] >= 1


@pytest.mark.asyncio
async def test_no_orders_when_already_aligned(target_holdings, real_price_map, fake_db, initial_capital):
    row = target_holdings.iloc[0]
    code = str(row["code"])
    lots = OrderGenerator().lots_from_positions(
        pd.DataFrame([{"code": code, "weight": float(row["weight"])}]),
        real_price_map,
        initial_capital,
    )
    vol = int(lots.iloc[0]["volume"])
    pipe = _pipe(
        real_price_map,
        fake_db,
        positions=[make_position(code, vol, real_price_map[code])],
        capital=initial_capital,
    )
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


@pytest.mark.asyncio
async def test_session_sells_on_profit_giveback_and_buys_back_at_close(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """浮盈保护端到端：盘中先涨够激活线（不卖），再从峰值回撤够给回线才卖，
    14:50 按目标权重买回来。

    2026-12-08 起日内只剩浮盈保护，删掉了"持仓回撤"/"日内回撤"这两个无差别止损
    （intraday_backtest.py 实测证明它们净拖累收益、不防回撤），所以这里不能再靠
    一次性大跌触发卖出，要先让它涨到激活浮盈保护，再回撤给回线。2026-12-09 又
    实测过"当天不买回、交给次日调仓"这个变体：两年回测比当天买回差 6pp+，所以
    当天买回保留了下来，这里要验证买回确实发生。
    """
    from datetime import datetime

    row = target_holdings.iloc[0]
    code = str(row["code"])
    lots = OrderGenerator().lots_from_positions(
        pd.DataFrame([{"code": code, "weight": float(row["weight"])}]),
        real_price_map,
        initial_capital,
    )
    vol = int(lots.iloc[0]["volume"])
    px = real_price_map[code]
    pipe = _pipe(
        real_price_map,
        fake_db,
        positions=[make_position(code, vol, px)],
        capital=initial_capital,
    )
    target = pd.DataFrame([{"code": code, "weight": float(row["weight"])}])

    async def _noop(_seconds):
        return None

    def _prices_at(now):
        # 09:30 开盘；10:00 涨 8%（超过默认激活线 5%，先武装浮盈保护，不卖）；
        # 10:05 从峰值回撤到只剩 3%（回撤 (1.08-1.03)/1.08≈4.6%，超过给回线 4%，触发卖出）；
        # 14:50 收盘前按目标权重买回来。
        if now == datetime(2024, 1, 2, 10, 0):
            return {code: px * 1.08}
        if now == datetime(2024, 1, 2, 10, 5):
            return {code: px * 1.03}
        return {code: px}

    out = await pipe.run_session(
        target,
        current_positions=pd.DataFrame([{"stock_code": code, "volume": vol}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
        clocks=[
            datetime(2024, 1, 2, 9, 30),
            datetime(2024, 1, 2, 10, 0),
            datetime(2024, 1, 2, 10, 5),
            datetime(2024, 1, 2, 14, 50),
        ],
        prices_at=_prices_at,
        sleeper=_noop,
    )
    sells = [a for a in out["intraday"] if a.get("action") == "sell" and a.get("code") == code]
    buys = [a for a in out["intraday"] if a.get("action") == "buy" and a.get("code") == code]
    assert sells
    assert sells[0]["reason"] == "盈利回撤"
    assert buys
    assert buys[0]["reason"] == "尾盘买回"
    assert out["open"]["status"] == "no_orders"


@pytest.mark.asyncio
async def test_run_session_checks_abort_between_ticks(
    monkeypatch, target_holdings, real_price_map, fake_db, initial_capital
):
    """2026-12-11 新增：run_session 的 tick 循环会一直跑到 15:00（真实下单
    场景下是几个小时），之前完全不检查 web/backend/job_store 的终止标记——
    点"终止"只会弹出"终止中，等待当前批次结束后停止"，但没有任何代码会真的
    停下来。这里用一个假的 check_job_aborted，在第 2 次被调用时抛出，验证
    循环确实在第 2 个 tick 就停了，不会把全部 clocks 跑完。"""
    import types
    from datetime import datetime

    row = target_holdings.iloc[0]
    code = str(row["code"])
    target = pd.DataFrame([{"code": code, "weight": float(row["weight"])}])
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)

    async def _noop(_seconds):
        return None

    calls = {"n": 0}

    def _fake_check_job_aborted():
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("已手动终止")

    fake_module = types.ModuleType("web.backend.job_store")
    fake_module.check_job_aborted = _fake_check_job_aborted
    monkeypatch.setitem(__import__("sys").modules, "web.backend.job_store", fake_module)

    with pytest.raises(RuntimeError, match="已手动终止"):
        await pipe.run_session(
            target,
            current_positions=pd.DataFrame(),
            trade_date="2024-01-02",
            price_map=real_price_map,
            total_capital=initial_capital,
            strategy="closed",
            clocks=[
                datetime(2024, 1, 2, 9, 30),
                datetime(2024, 1, 2, 9, 35),
                datetime(2024, 1, 2, 9, 40),
                datetime(2024, 1, 2, 9, 45),
            ],
            sleeper=_noop,
        )
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_default_prices_at_covers_held_and_target_codes(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """2026-12-10 新增：run_session 不传 prices_at 时的默认行情源。之前这个
    参数没有默认值，生产没有任何入口会手写一个取行情的回调喂给它，是
    intraday.py 这套风控（浮盈保护/14:00重挂/14:50撤单买回）一直没接入
    生产的直接原因。默认实现只覆盖当前持仓+今天目标代码（IntradayBook
    真正用得到价格的范围），这里验证它返回的价格和券商行情一致、且不会
    把没持有也不是目标的代码带进来。"""
    held_code = str(target_holdings.iloc[0]["code"])
    other_code = str(target_holdings.iloc[1]["code"]) if len(target_holdings) > 1 else held_code
    px = real_price_map[held_code]
    pipe = _pipe(
        real_price_map,
        fake_db,
        positions=[make_position(held_code, 100, px)],
        capital=initial_capital,
    )
    target = pd.DataFrame([{"code": held_code, "weight": 0.1}])
    pipe._intraday = None
    from zstock.order_management.intraday import IntradayBook

    pipe._intraday = IntradayBook()
    pipe._arm_intraday(target, real_price_map, "2024-01-02")

    prices = pipe._default_prices_at(None)
    assert prices.get(held_code) == pytest.approx(px)
    # 没持有、也不在今天目标里的代码不应该出现在默认行情里。
    if other_code != held_code:
        assert other_code not in prices


@pytest.mark.asyncio
async def test_run_session_without_prices_at_uses_default_feed(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """run_session 省略 prices_at 时不报错，内部用 _default_prices_at 兜底
    （否则生产那个唯一能启动 run_session 的入口，之前就是因为没人愿意手写
    这个回调而一直空着）。"""
    from datetime import datetime

    row = target_holdings.iloc[0]
    code = str(row["code"])
    px = real_price_map[code]
    pipe = _pipe(
        real_price_map,
        fake_db,
        positions=[make_position(code, 100, px)],
        capital=initial_capital,
    )
    target = pd.DataFrame([{"code": code, "weight": float(row["weight"])}])

    async def _noop(_seconds):
        return None

    out = await pipe.run_session(
        target,
        current_positions=pd.DataFrame([{"stock_code": code, "volume": 100}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="twap_buy",
        clocks=[datetime(2024, 1, 2, 9, 30), datetime(2024, 1, 2, 10, 0)],
        sleeper=_noop,
    )
    assert out["status"] in {"success", "failed", "partial", "no_orders"}
    assert "intraday" in out


@pytest.mark.asyncio
async def test_run_session_surfaces_open_failure_error_at_top_level(
    target_holdings, real_price_map, fake_db, initial_capital
):
    """2026-12-10 修复：开盘下单失败（比如收市后点按钮，strategy=closed）时，
    之前 run_session 顶层返回只有 status，没有 error——调用方（web 层把它包成
    job.result.session）读不到具体原因，UI 上只显示"status=failed"，看不出
    是市场关闭还是别的问题。实测过一次：20:44 收市后点"全天下单+风控"，日志
    里明明写着"市场已关闭或午休，拒绝提交订单"，前端提示却是空的。"""
    from datetime import datetime

    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await pipe.run_session(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="closed",
        clocks=[datetime(2024, 1, 2, 20, 44)],
    )
    assert out["status"] == "failed"
    assert out.get("error"), "顶层 result 必须带上失败原因，不能只有 status"
    assert "关闭" in out["error"] or "午休" in out["error"]


@pytest.mark.asyncio
async def test_auction_partial_when_buys_deferred(target_holdings, real_price_map, fake_db, initial_capital):
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
        strategy="auction_sell",
    )
    assert out["status"] in {"partial", "no_orders", "success"}
    if out["status"] == "partial":
        assert out["statistics"]["orders_deferred"] >= 1


@pytest.mark.asyncio
async def test_auto_price_map_and_invalid_capital(target_holdings, real_price_map, fake_db, initial_capital):
    pipe = _pipe(real_price_map, fake_db, capital=initial_capital)
    out = await pipe.execute_full_pipeline(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        total_capital=initial_capital,
        strategy="twap_buy",
    )
    assert out["status"] in {"success", "failed", "partial"}
    broke = _pipe(real_price_map, fake_db, capital=0)
    bad = await broke.execute_full_pipeline(
        target_holdings,
        trade_date="2024-01-02",
        strategy="twap_buy",
    )
    assert bad["status"] == "failed"


@pytest.mark.asyncio
async def test_broker_positions_none_stops(target_holdings, real_price_map, fake_db):
    from test.order_management.test.conftest import FakeQMT

    class NonePos(FakeQMT):
        def get_positions(self):
            return None

    gen = OrderGenerator()
    exe = XtQuantExecutor(qmt_util=NonePos(real_price_map), allow_mock=True)
    exe._db_service = fake_db
    pipe = OrderManagementPipeline(
        order_generator=gen,
        xtquant_executor=exe,
        trade_settlement=TradeSettlement(),
        execution_strategy=ExecutionStrategy(twap_interval_seconds=0, settle_poll_rounds=0),
        allow_mock=True,
        database_service=fake_db,
    )
    out = await pipe.execute_full_pipeline(target_holdings, trade_date="2024-01-02")
    assert out["status"] == "failed"


def test_default_ctor_uses_injected_deps(monkeypatch, real_price_map, fake_db):
    monkeypatch.setattr(
        "zstock.order_management.pipeline.OrderGenerator",
        lambda: OrderGenerator(),
    )
    monkeypatch.setattr(
        "zstock.order_management.pipeline.XtQuantExecutor",
        lambda allow_mock=False: XtQuantExecutor(
            qmt_util=FakeQMT(real_price_map), allow_mock=True
        ),
    )
    pipe = OrderManagementPipeline(allow_mock=True)
    assert pipe._order_generator is not None
    assert pipe._xtquant_executor is not None
