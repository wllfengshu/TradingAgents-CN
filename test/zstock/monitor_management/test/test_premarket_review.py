"""premarket_review：build_prompt 是纯函数，直接测；run() 的推送门槛逻辑
（risk_level 够不够高才发企微）用假的 collectors/llm_client/wecom_sender 验证。"""

from __future__ import annotations

import json

import pytest

from zstock.monitor_management.script import premarket_review as pr


# --------------------------------------------------------------- build_prompt --

def test_build_prompt_includes_strategy_and_signal_date():
    text = pr.build_prompt(
        {
            "available": True,
            "trade_date": "2026-12-17",
            "signal_trade_date": "2026-12-16",
            "market_grade": "red",
            "book_state": "defense",
            "regime": "reversal",
            "holdings": [{"code": "511090", "weight": 0.5}, {"code": "511260", "weight": 0.5}],
            "stale_days": 1,
        },
        {
            "nightly_scheduler": {"available": True, "enabled": True, "last_run": "t", "last_status": "ok", "last_message": ""},
            "nightly_log_errors": {"available": True, "file": "a.log", "stale": False, "lines": []},
            "web_backend_errors": {"available": True, "lines": []},
            "qmt_bridge": {"available": True, "events": []},
            "trading_tasks": {"available": True, "tasks": {"morning": {"available": True, "enabled": True}}},
            "log_date": "2026-12-16",
        },
        {"available": True, "items": []},
    )
    assert "策略核心" in text
    assert "signal_trade_date" in text
    assert "511090" in text
    assert "2.5 今日定时任务" in text



def test_build_prompt_includes_rules_section():
    rules = {
        "pass_count": 1,
        "warn_count": 0,
        "fail_count": 1,
        "risk_floor": "high",
        "checks": [{"status": "fail", "name": "signal", "detail": "落后"}],
        "nightly_log_filter": {"filtered_after": "2026-12-16 20:00:00"},
    }
    text = pr.build_prompt(
        {"available": True, "trade_date": "2026-12-17", "holdings": []},
        {"nightly_scheduler": {"available": False, "error": "x"},
         "nightly_log_errors": {"available": True, "file": "n.log", "stale": False,
                                  "lines": [], "filtered_after": "2026-12-16 20:00:00"},
         "web_backend_errors": {"available": False, "error": "x"},
         "qmt_bridge": {"available": False, "error": "x"}},
        {"available": True, "items": []},
        rules=rules,
    )
    assert "0.5 规则引擎" in text
    assert "risk_floor=high" in text
    assert "2026-12-16 20:00:00" in text


def test_build_prompt_flags_missing_targets():
    text = pr.build_prompt(
        {"available": False, "error": "没有影子账"},
        {"nightly_scheduler": {"available": False, "error": "x"},
         "nightly_log_errors": {"available": False, "error": "x"},
         "web_backend_errors": {"available": False, "error": "x"},
         "qmt_bridge": {"available": False, "error": "x"}},
        {"available": False, "error": "没有新闻"},
    )
    assert "没有影子账" in text
    assert "⚠️" in text


def test_build_prompt_flags_stale_targets():
    text = pr.build_prompt(
        {
            "available": True,
            "trade_date": "2026-12-01",
            "market_grade": "red",
            "book_state": "defense",
            "regime": "reversal",
            "holdings": [{"code": "511090", "weight": 0.35}],
            "stale_days": 7,
        },
        {"nightly_scheduler": {"available": False, "error": "x"},
         "nightly_log_errors": {"available": False, "error": "x"},
         "web_backend_errors": {"available": False, "error": "x"},
         "qmt_bridge": {"available": False, "error": "x"}},
        {"available": True, "items": []},
    )
    assert "7 天前" in text
    assert "511090" in text


def test_build_prompt_includes_news_and_bridge_events():
    text = pr.build_prompt(
        {"available": False, "error": "x"},
        {
            "nightly_scheduler": {"available": True, "enabled": True, "last_run": "t", "last_status": "ok", "last_message": ""},
            "nightly_log_errors": {"available": True, "file": "a.log", "stale": False, "lines": []},
            "web_backend_errors": {"available": True, "lines": []},
            "qmt_bridge": {
                "available": True,
                "events": [{"event": "ORDER_SUBMIT_FAILED", "error": "下单失败"}],
            },
        },
        {"available": True, "items": [{"title": "标题", "summary": "摘要", "published_at": "t", "url": "u"}]},
    )
    assert "标题" in text
    assert "ORDER_SUBMIT_FAILED" in text


# ------------------------------------------------------------------------ run --

def _fake_collectors(monkeypatch, targets=None, health=None, news=None):
    import zstock.monitor_management.collectors as collectors

    default_targets = {
        "available": True,
        "trade_date": "2026-12-15",
        "market_grade": "green",
        "book_state": "attack",
        "regime": "momentum",
        "holdings": [{"code": "511090", "weight": 0.5}],
        "stale_days": 1,
    }
    monkeypatch.setattr(
        collectors,
        "calendar_today",
        lambda ref=None: "2026-12-15",
    )
    monkeypatch.setattr(
        collectors,
        "calendar_yesterday",
        lambda ref=None: "2026-12-14",
    )
    monkeypatch.setattr(
        collectors,
        "collect_target_positions",
        lambda *args, **kwargs: (
            targets if targets is not None else default_targets
        ),
    )
    monkeypatch.setattr(
        collectors,
        "collect_system_health",
        lambda *args, **kwargs: health
        or {
            "nightly_scheduler": {"available": False, "error": "x"},
            "nightly_log_errors": {"available": False, "error": "x"},
            "web_backend_errors": {"available": False, "error": "x"},
            "qmt_bridge": {"available": False, "error": "x"},
            "log_date": "2026-12-15",
        },
    )
    monkeypatch.setattr(
        collectors, "collect_news",
        lambda *args, **kwargs: news or {"available": True, "items": []},
    )


def test_run_pushes_when_risk_above_threshold(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        pr, "_load_config",
        lambda: {"risk_alert_threshold": "medium", "news_limit": 20, "log_lookback_hours": 16},
    )
    _fake_collectors(monkeypatch)

    import zstock.monitor_management.llm_client as llm_client
    import zstock.monitor_management.wecom_sender as wecom_sender

    monkeypatch.setattr(
        llm_client, "analyze",
        lambda prompt, timeout=60.0, system_prompt=None: {
            "risk_level": "high", "summary": "s", "issues": ["i"], "recommendation": "r",
        },
    )
    sent = []
    monkeypatch.setattr(wecom_sender, "send_markdown", lambda content: sent.append(content))

    result = pr.run()
    assert result["pushed"] is True
    assert sent  # 真的调用了发送
    assert (tmp_path / f"{result['generated_at'][:10]}.json").is_file()
    assert (tmp_path / f"{result['generated_at'][:10]}.md").is_file()


def test_run_pushes_when_risk_low(tmp_path, monkeypatch):
    """2026-12-17：盘前体检分析成功即推企微，不再按 risk_level 阈值过滤。"""
    monkeypatch.setattr(pr, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        pr, "_load_config",
        lambda: {"risk_alert_threshold": "medium", "news_limit": 20, "log_lookback_hours": 16},
    )
    _fake_collectors(monkeypatch)

    import zstock.monitor_management.llm_client as llm_client
    import zstock.monitor_management.wecom_sender as wecom_sender

    monkeypatch.setattr(
        llm_client, "analyze",
        lambda prompt, timeout=60.0, system_prompt=None: {
            "risk_level": "low",
            "summary": "s",
            "issues": [],
            "recommendation": "一切正常",
            "strategy_readout": "红灯防守对齐债基",
            "premarket_actions": ["确认 QMT 桥"],
        },
    )
    sent = []
    monkeypatch.setattr(wecom_sender, "send_markdown", lambda content: sent.append(content))

    result = pr.run()
    assert result["pushed"] is True
    assert sent
    assert "策略解读" in sent[0]


def test_run_skips_llm_gracefully_when_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        pr, "_load_config",
        lambda: {"risk_alert_threshold": "medium", "news_limit": 20, "log_lookback_hours": 16},
    )
    _fake_collectors(monkeypatch)

    import zstock.monitor_management.llm_client as llm_client

    def _raise(prompt, timeout=60.0, system_prompt=None):
        raise llm_client.LLMUnavailable("未配置 DEEPSEEK_API_KEY")

    monkeypatch.setattr(llm_client, "analyze", _raise)
    import zstock.monitor_management.wecom_sender as wecom_sender

    sent = []
    monkeypatch.setattr(wecom_sender, "send_markdown", lambda content: sent.append(content))

    result = pr.run()
    assert result["llm_skipped"] is True
    assert result["analysis"] is None
    # 2026-12-14 行为变更：AI 不可用不再静默跳过，而是推送一条不依赖 AI 的
    # 降级告警（原来这种情况下系统真出故障也一条消息都发不出去）。
    assert result["pushed"] is True
    assert len(sent) == 1
    assert "AI 不可用" in sent[0]
    assert "降级" in sent[0]
    assert "未配置 DEEPSEEK_API_KEY" in sent[0]
    # 即使 AI 不可用，本地报告也必须写出来
    report = tmp_path / f"{result['generated_at'][:10]}.md"
    assert report.is_file()
    assert "跳过" in report.read_text(encoding="utf-8")


def test_run_no_llm_flag_skips_analysis_without_calling_it(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        pr, "_load_config",
        lambda: {"risk_alert_threshold": "medium", "news_limit": 20, "log_lookback_hours": 16},
    )
    _fake_collectors(monkeypatch)

    import zstock.monitor_management.llm_client as llm_client

    def _should_not_be_called(*a, **k):
        raise AssertionError("use_llm=False 时不应该调用 analyze")

    monkeypatch.setattr(llm_client, "analyze", _should_not_be_called)

    result = pr.run(use_llm=False)
    assert result["llm_skipped"] is True
    assert result["llm_skip_reason"] == "--no-llm"


def test_run_logs_every_step_payload(tmp_path, monkeypatch, caplog):
    """采集 / 给 AI / AI 返回 / 给企微 四步的完整数据都要进日志。

    之前日志只有"收集完成/分析完成/已推送"概要，AI 额度耗尽这类问题无法从
    日志判断到底把什么数据给了模型、模型返回了什么、推了什么给企微。
    """
    monkeypatch.setattr(pr, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        pr, "_load_config",
        lambda: {"risk_alert_threshold": "medium", "news_limit": 20, "log_lookback_hours": 16},
    )
    _fake_collectors(
        monkeypatch,
        targets={"available": True, "trade_date": "2026-12-15",
                 "market_grade": "red", "holdings": [{"code": "511090", "weight": 0.5}]},
        news={"available": True, "items": [{"title": "测试快讯", "summary": "摘要",
                                            "published_at": "t", "url": "u"}]},
    )

    import zstock.monitor_management.llm_client as llm_client
    import zstock.monitor_management.wecom_sender as wecom_sender

    monkeypatch.setattr(
        llm_client, "analyze",
        lambda prompt, timeout=60.0, system_prompt=None: {
            "risk_level": "high", "summary": "AI摘要",
            "issues": ["一个问题"], "recommendation": "建议",
        },
    )
    monkeypatch.setattr(wecom_sender, "send_markdown", lambda content: None)

    with caplog.at_level("INFO", logger="zstock.monitor_management.script.premarket_review"):
        pr.run()

    # 第一步～第五步：严格按中文步号连续打印，且原始数据都要留痕
    assert "第一步开始：收集数据·调仓目标" in caplog.text
    assert "511090" in caplog.text
    assert "第二步开始：收集数据·系统状况" in caplog.text
    assert "第三步开始：规则引擎评估" in caplog.text
    assert "第四步开始：收集财经快讯并交给 AI" in caplog.text
    assert "财经快讯 news" in caplog.text
    assert "测试快讯" in caplog.text
    assert "给 AI 的数据 prompt" in caplog.text
    assert "当天影子账调仓目标" in caplog.text
    assert "AI 返回的数据 analysis" in caplog.text
    assert "AI摘要" in caplog.text
    assert "第五步开始：企微推送" in caplog.text
    assert "给企微推送的数据 message" in caplog.text
    assert "盘前体检" in caplog.text


def test_run_no_push_flag_skips_wecom_even_with_high_risk(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(
        pr, "_load_config",
        lambda: {"risk_alert_threshold": "medium", "news_limit": 20, "log_lookback_hours": 16},
    )
    _fake_collectors(monkeypatch)

    import zstock.monitor_management.llm_client as llm_client
    import zstock.monitor_management.wecom_sender as wecom_sender

    monkeypatch.setattr(
        llm_client, "analyze",
        lambda prompt, timeout=60.0, system_prompt=None: {"risk_level": "high", "summary": "s", "issues": [], "recommendation": "r"},
    )

    def _should_not_be_called(content):
        raise AssertionError("push=False 时不应该调用 send_markdown")

    monkeypatch.setattr(wecom_sender, "send_markdown", _should_not_be_called)

    result = pr.run(push=False)
    assert result["pushed"] is False


# ------------------------------------------- 按结束日期补跑（交易日上下文） --

def test_build_prompt_uses_as_of_in_title():
    """补跑历史日时标题要写目标时刻，不能是运行当天 datetime.now()。"""
    from datetime import datetime

    text = pr.build_prompt(
        {"available": False, "error": "x"},
        {"nightly_scheduler": {"available": False, "error": "x"},
         "nightly_log_errors": {"available": False, "error": "x"},
         "web_backend_errors": {"available": False, "error": "x"},
         "qmt_bridge": {"available": False, "error": "x"}},
        {"available": False, "error": "x"},
        as_of=datetime(2026, 12, 18, 8, 0),
    )
    assert text.startswith("# 盘前体检 2026-12-18 08:00")


def test_run_collected_passes_shadow_day_as_market_day_bound(tmp_path, monkeypatch):
    """补跑时 _run_collected 要把影子账日作为行情日上界传给规则引擎、
    并把 now 传给 prompt。否则 signal 被误判过旧、risk_floor 抬到 high，
    报告的标题与结论都是错的。"""
    from datetime import datetime

    import zstock.monitor_management.event_log as event_log
    import zstock.monitor_management.premarket_rules as rules_mod

    monkeypatch.setattr(pr, "OUTPUT_DIR", tmp_path)
    _fake_collectors(monkeypatch)  # calendar_today -> 2026-12-15
    seen = {}

    async def _rules(targets, health, *, calendar_shadow_day,
                     market_day_before=None, backfill=False):
        seen["shadow_day"] = calendar_shadow_day
        seen["before"] = market_day_before
        seen["backfill"] = backfill
        return {
            "pass_count": 1, "warn_count": 0, "fail_count": 0,
            "risk_floor": "none", "checks": [], "market_day": "2026-12-14",
            "qmt_ok": True,
        }

    monkeypatch.setattr(rules_mod, "evaluate_premarket_rules", _rules)
    monkeypatch.setattr(event_log, "record_event", lambda *a, **kw: None)

    now = datetime(2026, 12, 15, 8, 0)
    pr._run_collected(
        {"risk_alert_threshold": "medium", "news_limit": 20, "log_lookback_hours": 16},
        now, use_llm=False, push=False, backfill=True,
    )
    assert seen == {"shadow_day": "2026-12-15", "before": "2026-12-15", "backfill": True}
    text = (tmp_path / "2026-12-15.md").read_text(encoding="utf-8")
    assert text.startswith("# 盘前体检 2026-12-15 08:00")


def test_run_collected_reads_nightly_log_by_previous_trading_day(tmp_path, monkeypatch):
    """周一盘前：系统日志读自然日前一天（周日），夜跑日志读上一交易日（周五）。"""
    from datetime import datetime

    import zstock.monitor_management.collectors as collectors
    import zstock.monitor_management.event_log as event_log
    import zstock.monitor_management.premarket_rules as rules_mod

    monkeypatch.setattr(pr, "OUTPUT_DIR", tmp_path)
    _fake_collectors(monkeypatch)
    monkeypatch.setattr(
        collectors, "calendar_yesterday", lambda ref=None: "2026-12-20"
    )
    seen = {}

    def _health(*args, **kwargs):
        seen.update(kwargs)
        return {
            "nightly_scheduler": {"available": False, "error": "x"},
            "log_date": kwargs.get("log_date"),
            "nightly_log_date": kwargs.get("nightly_log_date"),
            "bridge_log_date": kwargs.get("bridge_log_date"),
        }

    monkeypatch.setattr(collectors, "collect_system_health", _health)

    async def _rules(targets, health, **kwargs):
        return {
            "pass_count": 0, "warn_count": 0, "fail_count": 0,
            "risk_floor": "none", "checks": [], "qmt_ok": True,
        }

    monkeypatch.setattr(rules_mod, "evaluate_premarket_rules", _rules)
    monkeypatch.setattr(event_log, "record_event", lambda *a, **kw: None)

    pr._run_collected(
        {"risk_alert_threshold": "high", "news_limit": 20, "log_lookback_hours": 16},
        datetime(2026, 12, 21, 8, 0), use_llm=False, push=False,
    )
    assert seen == {
        "log_date": "2026-12-20",
        "nightly_log_date": "2026-12-18",
        "bridge_log_date": "2026-12-18",
    }
    text = (tmp_path / "2026-12-21.md").read_text(encoding="utf-8")
    assert "系统日志仅统计自然日 2026-12-20；夜跑日志读执行日 2026-12-18" in text


def test_build_prompt_backfill_marks_skipped_news_and_state_snapshot():
    """补跑时快讯跳过写成口径声明（不是故障），并标注调度状态是单份最新快照。"""
    from datetime import datetime

    targets = {"available": True, "trade_date": "2026-12-18", "holdings": []}
    health = {"nightly_scheduler": {"available": False, "error": "x"},
              "nightly_log_errors": {"available": False, "error": "x"},
              "web_backend_errors": {"available": False, "error": "x"},
              "qmt_bridge": {"available": False, "error": "x"}}
    skipped_news = {
        "available": False, "skipped": True, "items": [],
        "error": "补跑历史日不采集实时快讯（akshare 仅提供最新快讯，避免前视偏差）",
    }
    text = pr.build_prompt(targets, health, skipped_news,
                           as_of=datetime(2026, 12, 18, 8, 0), backfill=True)
    assert "补跑历史日不采集实时快讯" in text
    assert "⚠️ 拿不到新闻" not in text
    assert "调度状态文件为单份最新快照" in text

    # 实时路径：不写快照声明；普通抓取失败仍如实写成故障。
    live = pr.build_prompt(targets, health,
                           {"available": False, "error": "抓取失败: network down"})
    assert "调度状态文件为单份最新快照" not in live
    assert "⚠️ 拿不到新闻" in live
