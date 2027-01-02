from __future__ import annotations

import pytest

from agent_os.config import ConfigError, load_config


def test_defaults_without_file(tmp_path):
    cfg = load_config(tmp_path)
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
    assert cfg.automations == {}


def test_watch_set_configurable(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[github]\nrepos = ["acme/widgets"]\norgs = ["example-org"]\n'
        "include_review_requested = false\n"
    )
    cfg = load_config(tmp_path)
    assert cfg.github.repos == ["acme/widgets"]
    assert cfg.github.orgs == ["example-org"]
    assert cfg.github.include_review_requested is False


def test_automation_ids(tmp_path):
    (tmp_path / "config.toml").write_text('[orca.automations]\ngithub = "a-1"\nshadow = ""\n')
    cfg = load_config(tmp_path)
    assert cfg.automations == {"github": "a-1"} and cfg.orca_command == "orca"


@pytest.mark.parametrize(
    "text",
    [
        '[github]\nrepos = ["not-a-repo"]\n',
        '[github]\nmax_items = "many"\n',
        "[github]\nmax_items = 0\n",
        '[general]\ntimezone = "PST"\n',
        "[orca.automations]\ngithub = 5\n",
        "[github\n",
    ],
)
def test_bad_config_rejected(tmp_path, text):
    (tmp_path / "config.toml").write_text(text)
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_config_from_the_dashboard_days_still_loads(tmp_path):
    (tmp_path / "config.toml").write_text(
        "[dashboard]\nport = 8377\nrefresh_seconds = 15\n[github]\nmax_items = 5\n"
    )
    assert load_config(tmp_path).github.max_items == 5
