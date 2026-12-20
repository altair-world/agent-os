from __future__ import annotations

import json

from agent_os import cli
from agent_os.demo import FakeGh
from agent_os.sources.github import GitHubSource


def test_init_writes_private_config(tmp_path):
    home = tmp_path / "h"
    assert cli.main(["--home", str(home), "init"]) == 0
    assert (home / "config.toml").exists()
    assert (home / "config.toml").stat().st_mode & 0o777 == 0o600
    assert (home / "agent-os.db").exists()


def test_collect_uses_adapters(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        cli, "build_adapters", lambda cfg: [GitHubSource(cfg.github, runner=FakeGh("base"))]
    )
    assert cli.main(["--home", str(tmp_path / "h"), "collect", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out[0]["items"] == 7 and out[0]["baseline"] is True


def test_demo_seeds_separate_home(tmp_path, capsys):
    home = tmp_path / "demo"
    assert cli.main(["--home", str(home), "demo", "--scenarios", "base", "changed"]) == 0
    assert "need judgment" in capsys.readouterr().out
    assert (home / "agent-os.db").exists()


def test_serve_binds_loopback(tmp_path, monkeypatch):
    calls = {}

    def fake_run(app, host, port, log_level):
        calls.update(host=host, port=port)

    import uvicorn

    monkeypatch.setattr(uvicorn, "run", fake_run)
    assert cli.main(["--home", str(tmp_path / "h"), "serve", "--port", "9999"]) == 0
    assert calls == {"host": "127.0.0.1", "port": 9999}


def test_demo_without_home_uses_temp_dir(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    assert cli.main(["demo"]) == 0
    assert (tmp_path / "tmp" / "agent-os-demo" / "agent-os.db").exists()
