"""run_light_detector：交易日抽取、逐日灯色重放、落盘/绘图与 argparse main。

和 test_run_style_detector.py 同一个模式（两个脚本本来就是同一套结构抄过来
改的，见 run_light_detector.py 顶部注释），只是灯色检测测的是
score_market_from_closes，不是 detect_style。
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from zstock.strategy_management.script import run_light_detector as rld


def test_get_trading_dates_filters_and_missing_col():
    df = pd.DataFrame(
        {
            "trade_date": ["2024-01-01", "2024-01-02", "2024-01-05", "2024-02-01"],
            "close": [1, 2, 3, 4],
        }
    )
    assert rld._get_trading_dates("2024-01-02", "2024-01-05", df) == [
        "2024-01-02",
        "2024-01-05",
    ]
    assert rld._get_trading_dates("2024-01-01", "2024-12-31", pd.DataFrame({"close": [1]})) == []


@pytest.mark.asyncio
async def test_run_detection_preload_window_covers_ma_window_trading_days(monkeypatch):
    """回归测试，锁定和 run_style_detector.py 同一类 bug 不要在这里出现：
    score_market_from_closes 的 ma_window（默认 120）是交易日，不是自然日
    ——120 个交易日垫上周末/节假日要将近 170 自然日。这个脚本从写出来就用
    了 ma_window*1.6+confirm_days+30 的换算公式（不是像 run_style_detector.py
    曾经那样写死 120 自然日），这里只断言预加载窗口本身够宽，不止 120
    自然日，防止以后被改回去。"""
    from datetime import datetime

    captured = {}

    class _QS:
        async def get_ohlcv(self, code, start, end, period="daily"):
            captured["start"] = start
            captured["end"] = end
            # 非空、带 close 列：_run_detection 在 df 为空/缺 close 列时会
            # 直接 raise，这里只关心预加载窗口本身的宽度，给一行占位数据
            # 让它正常跑过 load 这一步，不触发那条无关的异常分支。
            return pd.DataFrame({"trade_date": ["2026-11-27"], "close": [1.0]}), "fixture"

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )

    start_date = "2026-11-27"
    await rld._run_detection(start_date, "2026-12-11", "399300")

    gap_days = (
        datetime.strptime(start_date, "%Y-%m-%d")
        - datetime.strptime(captured["start"], "%Y-%m-%d")
    ).days
    assert gap_days > 150


@pytest.mark.asyncio
async def test_run_detection_replays_light_up_to_each_day(monkeypatch):
    """每个交易日喂给 score_market_from_closes 的收盘切片必须"到那天为止"
    （含当天，不含未来）——这是和生产 pipeline.py 传 index_closes 给它的
    方式完全一致的地方，不能让后面的日子提前"看到"后面的收盘。"""
    dates = pd.bdate_range("2023-10-01", periods=80)
    closes = list(range(1, len(dates) + 1))
    df = pd.DataFrame(
        {
            "trade_date": [d.strftime("%Y-%m-%d") for d in dates],
            "close": closes,
        }
    )

    class _QS:
        async def get_ohlcv(self, code, start, end, period="daily"):
            assert code == "399300"
            return df, "fixture"

    seen_lengths = []

    def _fake_score(closes_upto, *, params=None):
        seen_lengths.append(len(closes_upto))
        return {
            "market_composite_score": 50.0,
            "market_risk_level": "yellow",
            "position_scale_factor": 0.4,
            "allow_new_open": True,
            "trend_gap": 0.0,
            "detail": {},
        }

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )
    monkeypatch.setattr(
        "zstock.strategy_management.sentiment.score_market_from_closes",
        _fake_score,
    )

    results = await rld._run_detection("2024-01-02", "2024-01-05", "399300")
    assert len(results) >= 1
    assert "trade_date" in results[0]
    assert results[0]["market_risk_level"] == "yellow"
    # 每次切片长度必须严格递增（后一天比前一天多一根收盘），不能是常数
    # （喂了全量历史）或倒着递减。
    assert seen_lengths == sorted(seen_lengths)
    assert len(set(seen_lengths)) == len(seen_lengths)


@pytest.mark.asyncio
async def test_run_detection_checks_abort_between_days(monkeypatch):
    """2026-12-11 新增：这个脚本一次可能要跑一两年的交易日，之前完全不检查
    web/backend/job_store 的终止标记。这里用一个假的 check_job_aborted，在
    第 2 次被调用（第 2 个交易日）时抛出，验证循环确实在那里停了。"""
    import types

    dates = pd.bdate_range("2023-10-01", periods=80)
    closes = list(range(1, len(dates) + 1))
    df = pd.DataFrame(
        {
            "trade_date": [d.strftime("%Y-%m-%d") for d in dates],
            "close": closes,
        }
    )

    class _QS:
        async def get_ohlcv(self, code, start, end, period="daily"):
            return df, "fixture"

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )
    monkeypatch.setattr(
        "zstock.strategy_management.sentiment.score_market_from_closes",
        lambda closes_upto, *, params=None: {
            "market_composite_score": 50.0, "market_risk_level": "yellow",
            "position_scale_factor": 0.4, "allow_new_open": True,
            "trend_gap": 0.0, "detail": {},
        },
    )

    calls = {"n": 0}

    def _fake_check_job_aborted():
        calls["n"] += 1
        if calls["n"] >= 2:
            raise RuntimeError("已手动终止")

    fake_module = types.ModuleType("web.backend.job_store")
    fake_module.check_job_aborted = _fake_check_job_aborted
    monkeypatch.setitem(__import__("sys").modules, "web.backend.job_store", fake_module)

    with pytest.raises(RuntimeError, match="已手动终止"):
        await rld._run_detection("2024-01-02", "2024-01-05", "399300")
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_run_detection_raises_on_empty_index_data(monkeypatch):
    class _QS:
        async def get_ohlcv(self, code, start, end, period="daily"):
            return pd.DataFrame(), "fixture"

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )
    with pytest.raises(RuntimeError):
        await rld._run_detection("2024-01-02", "2024-01-05", "399300")


def test_save_and_plot_results(tmp_path):
    results = [
        {
            "trade_date": "2024-01-02",
            "market_risk_level": "green",
            "trend_gap": 0.05,
            "market_composite_score": 80.0,
            "position_scale_factor": 1.0,
        },
        {
            "trade_date": "2024-01-03",
            "market_risk_level": "red",
            "trend_gap": float("nan"),
            "market_composite_score": 10.0,
            "position_scale_factor": 0.0,
        },
        {
            "trade_date": "2024-01-04",
            "market_risk_level": "yellow",
            "trend_gap": -0.01,
            "market_composite_score": 45.0,
            "position_scale_factor": 0.4,
        },
    ]
    csv_path = rld._save_results(results, tmp_path)
    assert csv_path.is_file()
    loaded = pd.read_csv(csv_path)
    assert list(loaded["grade"]) == ["green", "red", "yellow"]

    rld._plot_results(results, tmp_path)
    assert (tmp_path / "light_detection.png").is_file()


def test_grade_summary_counts_and_defaults_unknown_to_yellow():
    results = [
        {"market_risk_level": "green"},
        {"market_risk_level": "red"},
        {"market_risk_level": "red"},
        {},  # 缺字段：按 yellow 算，不能悄悄丢样本
    ]
    summary = rld._grade_summary(results)
    assert summary["total_days"] == 4
    assert summary["grade_counts"] == {"green": 1, "yellow": 1, "red": 2}


@pytest.mark.asyncio
async def test_main_db_fail_empty_and_success(tmp_path, monkeypatch):
    import zstock.common.utils.db_utils as db_mod

    class _FailDB:
        async def init_mongodb(self):
            raise RuntimeError("no mongo")

    monkeypatch.setattr(db_mod, "db_manager", _FailDB())
    assert await rld.main(["--start", "2024-01-01", "--end", "2024-01-10"]) == 1

    class _OKDB:
        async def init_mongodb(self):
            return None

    monkeypatch.setattr(db_mod, "db_manager", _OKDB())

    class _FakeFilePath:
        def resolve(self):
            return self

        @property
        def parent(self):
            return tmp_path

        def __truediv__(self, other):
            return tmp_path / other

    _OrigPath = Path

    def _path_factory(*args, **kwargs):
        if args and str(args[0]).endswith("run_light_detector.py"):
            return _FakeFilePath()
        return _OrigPath(*args, **kwargs)

    monkeypatch.setattr(rld, "Path", _path_factory)
    monkeypatch.setattr(
        rld,
        "datetime",
        MagicMock(
            now=lambda: MagicMock(strftime=lambda fmt: "stamp1"),
            strptime=__import__("datetime").datetime.strptime,
        ),
    )

    async def _empty(*_a, **_k):
        return []

    monkeypatch.setattr(rld, "_run_detection", _empty)
    assert await rld.main(["--start", "2024-01-01", "--end", "2024-01-10"]) == 1

    results_ok = [
        {
            "trade_date": "2024-01-02",
            "market_risk_level": "yellow",
            "trend_gap": 0.0,
            "market_composite_score": 50.0,
            "position_scale_factor": 0.4,
        }
    ]

    async def _ok(*_a, **_k):
        return results_ok

    plotted = {"n": 0}
    monkeypatch.setattr(rld, "_run_detection", _ok)
    monkeypatch.setattr(rld, "_plot_results", lambda *a, **k: plotted.__setitem__("n", plotted["n"] + 1))
    assert await rld.main(["--start", "2024-01-01", "--end", "2024-01-10", "--plot"]) == 0
    assert plotted["n"] == 1
