from __future__ import annotations

import pytest

from agent_os.config import Config
from agent_os.db import connect


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path, monkeypatch):
    # No test may touch the real ~/.agent-os or the real vault.
    monkeypatch.setenv("AGENT_OS_HOME", str(tmp_path / "default-home"))
    monkeypatch.setenv("HOME", str(tmp_path / "fake-user-home"))


@pytest.fixture
def cfg(tmp_path) -> Config:
    c = Config(home=tmp_path / "home")
    c.ensure_dirs()
    return c


@pytest.fixture
def conn(cfg):
    connection = connect(cfg.db_path)
    yield connection
    connection.close()
