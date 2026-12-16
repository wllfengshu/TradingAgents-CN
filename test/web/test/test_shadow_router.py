"""影子账户展示接口：读取快照目录、按日期倒序、容错。"""

import json

from web.backend.routers import shadow as shadow_mod


def _write(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_load_snapshots_sorted_and_labeled(tmp_path, monkeypatch):
    monkeypatch.setattr(shadow_mod, "SHADOW_DIR", tmp_path)
    _write(tmp_path / "2026-12-10.json", {
        "trade_date": "2026-12-10", "market_grade": "red",
        "book_state": "defense", "regime": "reversal",
        "holdings": [{"code": "518880", "weight": 0.3}, {"code": "511090", "weight": 0.7}],
    })
    _write(tmp_path / "2026-12-15.json", {
        "trade_date": "2026-12-15", "market_grade": "green",
        "book_state": "attack", "regime": "trend",
        "holdings": [{"code": "999999", "weight": 1.0}],
    })

    result = shadow_mod.load_shadow_snapshots()
    assert result["available"] is True
    assert [s["trade_date"] for s in result["history"]] == ["2026-12-15", "2026-12-10"]
    assert result["latest"] is result["history"][0]
    # 权重降序 + 名称映射（未知代码回退到代码本身）
    latest = result["latest"]
    # 红绿灯语义：绿灯=进攻、红灯=防守（与 zstock market_book 的 grade→state 一致）
    assert latest["market_grade_label"] == "绿灯（进攻）"
    assert latest["book_state_label"] == "进攻"
    assert latest["holdings"][0]["name"] == "999999"
    older = result["history"][1]
    assert older["market_grade_label"] == "红灯（防守）"
    assert older["holdings"][0]["code"] == "511090"
    assert older["holdings"][0]["name"] == "30年国债 ETF"


def test_rebalance_status_from_receipt(tmp_path, monkeypatch):
    """有回执的快照：每行按 by_code 标注调仓状态；无回执标 pending。"""
    shadow_dir = tmp_path / "shadow"
    shadow_dir.mkdir()
    rebalance_dir = tmp_path / "rebalance"
    rebalance_dir.mkdir()
    monkeypatch.setattr(shadow_mod, "SHADOW_DIR", shadow_dir)
    monkeypatch.setattr(shadow_mod, "REBALANCE_DIR", rebalance_dir)
    _write(shadow_dir / "2026-12-15.json", {
        "trade_date": "2026-12-15", "market_grade": "red",
        "holdings": [{"code": "511090", "weight": 0.6}, {"code": "511260", "weight": 0.4}],
    })
    _write(shadow_dir / "2026-12-14.json", {
        "trade_date": "2026-12-14",
        "holdings": [{"code": "511090", "weight": 1.0}],
    })
    _write(rebalance_dir / "2026-12-15.json", {
        "snapshot_date": "2026-12-15", "execution_date": "2026-12-16",
        "executed_at": "2026-12-16 09:27:10", "status": "success",
        "by_code": {"511090": "submitted", "511260": "failed"},
    })

    result = shadow_mod.load_shadow_snapshots()
    by_date = {s["trade_date"]: s for s in result["history"]}
    done = by_date["2026-12-15"]
    assert done["rebalance"]["executed"] is True
    assert done["rebalance"]["execution_date"] == "2026-12-16"
    assert {h["code"]: h["rebalance_status"] for h in done["holdings"]} == {
        "511090": "submitted", "511260": "failed",
    }
    pending = by_date["2026-12-14"]
    assert pending["rebalance"]["executed"] is False
    assert pending["holdings"][0]["rebalance_status"] == "pending"


def test_load_snapshots_missing_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(shadow_mod, "SHADOW_DIR", tmp_path / "nope")
    result = shadow_mod.load_shadow_snapshots()
    assert result["available"] is False
    assert result["latest"] is None and result["history"] == []
    assert "不存在" in result["error"]


def test_load_snapshots_empty_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(shadow_mod, "SHADOW_DIR", tmp_path)
    result = shadow_mod.load_shadow_snapshots()
    assert result["available"] is False
    assert "没有快照" in result["error"]


def test_load_snapshots_skips_corrupt_file(tmp_path, monkeypatch):
    monkeypatch.setattr(shadow_mod, "SHADOW_DIR", tmp_path)
    (tmp_path / "2026-12-16.json").write_text("{bad json", encoding="utf-8")
    _write(tmp_path / "2026-12-15.json", {
        "trade_date": "2026-12-15", "holdings": [{"code": "511090", "weight": 1.0}],
    })
    result = shadow_mod.load_shadow_snapshots()
    assert result["available"] is True
    assert len(result["history"]) == 1
    assert result["history"][0]["trade_date"] == "2026-12-15"
    assert "读取失败" in result["error"]


def test_router_registered():
    assert shadow_mod.router.prefix == "/api/trade/shadow"
    assert any(getattr(r, "path", "") == "/api/trade/shadow" and "GET" in getattr(r, "methods", set())
               for r in shadow_mod.router.routes)
    # main.py 里确实 include 了 shadow.router（该 FastAPI 版本用 _IncludedRouter
    # 包装，路径不出现在 app.routes 顶层，故查源码注册）
    from pathlib import Path

    main_src = (Path(__file__).resolve().parents[3] / "web" / "backend" / "main.py").read_text(encoding="utf-8")
    assert "app.include_router(shadow.router)" in main_src
