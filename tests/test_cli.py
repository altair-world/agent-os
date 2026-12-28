from __future__ import annotations

import json
import sys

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


def test_demo_without_home_uses_temp_dir(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "tmp"))
    assert cli.main(["demo"]) == 0
    assert (tmp_path / "tmp" / "agent-os-demo" / "agent-os.db").exists()


def _home_with_fake_orca(tmp_path, command=f"{sys.executable} -m agent_os.demo orca"):
    home = tmp_path / "h"
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_text(f"[orca]\ncommand = {json.dumps(command)}\n")
    return str(home)


def test_decisions_export_prints_json_lines(tmp_path, capsys):
    home = _home_with_fake_orca(tmp_path)
    assert cli.main(["--home", home, "decisions", "export"]) == 0
    out = capsys.readouterr()
    rows = {r["ref"]: r for r in map(json.loads, out.out.splitlines())}
    assert rows["item-21-e2102"]["answer"] == "Keep it"
    assert "exported 4 decisions, 3 answered" in out.err


def test_decisions_export_since_is_local_time(tmp_path, capsys):
    home = _home_with_fake_orca(tmp_path)
    with open(f"{home}/config.toml", "a") as f:
        f.write('[general]\ntimezone = "America/Los_Angeles"\n')
    # 04:45 in Los Angeles is 12:45 UTC: only Item 23 (13:00 UTC) has a later question.
    assert cli.main(["--home", home, "decisions", "export", "--since", "2026-12-19T04:45"]) == 0
    assert [json.loads(line)["item"] for line in capsys.readouterr().out.splitlines()] == [23]
    assert cli.main(["--home", home, "decisions", "export", "--since", "yesterday"]) == 1


def test_decisions_export_reports_orca_failures(tmp_path, capsys):
    script = tmp_path / "orca"
    script.write_text(
        """#!/bin/sh\necho '{"ok": false, "error": {"message": "Orca is not running"}}'; exit 1\n"""
    )
    script.chmod(0o755)
    for command, message in ((str(script), "Orca is not running"), ("no-such-orca", "not found")):
        home = _home_with_fake_orca(tmp_path, command)
        assert cli.main(["--home", home, "decisions", "export"]) == 1
        assert message in capsys.readouterr().err
