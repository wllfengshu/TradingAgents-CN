"""自适应再平衡：2026-12-26（1.38.7）起策略配置已删除 adaptive_rebalance 段，
关闭状态由代码默认（缺失段→enabled=False）保证；下面验证解析函数本身并确认生产配置确实没有该段。"""

from zstock.strategy_management.script.backtester import Backtester


def test_disabled_returns_default(strategy_params):
    assert "adaptive_rebalance" not in strategy_params
    cfg = {"enabled": False, "default_freq": 10, "min_freq": 10, "max_freq": 10}
    assert Backtester._resolve_rebalance_freq(cfg, default_freq=5) == 5
    assert Backtester._resolve_rebalance_freq(None, default_freq=5) == 5


def test_production_rebalance_is_daily(strategy_params):
    """生产按日评估：rebalance_freq=1、自适应关闭、rebalance_every_days=0 不覆盖。

    2026-12-14 变更：原用例断言"大约两周调一次"（adaptive enabled + min_freq=10），
    但用户确认生产语义是每日评估——唯一的持有约束是行业 ETF 最短持有 2 天
    （book_regime.industry_min_hold_days），股票没有最短持有。
    """
    assert int(strategy_params["backtest"]["rebalance_freq"]) == 1
    # 1.38.7：adaptive_rebalance / rebalance_every_days 两个未使用的键已删，
    # 缺失即按关闭/不覆盖处理
    assert "adaptive_rebalance" not in strategy_params
    assert "rebalance_every_days" not in strategy_params["book_regime"]
    # 自适应关闭时频率直接落到 default_freq（即 rebalance_freq=1 → 每日）
    assert (
        Backtester._resolve_rebalance_freq(
            strategy_params.get("adaptive_rebalance"), default_freq=1
        )
        == 1
    )


def test_clamp_to_min_max(strategy_params):
    cfg = {
        "enabled": True,
        "default_freq": 10,
        "min_freq": 10,
        "max_freq": 10,
        "by_market_grade": {"yellow": 1},
    }
    # 这条只验证"按 regime/灯色取值后再夹到 min/max"的算法本身，
    # 与生产是否开启自适应无关。
    freq = Backtester._resolve_rebalance_freq(
        cfg, market_grade="yellow", default_freq=5
    )
    assert freq == int(cfg["min_freq"])
