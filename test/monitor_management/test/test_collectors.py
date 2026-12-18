"""collectors：都测"拿到数据"和"数据源缺失/过期时不抛异常、给出 error 字段"两条路径。"""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timedelta

from zstock.monitor_management import collectors


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_label_day_after_signal_day_skips_weekend():
    assert collectors.label_day_after_signal_day("2026-12-16") == "2026-12-17"
    assert collectors.label_day_after_signal_day("2026-12-18") == "2026-12-21"



def test_nightly_log_filter_anchor_prefers_success_marker(tmp_path):
    log = tmp_path / "night.log"
    log.write_text(
        "2026-12-16 10:00:00  ERROR  daytime noise\n"
        "2026-12-16 20:05:01  INFO  每晚流水线结束  ok=True\n"
        "2026-12-16 21:00:00  ERROR  after ok\n",
        encoding="utf-8",
    )
    anchor = collectors.nightly_log_filter_anchor(log)
    assert anchor is not None
    assert anchor.startswith("2026-12-16 20:05")


def test_grep_error_lines_respects_min_time_str(tmp_path):
    log = tmp_path / "a.log"
    log.write_text(
        "2026-12-16 10:00:00  ERROR  old\n"
        "2026-12-16 20:10:00  ERROR  new\n",
        encoding="utf-8",
    )
    hits = collectors._grep_error_lines(
        log, 50, min_time_str="2026-12-16 20:05:00"
    )
    joined = "\n".join(hits)
    assert "old" not in joined
    assert "new" in joined


# ---------------------------------------------------------------- targets ----

def test_collect_target_positions_missing_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors, "SHADOW_DIR", tmp_path / "does_not_exist")
    out = collectors.collect_target_positions()
    assert out["available"] is False
    assert "不存在" in out["error"]


def test_collect_target_positions_latest_and_fresh(tmp_path, monkeypatch):
    shadow_dir = tmp_path / "shadow"
    monkeypatch.setattr(collectors, "SHADOW_DIR", shadow_dir)
    today = datetime.now().strftime("%Y-%m-%d")
    _write_json(
        shadow_dir / f"{today}.json",
        {
            "trade_date": today,
            "market_grade": "green",
            "book_state": "attack",
            "regime": "momentum",
            "holdings": [{"code": "600000", "weight": 0.5}],
        },
    )
    out = collectors.collect_target_positions()
    assert out["available"] is True
    assert out["trade_date"] == today
    assert out["stale_days"] == 0
    assert out["holdings"] == [{"code": "600000", "weight": 0.5}]


def test_collect_target_positions_picks_latest_by_name_and_flags_stale(tmp_path, monkeypatch):
    shadow_dir = tmp_path / "shadow"
    monkeypatch.setattr(collectors, "SHADOW_DIR", shadow_dir)
    old_day = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
    older_day = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
    _write_json(shadow_dir / f"{older_day}.json", {"trade_date": older_day, "holdings": []})
    _write_json(shadow_dir / f"{old_day}.json", {"trade_date": old_day, "holdings": []})
    out = collectors.collect_target_positions()
    assert out["trade_date"] == old_day  # 文件名排序取最新，不是取最旧
    assert out["stale_days"] == 5


def test_collect_target_positions_corrupt_file(tmp_path, monkeypatch):
    shadow_dir = tmp_path / "shadow"
    monkeypatch.setattr(collectors, "SHADOW_DIR", shadow_dir)
    shadow_dir.mkdir(parents=True)
    (shadow_dir / "2026-01-01.json").write_text("not json", encoding="utf-8")
    out = collectors.collect_target_positions()
    assert out["available"] is False
    assert "失败" in out["error"]


# ------------------------------------------------------------ system health --

def test_nightly_scheduler_state_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors, "NIGHTLY_STATE_PATH", tmp_path / "missing.json")
    out = collectors._read_nightly_scheduler_state()
    assert out["available"] is False


def test_nightly_scheduler_state_ok(tmp_path, monkeypatch):
    path = tmp_path / "scheduler_state.json"
    _write_json(path, {"enabled": True, "last_run": "2026-12-08 21:00:00", "last_status": "ok"})
    monkeypatch.setattr(collectors, "NIGHTLY_STATE_PATH", path)
    out = collectors._read_nightly_scheduler_state()
    assert out["available"] is True
    assert out["last_status"] == "ok"


def test_tail_errors_in_latest_no_files(tmp_path):
    out = collectors._tail_errors_in_latest(tmp_path, "nightly_pipeline_*.log", datetime.now())
    assert out["available"] is False


def test_tail_errors_in_latest_picks_newest_and_filters_level(tmp_path):
    now = datetime.now()
    old_file = tmp_path / "nightly_pipeline_20260101_000000.log"
    new_file = tmp_path / "nightly_pipeline_20261208_210000.log"
    old_file.write_text(f"{now:%Y-%m-%d %H:%M:%S}  ERROR    old file, should not be read\n", encoding="utf-8")
    new_file.write_text(
        f"{now:%Y-%m-%d %H:%M:%S}  INFO     正常行\n"
        f"{now:%Y-%m-%d %H:%M:%S}  ERROR    同步失败: timeout\n",
        encoding="utf-8",
    )
    out = collectors._tail_errors_in_latest(tmp_path, "nightly_pipeline_*.log", now - timedelta(hours=1))
    assert out["available"] is True
    assert out["file"] == new_file.name
    assert out["stale"] is False
    assert any("同步失败" in line for line in out["lines"])
    assert all("old file" not in line for line in out["lines"])


def test_tail_errors_in_latest_flags_stale_file(tmp_path):
    f = tmp_path / "nightly_pipeline_20260101_000000.log"
    f.write_text("whatever\n", encoding="utf-8")
    cutoff = datetime.now() + timedelta(hours=1)  # 文件 mtime 必然早于这个截止线
    out = collectors._tail_errors_in_latest(tmp_path, "nightly_pipeline_*.log", cutoff)
    assert out["stale"] is True
    assert out["lines"] == []


def test_grep_error_lines_filters_by_cutoff_timestamp(tmp_path):
    path = tmp_path / "web_backend.log"
    path.write_text(
        "2026-12-01 10:00:00  ERROR    太早，应该被过滤\n"
        "2026-12-08 20:00:00  ERROR    够新，应该保留\n",
        encoding="utf-8",
    )
    cutoff = datetime(2026, 12, 5)
    lines = collectors._grep_error_lines(path, 50, cutoff=cutoff)
    assert len(lines) == 1
    assert "够新" in lines[0]


def test_tail_bridge_errors_missing_file(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG", tmp_path / "missing.log")
    out = collectors._tail_bridge_errors(datetime.now() - timedelta(hours=1))
    assert out["available"] is False


def test_tail_bridge_errors_filters_event_type_and_time(tmp_path, monkeypatch):
    path = tmp_path / "http_bridge.log"
    now = datetime.now()
    lines = [
        json.dumps({"ts": now.strftime("%Y-%m-%d %H:%M:%S.000"), "event": "BIND_OK"}),
        json.dumps({"ts": now.strftime("%Y-%m-%d %H:%M:%S.000"), "event": "ORDER_SUBMIT_FAILED", "error": "x"}),
        json.dumps({"ts": "2020-01-01 00:00:00.000", "event": "ORDER_SUBMIT_FAILED", "error": "太久以前"}),
        "not even json",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG", path)
    out = collectors._tail_bridge_errors(now - timedelta(hours=1))
    assert out["available"] is True
    events = out["events"]
    assert len(events) == 1
    assert events[0]["event"] == "ORDER_SUBMIT_FAILED"
    assert events[0]["error"] == "x"


def test_collect_system_health_assembles_all_four(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors, "NIGHTLY_STATE_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(collectors, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(collectors, "WEB_BACKEND_LOG", tmp_path / "missing.log")
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG", tmp_path / "missing.log")
    out = collectors.collect_system_health(lookback_hours=1)
    assert set(out.keys()) == {
        "nightly_scheduler",
        "nightly_log_errors",
        "web_backend_errors",
        "qmt_bridge",
        "trading_tasks",
        "log_date",
    }


# ------------------------------------------------------------------- news ----

def test_collect_news_not_installed(monkeypatch):
    # 模拟 import akshare 失败：让 builtins.__import__ 对这个模块名报错。
    monkeypatch.delitem(sys.modules, "akshare", raising=False)
    real_import = __import__

    def _fake_import(name, *args, **kwargs):
        if name == "akshare":
            raise ImportError("akshare 未安装")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _fake_import)
    out = collectors.collect_news()
    assert out["available"] is False
    assert "未安装" in out["error"]


def test_collect_news_success(monkeypatch):
    import pandas as pd

    df = pd.DataFrame(
        [
            {"标题": "标题1", "摘要": "摘要1", "发布时间": "2026-12-08 21:00:00", "链接": "http://x"},
            {"标题": "标题2", "摘要": "摘要2", "发布时间": "2026-12-08 20:00:00", "链接": "http://y"},
        ]
    )
    fake_ak = types.SimpleNamespace(stock_info_global_em=lambda: df)
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)
    out = collectors.collect_news(limit=1)
    assert out["available"] is True
    assert len(out["items"]) == 1
    assert out["items"][0]["title"] == "标题1"


def test_collect_news_fetch_error(monkeypatch):
    def _boom():
        raise RuntimeError("network down")

    fake_ak = types.SimpleNamespace(stock_info_global_em=_boom)
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)
    out = collectors.collect_news()
    assert out["available"] is False
    assert "抓取失败" in out["error"]
