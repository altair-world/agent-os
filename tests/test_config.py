from __future__ import annotations

import pytest

from agent_os.config import ConfigError, load_config


def test_defaults_without_file(tmp_path):
    cfg = load_config(tmp_path)
    assert cfg.port == 8377
    assert cfg.github.include_authored and cfg.github.include_review_requested
    assert cfg.github.repos == [] and cfg.github.orgs == []
    assert cfg.db_path == tmp_path / "agent-os.db"


def test_env_home(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_OS_HOME", str(tmp_path / "x"))
    assert load_config().home == tmp_path / "x"


def test_example_config_parses(tmp_path):
    from agent_os.cli import example_config_text

    (tmp_path / "config.toml").write_text(example_config_text())
    cfg = load_config(tmp_path)
    assert cfg.github.max_items == 200


def test_watch_set_configurable(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[github]\nrepos = ["acme/widgets"]\norgs = ["example-org"]\n'
        "include_review_requested = false\n"
    )
    cfg = load_config(tmp_path)
    assert cfg.github.repos == ["acme/widgets"]
    assert cfg.github.orgs == ["example-org"]
    assert cfg.github.include_review_requested is False


@pytest.mark.parametrize(
    "text",
    [
        '[dashboard]\nhost = "0.0.0.0"\n',
        '[github]\nrepos = ["not-a-repo"]\n',
        '[github]\nmax_items = "many"\n',
        "[dashboard]\nrefresh_seconds = 0\n",
        "[dashboard]\nport = 70000\n",
        "[github]\nmax_items = 0\n",
        '[general]\ntimezone = "PST"\n',
        "[github\n",
    ],
)
def test_bad_config_rejected(tmp_path, text):
    (tmp_path / "config.toml").write_text(text)
    with pytest.raises(ConfigError):
        load_config(tmp_path)
