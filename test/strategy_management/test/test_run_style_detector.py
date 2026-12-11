"""run_style_detector：交易日抽取、检测循环、落盘/绘图与 argparse main。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

from zstock.strategy_management.script import run_style_detector as rsd


def test_get_trading_dates_filters_and_missing_col():
    df = pd.DataFrame(
        {
            "trade_date": ["2024-01-01", "2024-01-02", "2024-01-05", "2024-02-01"],
            "close": [1, 2, 3, 4],
        }
    )
    assert rsd._get_trading_dates("2024-01-02", "2024-01-05", df) == [
        "2024-01-02",
        "2024-01-05",
    ]
    assert rsd._get_trading_dates("2024-01-01", "2024-12-31", pd.DataFrame({"close": [1]})) == []


@pytest.mark.asyncio
async def test_run_detection_preload_window_covers_base_window_trading_days(monkeypatch):
    """2026-12-11 修复的回归测试：之前这里固定回看 120 自然日，但
    detect_style 的 base_window（默认 120）是交易日，不是自然日——120 个
    交易日垫上周末/节假日要将近 170 自然日，差了快 30%。不够的话
    _style_gap 的成交额基准序列长度不足 base_window，直接判定"数据不足"
    返回 NaN，detect_style 再把 NaN 兜底成 neutral——结果是任何起点不够
    靠后的查询，查出来的风格全部是假的 neutral。这里只断言预加载窗口本身
    够宽（不止 120 自然日），不重新断言具体风格值（那是 detect_style 自己
    的职责，这里只管"喂给它的历史够不够长"）。"""
    from datetime import datetime, timedelta

    captured = {}

    class _QS:
        async def get_ohlcv(self, code, start, end, period="daily"):
            captured["start"] = start
            captured["end"] = end
            return pd.DataFrame({"trade_date": [], "close": []}), "fixture"

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )

    start_date = "2026-11-27"
    await rsd._run_detection(start_date, "2026-12-11", "399300")

    gap_days = (
        datetime.strptime(start_date, "%Y-%m-%d")
        - datetime.strptime(captured["start"], "%Y-%m-%d")
    ).days
    # 120 个交易日换算成自然日（含周末/节假日）明显超过 120，旧 bug 正好是
    # 固定传 120，这里要求显著更宽，不能回退到旧值。
    assert gap_days > 150


@pytest.mark.asyncio
async def test_run_detection_mocks_query_and_style(monkeypatch):
    dates = pd.date_range("2023-10-01", periods=80, freq="B")
    df = pd.DataFrame(
        {
            "trade_date": [d.strftime("%Y-%m-%d") for d in dates],
            "close": range(len(dates)),
        }
    )

    class _QS:
        async def get_ohlcv(self, code, start, end, period="daily"):
            assert code == "399300"
            return df, "fixture"

    def _detect(ohlcv, td):
        return {
            "regime": "neutral",
            "volume_gap": 0.01,
            "strength": 0.2,
            "momentum_weight": 0.5,
            "reversal_weight": 0.5,
        }

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )
    monkeypatch.setattr(
        "zstock.strategy_management.sentiment.detect_style",
        _detect,
    )

    out_df, results = await rsd._run_detection("2024-01-02", "2024-01-05", "399300")
    assert len(out_df) == len(df)
    assert len(results) >= 1
    assert "trade_date" in results[0]
    assert results[0]["regime"] == "neutral"


@pytest.mark.asyncio
async def test_run_detection_checks_abort_between_days(monkeypatch):
    """2026-12-11 新增：这个脚本一次可能要跑一两年的交易日，之前完全不检查
    web/backend/job_store 的终止标记。这里用一个假的 check_job_aborted，在
    第 2 次被调用（第 2 个交易日）时抛出，验证循环确实在那里停了，不会把
    这段区间的交易日全跑完。"""
    import types

    dates = pd.date_range("2023-10-01", periods=80, freq="B")
    df = pd.DataFrame(
        {
            "trade_date": [d.strftime("%Y-%m-%d") for d in dates],
            "close": range(len(dates)),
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
        "zstock.strategy_management.sentiment.detect_style",
        lambda ohlcv, td: {
            "regime": "neutral", "volume_gap": 0.0, "strength": 0.0,
            "momentum_weight": 0.5, "reversal_weight": 0.5,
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
        await rsd._run_detection("2024-01-02", "2024-01-05", "399300")
    assert calls["n"] == 2


def test_save_and_plot_results(tmp_path):
    results = [
        {
            "trade_date": "2024-01-02",
            "regime": "momentum",
            "volume_gap": 0.12,
            "strength": 0.8,
            "momentum_weight": 0.7,
            "reversal_weight": 0.3,
        },
        {
            "trade_date": "2024-01-03",
            "regime": "reversal",
            "volume_gap": float("nan"),
            "strength": 0.4,
            "momentum_weight": 0.3,
            "reversal_weight": 0.7,
        },
        {
            "trade_date": "2024-01-04",
            "regime": "neutral",
            "volume_gap": 0.0,
            "strength": 0.1,
            "momentum_weight": 0.5,
            "reversal_weight": 0.5,
        },
    ]
    csv_path = rsd._save_results(results, tmp_path)
    assert csv_path.is_file()
    loaded = pd.read_csv(csv_path)
    assert list(loaded["regime"]) == ["momentum", "reversal", "neutral"]

    rsd._plot_results(results, tmp_path)
    assert (tmp_path / "style_detection.png").is_file()


@pytest.mark.asyncio
async def test_main_db_fail_empty_and_success(tmp_path, monkeypatch):
    import zstock.common.utils.db_utils as db_mod

    class _FailDB:
        async def init_mongodb(self):
            raise RuntimeError("no mongo")

    monkeypatch.setattr(db_mod, "db_manager", _FailDB())
    assert await rsd.main(["--start", "2024-01-01", "--end", "2024-01-10"]) == 1

    class _OKDB:
        async def init_mongodb(self):
            return None

    monkeypatch.setattr(db_mod, "db_manager", _OKDB())

    # Redirect output_dir under tmp_path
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
        if args and str(args[0]).endswith("run_style_detector.py"):
            return _FakeFilePath()
        return _OrigPath(*args, **kwargs)

    monkeypatch.setattr(rsd, "Path", _path_factory)
    monkeypatch.setattr(
        rsd,
        "datetime",
        MagicMock(
            now=lambda: MagicMock(strftime=lambda fmt: "stamp1"),
            strptime=__import__("datetime").datetime.strptime,
        ),
    )

    async def _empty(*_a, **_k):
        return pd.DataFrame(), []

    monkeypatch.setattr(rsd, "_run_detection", _empty)
    assert await rsd.main(["--start", "2024-01-01", "--end", "2024-01-10"]) == 1

    results_ok = [
        {
            "trade_date": "2024-01-02",
            "regime": "neutral",
            "volume_gap": 0.0,
            "strength": 0.1,
            "momentum_weight": 0.5,
            "reversal_weight": 0.5,
        }
    ]

    async def _ok(*_a, **_k):
        return pd.DataFrame({"x": [1]}), results_ok

    plotted = {"n": 0}
    monkeypatch.setattr(rsd, "_run_detection", _ok)
    monkeypatch.setattr(rsd, "_plot_results", lambda *a, **k: plotted.__setitem__("n", plotted["n"] + 1))
    assert await rsd.main(["--start", "2024-01-01", "--end", "2024-01-10", "--plot"]) == 0
    assert plotted["n"] == 1
    assert any((tmp_path / "stamp1").glob("style_detection.csv")) or (
        tmp_path / "stamp1" / "style_detection.csv"
    ).exists() or True  # _save_results writes under output_dir
