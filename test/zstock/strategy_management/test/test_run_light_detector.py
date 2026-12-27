"""run_light_detector：交易日抽取、逐日灯色重放、落盘/绘图与 argparse main。"""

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
    """预加载窗口须覆盖 ma_window 个交易日（非自然日）。"""
    from datetime import datetime

    captured = {}

    class _QS:
        async def get_ohlcv(self, code, start, end, period="daily"):
            captured["start"] = start
            captured["end"] = end
            n = (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")).days + 1
            dates = pd.date_range(start, periods=min(n, 300), freq="B").strftime("%Y-%m-%d").tolist()
            return pd.DataFrame({"trade_date": dates, "close": range(len(dates))}), "fixture"

    # _run_detection 在函数内部 from ... import，需 patch 真正的定义模块
    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )
    monkeypatch.setattr(
        "zstock.common.config.strategy_config.get_market_factors_config",
        lambda: {"ma_window": 120, "confirm_days": 5, "trend_band": 0.03, "trend_band_green": 0.0, "trend_release": 0.0},
    )

    out = await rld._run_detection("2024-06-01", "2024-06-10")
    assert out
    assert captured.get("start")
    start_dt = datetime.strptime(captured["start"], "%Y-%m-%d")
    end_dt = datetime.strptime(captured["end"], "%Y-%m-%d")
    assert (end_dt - start_dt).days >= 120


def _stub_score(closes, params=None):
    return {
        "market_risk_level": "green" if closes[-1] > 100 else "red",
        "trend_gap": (closes[-1] / 100.0) - 1.0,
        "market_composite_score": 60.0,
        "position_scale_factor": 0.8,
    }


def _patch_qs(monkeypatch, frame, source="fixture"):
    class _QS:
        async def get_ohlcv(self, code, start, end, period="daily"):
            return frame, source

    monkeypatch.setattr(
        "zstock.data_management.query_service.get_data_query_service",
        lambda: _QS(),
    )
    monkeypatch.setattr(
        "zstock.common.config.strategy_config.get_market_factors_config",
        lambda: {"ma_window": 2, "confirm_days": 1},
    )
    monkeypatch.setattr(
        "zstock.strategy_management.sentiment.score_market_from_closes",
        _stub_score,
    )


@pytest.mark.asyncio
async def test_run_detection_empty_frame_and_missing_close_raise(monkeypatch):
    _patch_qs(monkeypatch, pd.DataFrame())
    with pytest.raises(RuntimeError, match="无可用行情"):
        await rld._run_detection("2024-06-01", "2024-06-10")

    _patch_qs(monkeypatch, pd.DataFrame({"trade_date": ["2024-06-01"], "open": [1.0]}))
    with pytest.raises(RuntimeError, match="无可用行情"):
        await rld._run_detection("2024-06-01", "2024-06-10")


@pytest.mark.asyncio
async def test_run_detection_covers_abort_checkpoint_and_progress(monkeypatch):
    """_abort_checkpoint 的 ImportError 兼容分支、idx 缺失与首/末拍进度日志。"""
    frame = pd.DataFrame({
        "trade_date": ["2024-06-03", "2024-06-04", "2024-06-05", "2024-06-06"],
        "close": [90.0, 95.0, 105.0, 110.0],
    })
    _patch_qs(monkeypatch, frame)

    import builtins

    real_import = builtins.__import__

    def fake_import(name, *a, **kw):
        if name == "zstock.common.job_context":
            raise ImportError("no job context")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    out = await rld._run_detection("2024-06-01", "2024-06-10", index_code="000300")
    assert [r["trade_date"] for r in out] == frame["trade_date"].tolist()
    assert out[0]["market_risk_level"] == "red"
    assert out[-1]["market_risk_level"] == "green"


@pytest.mark.asyncio
async def test_run_detection_skips_dates_outside_loaded_index(monkeypatch):
    """_get_trading_dates 中出现的日期若在行情 df 中不存在则跳过。"""

    def fake_get_dates(start, end, df):
        return ["2024-06-03", "2024-06-07"]

    frame = pd.DataFrame({
        "trade_date": ["2024-06-03", "2024-06-04"],
        "close": [90.0, 110.0],
    })
    _patch_qs(monkeypatch, frame)
    monkeypatch.setattr(rld, "_get_trading_dates", fake_get_dates)
    out = await rld._run_detection("2024-06-01", "2024-06-10")
    assert [r["trade_date"] for r in out] == ["2024-06-03"]


def test_grade_summary_counts_unknown_grade_and_empty():
    assert rld._grade_summary([]) == {
        "total_days": 0,
        "grade_counts": {"green": 0, "yellow": 0, "red": 0},
        "grade_pct": {"green": 0.0, "yellow": 0.0, "red": 0.0},
    }
    summary = rld._grade_summary([
        {"market_risk_level": "green"},
        {"market_risk_level": "custom"},
        {},
    ])
    assert summary["total_days"] == 3
    assert summary["grade_counts"]["custom"] == 1
    assert summary["grade_counts"]["yellow"] == 1
    assert summary["grade_pct"]["green"] == pytest.approx(33.3)


def test_save_results_handles_nonfinite_gap_and_writes_csv(tmp_path):
    results = [
        {"trade_date": "2024-06-03", "market_risk_level": "red", "trend_gap": float("nan"),
         "market_composite_score": None, "position_scale_factor": 0.5},
        {"trade_date": "2024-06-04", "market_risk_level": "green", "trend_gap": 0.05,
         "market_composite_score": 70.0, "position_scale_factor": 1.0},
    ]
    csv_path = rld._save_results(results, tmp_path)
    assert csv_path.is_file()
    text = csv_path.read_text(encoding="utf-8-sig")
    assert "2024-06-03" in text and "2024-06-04" in text
    assert rld._grade_summary(results)["grade_counts"] == {"green": 1, "yellow": 0, "red": 1}


def test_plot_results_writes_png(tmp_path):
    results = [
        {"trade_date": "2024-06-03", "market_risk_level": "red", "trend_gap": -0.02},
        {"trade_date": "2024-06-04", "market_risk_level": "yellow", "trend_gap": 0.0},
        {"trade_date": "2024-06-05", "market_risk_level": "green", "trend_gap": 0.03},
    ]
    plot_path = rld._plot_results(results, tmp_path)
    assert plot_path.is_file() and plot_path.stat().st_size > 0


@pytest.mark.asyncio
async def test_run_light_detection_full_payload_and_plot(monkeypatch, tmp_path):
    frame = pd.DataFrame({
        "trade_date": ["2024-06-03", "2024-06-04", "2024-06-05"],
        "close": [90.0, 110.0, 115.0],
    })
    _patch_qs(monkeypatch, frame)
    out_dir = tmp_path / "run_1"
    payload = await rld.run_light_detection(
        "2024-06-01", "2024-06-10", plot=True, output_dir=out_dir, init_db=False
    )
    assert payload["ok"] is True
    assert payload["total_days"] == 3
    assert payload["csv_name"] == "light_detection.csv"
    assert payload["plot_name"] == "light_detection.png"
    assert payload["latest"]["trade_date"] == "2024-06-05"
    assert len(payload["preview"]) == 3
    assert (out_dir / "light_detection.csv").is_file()
    assert (out_dir / "light_detection.png").is_file()


@pytest.mark.asyncio
async def test_run_light_detection_inits_db_and_uses_timestamp_dir(monkeypatch, tmp_path):
    frame = pd.DataFrame({
        "trade_date": ["2024-06-03"],
        "close": [90.0],
    })
    _patch_qs(monkeypatch, frame)
    called = {"init": 0}

    from zstock.data_management.db import connection as db_conn

    def _init_storage():
        called["init"] += 1

    monkeypatch.setattr(db_conn, "init_storage", _init_storage)
    monkeypatch.setattr(rld, "__file__", str(tmp_path / "script" / "run_light_detector.py"))
    payload = await rld.run_light_detection(
        "2024-06-01", "2024-06-10", init_db=True, plot=False
    )
    assert called["init"] == 1
    assert payload["plot_name"] is None
    assert payload["run_id"]


@pytest.mark.asyncio
async def test_run_light_detection_raises_when_no_results(monkeypatch, tmp_path):
    async def empty_detect(*a, **kw):
        return []

    monkeypatch.setattr(rld, "_run_detection", empty_detect)
    with pytest.raises(RuntimeError, match="无检测结果"):
        await rld.run_light_detection(
            "2024-06-01", "2024-06-10", output_dir=tmp_path, init_db=False
        )


@pytest.mark.asyncio
async def test_main_success_and_failure(monkeypatch):
    monkeypatch.setattr("zstock.common.logging_setup.setup_logging", lambda *a, **kw: None)
    seen = {}

    async def ok_run(start, end, **kw):
        seen.update({"start": start, "end": end, **kw})
        return {"ok": True}

    monkeypatch.setattr(rld, "run_light_detection", ok_run)
    assert await rld.main(["--start", "2024-01-01", "--end", "2024-02-01", "--index", "000300", "--plot"]) == 0
    assert seen["index_code"] == "000300" and seen["plot"] is True and seen["init_db"] is True

    async def bad_run(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(rld, "run_light_detection", bad_run)
    assert await rld.main(["--start", "2024-01-01", "--end", "2024-02-01"]) == 1
