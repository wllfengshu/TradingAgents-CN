"""collectors：都测"拿到数据"和"数据源缺失/过期时不抛异常、给出 error 字段"两条路径。"""

from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timedelta

import pytest

from zstock.monitor_management import collectors


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_label_day_after_signal_day_skips_weekend(monkeypatch):
    monkeypatch.setattr(
        "zstock.data_management.stores.calendar_store.next_trading_day_after",
        lambda day, limit_days=40: {
            "2026-12-16": "2026-12-17",
            "2026-12-18": "2026-12-21",
        }[str(day)[:10]],
    )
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

def test_collect_target_positions_no_snapshots(monkeypatch):
    """PostgreSQL 无快照：available=False，error 说明缺数据。"""
    from test.shadow_store_fake import install_fake_shadow_store

    install_fake_shadow_store(monkeypatch)
    out = collectors.collect_target_positions()
    assert out["available"] is False
    assert "没有任何快照" in out["error"]


def test_collect_target_positions_latest_and_fresh(monkeypatch):
    from test.shadow_store_fake import FakeShadowStore
    from zstock.data_management import shadow_store

    store = FakeShadowStore()
    store.install(monkeypatch)
    today = datetime.now().strftime("%Y-%m-%d")
    shadow_store.save_snapshot(
        {
            "trade_date": today,
            "market_grade": "green",
            "book_state": "attack",
            "regime": "momentum",
            "holdings": [{"code": "600000", "weight": 0.5}],
        }
    )
    out = collectors.collect_target_positions()
    assert out["available"] is True
    assert out["trade_date"] == today
    assert out["stale_days"] == 0
    assert out["holdings"] == [{"code": "600000", "weight": 0.5}]


def test_collect_target_positions_picks_latest_by_date_and_flags_stale(monkeypatch):
    from test.shadow_store_fake import FakeShadowStore
    from zstock.data_management import shadow_store

    store = FakeShadowStore()
    store.install(monkeypatch)
    old_day = (datetime.now() - timedelta(days=5)).strftime("%Y-%m-%d")
    older_day = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
    shadow_store.save_snapshot({"trade_date": older_day, "holdings": []})
    shadow_store.save_snapshot({"trade_date": old_day, "holdings": []})
    out = collectors.collect_target_positions()
    assert out["trade_date"] == old_day  # 按 trade_date 排序取最新
    assert out["stale_days"] == 5


def test_collect_target_positions_store_error_is_contained(monkeypatch):
    """存储层读失败（返回空）时不外抛，收敛为 error 字段。"""
    from zstock.data_management import shadow_store

    monkeypatch.setattr(shadow_store, "latest_snapshot", lambda: {})
    out = collectors.collect_target_positions()
    assert out["available"] is False
    assert "没有任何快照" in out["error"]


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
    # 目录存在但没有指定日期的文件 / 目录本身不存在，都应安全返回 unavailable。
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG_DIR", bridge_dir)
    out = collectors._tail_bridge_errors(datetime.now() - timedelta(hours=1))
    assert out["available"] is False
    assert "找不到桥日志" in out["error"]

    missing_dir = tmp_path / "never_created"
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG_DIR", missing_dir)
    out = collectors._tail_bridge_errors(
        None, date_prefix="2026-12-20"
    )
    assert out["available"] is False
    assert "2026-12-20.log" in out["error"]


def test_tail_bridge_errors_filters_event_type_and_time(tmp_path, monkeypatch):
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    now = datetime.now()
    day = now.strftime("%Y-%m-%d")
    path = bridge_dir / f"{day}.log"
    lines = [
        json.dumps({"ts": now.strftime("%Y-%m-%d %H:%M:%S.000"), "event": "BIND_OK"}),
        json.dumps({"ts": now.strftime("%Y-%m-%d %H:%M:%S.000"), "event": "ORDER_SUBMIT_FAILED", "error": "x"}),
        json.dumps({"ts": "2020-01-01 00:00:00.000", "event": "ORDER_SUBMIT_FAILED", "error": "太久以前"}),
        "not even json",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG_DIR", bridge_dir)
    out = collectors._tail_bridge_errors(now - timedelta(hours=1))
    assert out["available"] is True
    assert out["file"] == f"{day}.log"
    events = out["events"]
    assert len(events) == 1
    assert events[0]["event"] == "ORDER_SUBMIT_FAILED"
    assert events[0]["error"] == "x"


def test_tail_bridge_errors_date_prefix_reads_that_day_file(tmp_path, monkeypatch):
    # 传了日期只读当天的 <YYYY-MM-DD>.log，不会被目录里更新的文件干扰。
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    (bridge_dir / "2026-12-18.log").write_text(
        json.dumps(
            {"ts": "2026-12-18 09:20:00.000", "event": "ORDER_SUBMIT_FAILED", "error": "旧日"}
        )
        + "\n",
        encoding="utf-8",
    )
    (bridge_dir / "2026-12-19.log").write_text(
        json.dumps(
            {"ts": "2026-12-19 09:20:00.000", "event": "ORDER_SUBMIT_FAILED", "error": "新日"}
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG_DIR", bridge_dir)
    out = collectors._tail_bridge_errors(None, date_prefix="2026-12-18")
    assert out["available"] is True
    assert out["file"] == "2026-12-18.log"
    assert [e["error"] for e in out["events"]] == ["旧日"]

    # 当天没有文件时不回退到别的日期。
    missing = collectors._tail_bridge_errors(None, date_prefix="2026-12-20")
    assert missing["available"] is False
    assert "2026-12-20.log" in missing["error"]


def test_tail_bridge_errors_without_date_uses_latest_file(tmp_path, monkeypatch):
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    for day, err in (("2026-12-18", "旧日"), ("2026-12-19", "新日")):
        (bridge_dir / f"{day}.log").write_text(
            json.dumps(
                {"ts": f"{day} 09:20:00.000", "event": "ORDER_SUBMIT_FAILED", "error": err}
            )
            + "\n",
            encoding="utf-8",
        )
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG_DIR", bridge_dir)
    out = collectors._tail_bridge_errors(None)
    assert out["available"] is True
    assert out["file"] == "2026-12-19.log"
    assert [e["error"] for e in out["events"]] == ["新日"]


def test_collect_system_health_assembles_all_four(tmp_path, monkeypatch):
    monkeypatch.setattr(collectors, "NIGHTLY_STATE_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(collectors, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(collectors, "WEB_BACKEND_LOG_DIR", tmp_path / "web_backend")
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG_DIR", tmp_path / "bridge_logs")
    out = collectors.collect_system_health(lookback_hours=1)
    assert set(out.keys()) == {
        "nightly_scheduler",
        "nightly_log_errors",
        "web_backend_errors",
        "qmt_bridge",
        "trading_tasks",
        "log_date",
        "nightly_log_date",
        "bridge_log_date",
    }


def test_previous_weekday_before_skips_weekend(monkeypatch):
    # 周一盘前要读上周五的夜跑日志，而不是自然日前一天（周日）。
    monkeypatch.setattr(
        "zstock.data_management.stores.calendar_store.previous_trading_day_before",
        lambda day, limit_days=40: "2026-12-18" if str(day)[:10] == "2026-12-21" else "2026-12-21",
    )
    monday = datetime(2026, 12, 21, 8, 0)
    assert collectors.previous_weekday_before(monday) == "2026-12-18"
    tuesday = datetime(2026, 12, 22, 8, 0)
    assert collectors.previous_weekday_before(tuesday) == "2026-12-21"


def test_collect_system_health_uses_separate_nightly_log_date(tmp_path, monkeypatch):
    nightly_dir = tmp_path / "nightly_pipeline"
    nightly_dir.mkdir()
    (nightly_dir / "2026-12-18.log").write_text("2026-12-18 20:00:01  INFO  ok\n", encoding="utf-8")
    monkeypatch.setattr(collectors, "NIGHTLY_STATE_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(collectors, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(collectors, "WEB_BACKEND_LOG_DIR", tmp_path / "web_backend")
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG_DIR", tmp_path / "bridge_logs")

    out = collectors.collect_system_health(
        log_date="2026-12-20", nightly_log_date="2026-12-18"
    )
    assert out["log_date"] == "2026-12-20"
    assert out["nightly_log_date"] == "2026-12-18"
    # 自然日 12-20 没有夜跑日志文件，但按执行日 12-18 能读到。
    assert out["nightly_log_errors"]["available"] is True
    assert out["nightly_log_errors"]["file"] == "2026-12-18.log"
    assert not (nightly_dir / "2026-12-20.log").exists()


def test_collect_system_health_uses_separate_bridge_log_date(tmp_path, monkeypatch):
    """P1-6 回归：周一盘前 log_date=周日，但桥日志按上一交易日（周五）读。"""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    (bridge_dir / "2026-12-18.log").write_text(
        json.dumps(
            {
                "ts": "2026-12-18 09:20:00.000",
                "event": "ORDER_SUBMIT_FAILED",
                "error": "周五桥错误",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(collectors, "NIGHTLY_STATE_PATH", tmp_path / "missing.json")
    monkeypatch.setattr(collectors, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(collectors, "WEB_BACKEND_LOG_DIR", tmp_path / "web_backend")
    monkeypatch.setattr(collectors, "QMT_BRIDGE_LOG_DIR", bridge_dir)

    out = collectors.collect_system_health(
        log_date="2026-12-20", bridge_log_date="2026-12-18"
    )
    assert out["log_date"] == "2026-12-20"
    assert out["bridge_log_date"] == "2026-12-18"
    assert out["qmt_bridge"]["available"] is True
    assert out["qmt_bridge"]["file"] == "2026-12-18.log"
    assert any(e.get("error") == "周五桥错误" for e in out["qmt_bridge"]["events"])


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


def test_collect_news_backfill_skips_realtime_source(monkeypatch):
    """补跑历史交易日不抓实时快讯：akshare 只有最新快讯，塞进历史日
    复盘是前视偏差。返回体要带 skipped 让 prompt 如实说明，而不是写成故障。
    """
    real_import = __import__

    def _should_not_import(name, *args, **kwargs):
        if name == "akshare":
            raise AssertionError("补跑时不该触碰实时快讯源")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _should_not_import)
    out = collectors.collect_news(limit=20, backfill=True)
    assert out["available"] is False
    assert out["skipped"] is True
    assert out["items"] == []
    assert "补跑历史日不采集实时快讯" in out["error"]
    assert "前视偏差" in out["error"]
