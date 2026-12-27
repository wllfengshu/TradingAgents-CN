"""db_utils：_load_project_env 真路径（.env 解析、不覆盖已有变量）。"""

from __future__ import annotations

import os

from zstock.common.utils import db_utils


class _FakePath:
    """把 Path(__file__).resolve().parents[3] / '.env' 重定向到 tmp 下的 .env。"""

    def __init__(self, env):
        self._env = env

    def resolve(self):
        return self

    @property
    def parents(self):
        return [self, self, self, self]

    def __truediv__(self, other):
        return self._env


def test_load_project_env_real_function(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(
        "\n".join(
            [
                "",
                "# c",
                "ZSTOCK_UT_ENV=yes",
                "NOEQUALS",
                'QUOTED="q1"',
                "ALREADY=fromfile",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("ZSTOCK_UT_ENV", raising=False)
    monkeypatch.delenv("QUOTED", raising=False)
    monkeypatch.setenv("ALREADY", "keep")

    monkeypatch.setattr(db_utils, "Path", lambda *a, **k: _FakePath(env))
    db_utils._load_project_env()
    assert os.environ.get("ZSTOCK_UT_ENV") == "yes"
    assert os.environ.get("QUOTED") == "q1"
    assert os.environ.get("ALREADY") == "keep"


def test_load_project_env_missing_file_is_noop(tmp_path, monkeypatch):
    missing = tmp_path / "nope" / ".env"
    monkeypatch.setattr(db_utils, "Path", lambda *a, **k: _FakePath(missing))
    db_utils._load_project_env()  # 不抛异常
