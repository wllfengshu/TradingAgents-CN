"""strategy_store：用 FakeMongo + 真实 strategy_params 模板测 CRUD。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from zstock.common.config.strategy_config import load_strategy_params
from zstock.data_management import strategy_store as ss
from test.zstock.data_management.test.conftest import FakeMongoDB


@pytest.fixture
def db():
    return FakeMongoDB()


def test_serialize_marks_naive_datetime_as_utc():
    """FakeMongoDB 不做真实 BSON 往返，不会丢时区信息，测不出这个坑：
    真实 Motor/PyMongo 默认把 BSON datetime 读回成不带 tzinfo 的 naive
    datetime（即使写入时是 UTC），isoformat() 直接转会丢掉"这是 UTC"的
    标记，前端按本地时区解析就会整体偏移 8 小时（2026-12-09 用户反馈的
    "订单模块时间差8小时"根因）。这里直接构造一个 naive datetime 模拟
    真实 Mongo 读回的样子，断言序列化结果带着 UTC 偏移量。
    """
    naive = datetime(2026, 11, 15, 4, 49, 19, 729000)  # 模拟 Motor 读回的 naive datetime
    assert naive.tzinfo is None
    out = ss._serialize({"created_at": naive, "updated_at": naive, "name": "x"})
    assert out["created_at"] == "2026-11-15T04:49:19.729000+00:00"
    assert out["updated_at"] == "2026-11-15T04:49:19.729000+00:00"

    # 已经带时区的 datetime（比如内存里刚创建、还没走过 Mongo 往返的）不应被篡改。
    aware = datetime(2026, 11, 15, 4, 49, 19, tzinfo=timezone.utc)
    out2 = ss._serialize({"created_at": aware})
    assert out2["created_at"] == aware.isoformat()


def test_count_active_factors_and_template():
    params = load_strategy_params()
    n = ss.count_active_factors(params.get("active_factors"))
    assert n > 0
    assert ss.count_active_factors(None) == 0
    assert ss.count_active_factors({"sector": "bad"}) == 0
    # 旧 momentum/reversal 嵌套结构不再兼容，取不到因子
    assert ss.count_active_factors(
        {"sector": {"momentum": [{"field": "f_x", "weight": 1.0}]}}
    ) == 0
    tpl = ss.default_template_params()
    assert tpl["final_score"]["top_k"] == params["final_score"]["top_k"]
    tpl["final_score"]["top_k"] = 99
    assert load_strategy_params()["final_score"]["top_k"] != 99


@pytest.mark.asyncio
async def test_strategy_crud_lifecycle(db):
    await ss.ensure_strategy_indexes(db)
    created = await ss.create_strategy(
        db,
        name="ut-overnight",
        description="真实参数模板",
        active_factors={"sector": [{"field": "f_x", "weight": 1.0}]},
        backtest={"start_date": "2024-01-02", "end_date": "2024-01-16"},
    )
    assert created["name"] == "ut-overnight"
    assert created["id"]
    assert created["params"]["strategy_name"] == "ut-overnight"
    assert created["params"]["active_factors"]["sector"][0]["field"] == "f_x"
    assert created["params"]["backtest"]["start_date"] == "2024-01-02"

    listed = await ss.list_strategies(db)
    assert listed
    assert "params" not in listed[0]
    assert listed[0]["factor_summary"]["sector"] == {"default": 1}

    got = await ss.get_strategy(db, created["id"])
    assert got["params"]["description"] == "真实参数模板"

    updated = await ss.update_strategy(
        db,
        created["id"],
        name="ut-overnight-2",
        description="updated",
        active_factors={"dragon": []},
        backtest={"end_date": "2024-02-01"},
    )
    assert updated["name"] == "ut-overnight-2"
    assert updated["params"]["active_factors"]["dragon"] == []
    assert updated["params"]["backtest"]["end_date"] == "2024-02-01"

    full = await ss.update_strategy(
        db,
        created["id"],
        params={"strategy_name": "full", "active_factors": {}, "version": "ut"},
    )
    assert full["params"]["version"] == "ut"

    assert await ss.get_strategy(db, "000000000000000000000000") is None
    assert await ss.delete_strategy(db, created["id"]) is True
    assert await ss.get_strategy(db, created["id"]) is None
    assert await ss.delete_strategy(db, created["id"]) is False


@pytest.mark.asyncio
async def test_operator_layers_are_preserved(db):
    """ETF 轮动 / 低波策略因子是扁平序列算子层，保存截面因子时不能被丢掉。

    策略详情页要展示 etf/low 两层；前端编辑器只动截面三层，
    create/update 的合并与列表摘要都要带上这两层（各层统一扁平 list）。
    """
    etf = [{"field": "etf_mom", "polarity": "positive", "role": "动量门槛"}]
    low = [
        {"field": "low_dual_ma_trend", "polarity": "positive", "role": "双均线"},
        {"field": "low_gold_sleeve_ok", "polarity": "positive", "role": "黄金档"},
    ]
    created = await ss.create_strategy(
        db,
        name="ut-operator-layers",
        active_factors={
            "sector": [{"field": "f_x", "weight": 1.0}],
            "etf": etf,
            "low": low,
        },
    )
    af = created["params"]["active_factors"]
    assert af["etf"] == etf
    assert af["low"] == low

    listed = await ss.list_strategies(db)
    assert listed[0]["factor_summary"]["etf"] == {"default": 1}
    assert listed[0]["factor_summary"]["low"] == {"default": 2}

    # 只改截面层，序列算子层应原样保留
    updated = await ss.update_strategy(
        db,
        created["id"],
        active_factors={"dragon": [{"field": "f_y", "weight": 1.0}]},
    )
    assert updated["params"]["active_factors"]["etf"] == etf
    assert updated["params"]["active_factors"]["low"] == low

    # 显式写回算子层也要生效
    new_low = [{"field": "low_gold_sleeve_ok", "polarity": "positive", "role": "新"}]
    updated2 = await ss.update_strategy(
        db, created["id"], active_factors={"low": new_low}
    )
    assert updated2["params"]["active_factors"]["low"] == new_low
    # 只有算子层时不能通过"至少选一个打分因子"的校验
    assert ss.count_active_factors({"etf": etf, "low": low}) == 0


@pytest.mark.asyncio
async def test_backtest_records(db):
    strat = await ss.create_strategy(db, name="bt-host")
    rec = await ss.create_backtest_record(
        db,
        strategy_id=strat["id"],
        start_date="2024-01-02",
        end_date="2024-01-16",
        job_id="job-1",
    )
    assert rec["status"] == "running"
    assert rec["strategy_id"] == strat["id"]

    finished = await ss.finish_backtest_record(
        db,
        rec["id"],
        status="ok",
        metrics={"sharpe": 1.2},
        equity=[{"date": "2024-01-02", "equity": 1.0}],
    )
    assert finished["status"] == "ok"
    assert finished["metrics"]["sharpe"] == 1.2
    assert finished["equity"]

    got = await ss.get_backtest(db, rec["id"])
    assert got["job_id"] == "job-1"
    listed = await ss.list_backtests(db, strategy_id=strat["id"])
    assert listed
    assert "equity" not in listed[0]
