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


def test_brief_cli_round_trip(tmp_path, capsys):
    from datetime import UTC, datetime

    from agent_os.demo import agent_brief

    home = str(tmp_path / "h")
    path = tmp_path / "brief.json"
    path.write_text(json.dumps(agent_brief(datetime.now(UTC))))
    assert cli.main(["--home", home, "brief", "file", "--json", str(path)]) == 0
    assert capsys.readouterr().out.strip() == "1"
    assert cli.main(["--home", home, "brief", "file", "--json", str(path)]) == 0
    assert capsys.readouterr().out.strip() == "1 (existing)"
    assert (
        cli.main(
            [
                "--home",
                home,
                "brief",
                "decide",
                "1",
                "--modify",
                "B",
                "--note",
                "rename and add an alert",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert cli.main(["--home", home, "brief", "show", "1", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["status"] == "decided"
    assert shown["decision"] == {
        "action": "modify",
        "option": "B",
        "note": "rename and add an alert",
        "decided_at": shown["decision"]["decided_at"],
    }
    assert cli.main(["--home", home, "brief", "outcome", "1", "--result", "good"]) == 0
    capsys.readouterr()
    assert cli.main(["--home", home, "log"]) == 0
    entries = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["entry"] for e in entries] == ["filed", "decided", "outcome"]


def test_brief_cli_reports_validation_errors(tmp_path, capsys):
    path = tmp_path / "bad.json"
    path.write_text('{"title": "x"}')
    assert cli.main(["--home", str(tmp_path / "h"), "brief", "file", "--json", str(path)]) == 1
    err = capsys.readouterr().err
    assert "bottom_line is required" in err and "options must be" in err


def test_brief_schema_command(tmp_path, capsys):
    assert cli.main(["--home", str(tmp_path / "h"), "brief", "schema"]) == 0
    assert json.loads(capsys.readouterr().out)["title"] == "agent-os decision brief"


def test_log_since_normalizes_offsets(tmp_path, capsys):
    from datetime import UTC, datetime

    from agent_os.demo import agent_brief

    home = str(tmp_path / "h")
    path = tmp_path / "brief.json"
    path.write_text(json.dumps(agent_brief(datetime.now(UTC))))
    cli.main(["--home", home, "brief", "file", "--json", str(path)])
    capsys.readouterr()
    now = datetime.now(UTC)
    later_offset = (now.replace(microsecond=0)).astimezone().isoformat()  # local offset
    assert cli.main(["--home", home, "log", "--since", "2000-01-01T00:00:00-08:00"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 1
    future = now.replace(year=now.year + 1).isoformat()
    assert cli.main(["--home", home, "log", "--since", future]) == 0
    assert capsys.readouterr().out == ""
    assert cli.main(["--home", home, "log", "--since", later_offset]) == 0
    assert cli.main(["--home", home, "log", "--since", "yesterday"]) == 1


def test_brief_show_applies_defaults_lazily(tmp_path, capsys):
    from datetime import UTC, datetime, timedelta

    from agent_os.demo import agent_brief

    home = str(tmp_path / "h")
    data = agent_brief(datetime.now(UTC))
    data["deadline"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    path = tmp_path / "brief.json"
    path.write_text(json.dumps(data))
    cli.main(["--home", home, "brief", "file", "--json", str(path)])
    capsys.readouterr()
    assert cli.main(["--home", home, "brief", "show", "1", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["status"] == "defaulted" and shown["decision"]["option"] == "C"
