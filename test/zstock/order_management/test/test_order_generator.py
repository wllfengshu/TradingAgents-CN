"""订单生成：目标来自 2024-01-02 真实截面优化结果，价格来自当日收盘。"""

import pandas as pd
import pytest

from zstock.order_management.orders import OrderGenerator


def test_empty_target_returns_no_orders():
    gen = OrderGenerator()
    assert gen.generate_orders(pd.DataFrame()) == []


def test_weight_to_lots_from_real_holdings(target_holdings, real_price_map, initial_capital):
    gen = OrderGenerator()
    orders = gen.generate_orders(
        target_holdings,
        current_positions=pd.DataFrame(),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
    )
    assert orders
    buys = [o for o in orders if o.direction == "buy"]
    assert len(buys) == len(target_holdings)
    for o in buys:
        assert o.volume >= 100
        assert o.volume % 100 == 0
        assert o.stock_code in set(target_holdings["code"].astype(str))
        px = real_price_map[o.stock_code]
        w = float(target_holdings.loc[target_holdings["code"].astype(str) == o.stock_code, "weight"].iloc[0])
        expected = int((initial_capital * w) / px) // 100 * 100
        assert o.volume == expected
        # 订单落库前就带上生成时的快照价，供订单列表展示；提交阶段再按
        # 集合竞价/涨跌停策略重定价，不影响这里记录的快照。
        assert o.price == px
        assert o.to_dict()["price"] == px
        assert o.to_dict()["trade_date"] == "2024-01-02"


def test_generate_orders_logs_each_order_detail(
    target_holdings, real_price_map, initial_capital, caplog
):
    """生成的每笔订单都要逐笔落日志，不能只打"共 N 个"概要。"""
    import logging

    gen = OrderGenerator()
    with caplog.at_level(logging.INFO, logger="zstock.order_management.orders"):
        orders = gen.generate_orders(
            target_holdings,
            current_positions=pd.DataFrame(),
            trade_date="2024-01-02",
            price_map=real_price_map,
            total_capital=initial_capital,
        )
    assert orders
    assert "订单生成完成" in caplog.text
    # 每笔订单的 code / 方向 / 数量都要出现在日志里
    for o in orders:
        assert o.stock_code in caplog.text
    assert "  订单 " in caplog.text
    assert "buy" in caplog.text


def test_missing_price_skips_without_flatten(target_holdings, real_price_map, initial_capital):
    code = str(target_holdings["code"].iloc[0])
    priced = {k: v for k, v in real_price_map.items() if k != code}
    assert priced, "至少还要留一只有价标的"
    gen = OrderGenerator()
    orders = gen.generate_orders(
        target_holdings,
        current_positions=pd.DataFrame([{"stock_code": code, "volume": 500}]),
        trade_date="2024-01-02",
        price_map=priced,
        total_capital=initial_capital,
    )
    skipped_sells = [o for o in orders if o.stock_code == code]
    assert skipped_sells == []
    bought = {o.stock_code for o in orders if o.direction == "buy"}
    assert code not in bought
    assert bought


def test_missing_capital_skips_weight_rows(target_holdings, real_price_map):
    gen = OrderGenerator()
    orders = gen.generate_orders(
        target_holdings,
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=None,
    )
    assert orders == []


def test_sell_codes_not_in_target(target_holdings, real_price_map, initial_capital):
    leftover = "600000"
    leftover_px = 8.12
    gen = OrderGenerator()
    orders = gen.generate_orders(
        target_holdings,
        current_positions=pd.DataFrame([{"code": leftover, "volume": 800}]),
        trade_date="2024-01-02",
        price_map={**real_price_map, leftover: leftover_px},
        total_capital=initial_capital,
    )
    sells = [o for o in orders if o.direction == "sell"]
    assert any(o.stock_code == leftover and o.volume == 800 for o in sells)


def test_adjust_down_and_up(real_price_map, initial_capital):
    code = next(iter(real_price_map))
    px = real_price_map[code]
    target = pd.DataFrame([{"code": code, "weight": 0.10}])
    gen = OrderGenerator()
    target_vol = int((initial_capital * 0.10) / px) // 100 * 100
    assert target_vol >= 200
    down = gen.generate_orders(
        target,
        current_positions=pd.DataFrame([{"stock_code": code, "volume": target_vol + 300}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
    )
    assert len(down) == 1
    assert down[0].direction == "sell"
    assert down[0].volume == 300

    up = OrderGenerator().generate_orders(
        target,
        current_positions=pd.DataFrame([{"stock_code": code, "volume": target_vol - 200}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
    )
    assert len(up) == 1
    assert up[0].direction == "buy"
    assert up[0].volume == 200


def test_target_shares_preferred_over_weight(real_price_map):
    code = next(iter(real_price_map))
    gen = OrderGenerator()
    orders = gen.generate_orders(
        pd.DataFrame([{"code": code, "weight": 0.99, "target_shares": 400}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=10_000_000,
    )
    assert len(orders) == 1
    assert orders[0].volume == 400


def test_update_export_and_get_orders(target_holdings, real_price_map, initial_capital):
    gen = OrderGenerator()
    orders = gen.generate_orders(
        target_holdings,
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
    )
    oid = orders[0].order_id
    assert gen._get_orders(oid)[0].order_id == oid
    assert gen._get_orders("missing") == []
    assert gen._update_order_status(oid, "filled", filled_volume=100, filled_price=12.3)
    assert not gen._update_order_status("missing", "filled")
    df = gen._export_orders("dataframe")
    assert not df.empty
    assert isinstance(gen._export_orders("list"), list)
    assert oid in gen._export_orders("dict")
    assert gen._export_orders("xml") is None


@pytest.mark.asyncio
async def test_persist_orders(target_holdings, real_price_map, initial_capital, fake_db):
    gen = OrderGenerator()
    orders = gen.generate_orders(
        target_holdings,
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
    )
    assert await OrderGenerator.persist_orders(orders, fake_db)
    assert len(fake_db.inserted) == len(orders)
    assert await OrderGenerator.persist_orders([], fake_db)


@pytest.mark.asyncio
async def test_persist_orders_extra_fields_only_on_insert(
    target_holdings, real_price_map, initial_capital, fake_db
):
    """补跑标记（qmt_submitted=False/source=backfill/trade_date）走 $setOnInsert：
    只在首次落库写入，绝不覆盖已被真实提交改写过的委托文档（pending + xt_order_id）。
    定时/立即跑不传 extra_fields，文档字段与改动前完全一致。
    """
    gen = OrderGenerator()
    orders = gen.generate_orders(
        target_holdings, trade_date="2024-01-02",
        price_map=real_price_map, total_capital=initial_capital,
    )
    # 先按真实链路落库并模拟已被 QMT 提交改写
    assert await OrderGenerator.persist_orders(orders, fake_db)
    for o in orders:
        fake_db.store[o.order_id]["status"] = "pending"
        fake_db.store[o.order_id]["xt_order_id"] = "xt-123"

    extra = {"qmt_submitted": False, "source": "backfill", "trade_date": "2024-01-02"}
    assert await OrderGenerator.persist_orders(orders, fake_db, extra_fields=extra)
    for o in orders:
        doc = fake_db.store[o.order_id]
        assert doc["status"] == "pending", "补跑标记不得把已提交委托改回 created"
        assert doc["xt_order_id"] == "xt-123"
        # $setOnInsert 不覆盖已有文档：source 保持原值，未写入补跑标记
        assert doc.get("source") != "backfill"
        assert "qmt_submitted" not in doc

    # 全新订单带 extra_fields 落库时，标记要写进去
    another = gen.generate_orders(
        target_holdings, trade_date="2024-01-03",
        price_map=real_price_map, total_capital=initial_capital,
    )
    assert await OrderGenerator.persist_orders(another, fake_db, extra_fields=extra)
    for o in another:
        doc = fake_db.store[o.order_id]
        assert doc["status"] == "created"
        assert doc["source"] == "backfill" and doc["qmt_submitted"] is False


@pytest.mark.asyncio
async def test_persist_orders_returns_false_on_db_error(
    target_holdings, real_price_map, initial_capital, monkeypatch
):
    """落库异常必须返回 False，由 pipeline 收口拒绝提交，避免未记账的委托。"""
    from zstock.data_management.stores import order_store

    async def _boom(order_id, doc):
        raise RuntimeError("storage down")

    monkeypatch.setattr(order_store, "insert_order_if_absent", _boom)
    orders = OrderGenerator().generate_orders(
        target_holdings, trade_date="2024-01-02",
        price_map=real_price_map, total_capital=initial_capital,
    )
    assert await OrderGenerator.persist_orders(orders, None) is False


def test_normalize_requires_code_column():
    with pytest.raises(KeyError):
        OrderGenerator._normalize_positions_df(pd.DataFrame([{"volume": 100}]))


def test_lots_from_positions_skips_unpriced(target_holdings, real_price_map, initial_capital):
    gen = OrderGenerator()
    lots = gen.lots_from_positions(target_holdings, real_price_map, initial_capital)
    assert not lots.empty
    assert set(lots.columns) >= {"stock_code", "volume"}
    assert (lots["volume"] >= 100).all()
    skipped = gen.lots_from_positions(
        pd.DataFrame([{"code": str(target_holdings["code"].iloc[0]), "weight": 0.2}]),
        {},
        initial_capital,
    )
    assert skipped.empty


def test_hard_weight_cap_blocks_oversized_stock_weight(real_price_map, initial_capital):
    """2026-12-12 新增：下单前硬顶，独立于策略层自己的权重上限——即便策略层
    算出一个超过 10% 的权重（模拟策略层的 bug），执行层也要把它砍到 10%，
    而不是把超出的部分重新分配给别的标的。"""
    code = next(iter(real_price_map))
    gen = OrderGenerator()
    orders = gen.generate_orders(
        pd.DataFrame([{"code": code, "weight": 0.60}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
    )
    assert len(orders) == 1
    px = real_price_map[code]
    expected = int((initial_capital * 0.10) / px) // 100 * 100
    assert orders[0].volume == expected


def test_hard_weight_cap_uses_wider_etf_cap_for_industry_etf(real_price_map, initial_capital):
    """行业 ETF 用更宽的 20% 硬顶，不是股票的 10%。"""
    gen = OrderGenerator()
    price_map = dict(real_price_map)
    price_map["512010"] = 1.5  # 医药 ETF，行业轮动池成员
    orders = gen.generate_orders(
        pd.DataFrame([{"code": "512010", "weight": 0.35}]),
        trade_date="2024-01-02",
        price_map=price_map,
        total_capital=initial_capital,
    )
    assert len(orders) == 1
    expected = int((initial_capital * 0.20) / 1.5) // 100 * 100
    assert orders[0].volume == expected


def test_hard_weight_cap_leaves_within_cap_rows_untouched(real_price_map, initial_capital):
    """没超限的行原样保留，不受这道检查影响。"""
    code = next(iter(real_price_map))
    gen = OrderGenerator()
    orders = gen.generate_orders(
        pd.DataFrame([{"code": code, "weight": 0.08}]),
        trade_date="2024-01-02",
        price_map=real_price_map,
        total_capital=initial_capital,
    )
    assert len(orders) == 1
    px = real_price_map[code]
    expected = int((initial_capital * 0.08) / px) // 100 * 100
    assert orders[0].volume == expected
