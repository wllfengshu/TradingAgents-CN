"""实盘开关与备份路径的小测试，不连生产库、不真正导出。"""
from __future__ import annotations

from pathlib import Path

from zstock.order_management import live_switch


def test_live_switch_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(live_switch, "STATE_PATH", tmp_path / "live_trading.json")
    assert live_switch.live_orders_paused() is False
    live_switch.set_live_paused(True, "测试暂停")
    state = live_switch.read_live_switch()
    assert state["paused"] is True
    assert state["reason"] == "测试暂停"
    live_switch.set_live_paused(False)
    assert live_switch.live_orders_paused() is False


def test_backup_wsl_path():
    from web.backend.db_backup import _wsl_path

    assert _wsl_path(Path("D:/zstock_backups/a.dump")) == "/mnt/d/zstock_backups/a.dump"


def test_scan_backup_reports_verified_dump(tmp_path, monkeypatch):
    from web.backend import workbench_trust as wt

    logs = tmp_path / "logs"
    logs.mkdir()
    dump = logs / "zstock_20270101_212832.dump"
    dump.write_bytes(b"dump")
    dump.with_suffix(".json").write_text('{"verified": true}', encoding="utf-8")

    real_is_dir = Path.is_dir

    def fake_is_dir(self):
        # 单测不读本机 D:/zstock_backups。
        if str(self).replace("\\", "/").rstrip("/").lower() == "d:/zstock_backups":
            return False
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", fake_is_dir)
    info = wt.scan_backup(tmp_path)
    assert info["configured"] is True
    assert info["verified"] is True
    assert "已校验" in info["detail"]
