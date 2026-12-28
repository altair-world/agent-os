from __future__ import annotations

import json
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from agent_os import cli, wake
from agent_os.collect import collect_source
from agent_os.config import GitHubConfig
from agent_os.demo import FakeGh
from agent_os.sources.github import GitHubSource, gh_runner
from agent_os.watch import check

REPO = Path(__file__).resolve().parents[1]
SECRET = "wh-secret-key"


class Hook:
    """A local webhook that answers with the queued behaviours, then 202."""

    def __init__(self):
        self.calls, self.script = [], []
        hook = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                hook.calls.append(json.loads(body))
                answer = hook.script.pop(0) if hook.script else 202
                if answer == "hang up":
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self.send_response(answer)
                if answer == 302:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/{SECRET}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def hook(cfg):
    h = Hook()
    wake.set_url(cfg.home, "github", h.url)
    yield h
    h.server.shutdown()
    h.server.server_close()


def gh(name):
    return GitHubSource(GitHubConfig(), runner=FakeGh(name))


def statuses(conn):
    return [r[0] for r in conn.execute("SELECT status FROM outbox ORDER BY created_at, id")]


def test_unchanged_check_wakes_nobody(conn, cfg, hook):
    check(conn, cfg, gh("base"))
    ok, line = check(conn, cfg, gh("base"))
    assert ok and line == "watch github: no change, nobody woken"
    assert hook.calls == [] and statuses(conn) == []


def test_changes_of_one_check_wake_the_bot_once(conn, cfg, hook):
    check(conn, cfg, gh("base"))
    ok, line = check(conn, cfg, gh("changed"))
    assert ok and "bot woken 1 time(s)" in line
    [call] = hook.calls
    assert {(c["kind"], c["ref"]) for c in call["changes"]} == {
        ("ci_failed", "acme/widgets#102"),
        ("review_requested", "acme/api#61"),
    }
    # Titles and check names of private PRs do not leave the machine.
    assert "Bump web" not in json.dumps(call) and "unit-tests" not in json.dumps(call)
    check(conn, cfg, gh("changed"))
    check(conn, cfg, gh("base"))
    check(conn, cfg, gh("changed"))  # the same failure on the same commit
    assert len(hook.calls) == 1


def test_failed_delivery_is_recorded_and_sent_again(conn, cfg, hook):
    check(conn, cfg, gh("base"))
    hook.script = [500]
    ok, line = check(conn, cfg, gh("changed"))
    assert not ok and "failed: HTTP 500" in line and SECRET not in line
    row = conn.execute("SELECT * FROM outbox").fetchone()
    assert (row["status"], row["attempts"], row["error"]) == ("failed", 1, "HTTP 500")
    ok, _ = check(conn, cfg, gh("changed"))
    assert ok and statuses(conn) == ["delivered"]
    assert hook.calls[0] == hook.calls[1]  # the same id, so a receiver can tell


def test_unreachable_webhook_is_a_failure(conn, cfg, hook):
    check(conn, cfg, gh("base"))
    hook.server.shutdown()
    hook.server.server_close()
    ok, line = check(conn, cfg, gh("changed"))
    assert not ok and "could not reach" in line and SECRET not in line
    assert statuses(conn) == ["failed"]


def test_no_answer_is_not_repeated_until_asked(conn, cfg, hook, capsys):
    check(conn, cfg, gh("base"))
    hook.script = ["hang up"]
    ok, line = check(conn, cfg, gh("changed"))
    assert not ok and "unconfirmed" in line
    assert check(conn, cfg, gh("changed"))[0] and len(hook.calls) == 1
    call = conn.execute("SELECT id FROM outbox").fetchone()[0]
    assert cli.main(["--home", str(cfg.home), "wake", "retry", call[:8]]) == 0
    assert len(hook.calls) == 2 and statuses(conn) == ["delivered"]
    assert cli.main(["--home", str(cfg.home), "wake", "retry", call[:8]]) == 1  # already there


def test_redirect_is_a_failure(conn, cfg, hook):
    check(conn, cfg, gh("base"))
    hook.script = [302]
    ok, line = check(conn, cfg, gh("changed"))
    assert not ok and "HTTP 302" in line and len(hook.calls) == 1


def test_crash_while_sending_becomes_unconfirmed(conn, cfg, hook):
    check(conn, cfg, gh("base"))

    def crash(url, body):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        check(conn, cfg, gh("changed"), send=crash)
    assert statuses(conn) == ["sending"]
    check(conn, cfg, gh("changed"))
    assert statuses(conn) == ["unconfirmed"] and hook.calls == []


def test_changes_wait_for_a_webhook_and_go_out_as_one_call(conn, cfg):
    check(conn, cfg, gh("base"))
    ok, line = check(conn, cfg, gh("changed"))
    assert not ok and "2 change(s) waiting" in line
    assert statuses(conn) == []
    h = Hook()
    wake.set_url(cfg.home, "github", h.url)
    assert check(conn, cfg, gh("changed"))[0]
    assert [len(c["changes"]) for c in h.calls] == [2]


def test_changes_recorded_by_collect_still_wake(conn, cfg, hook):
    collect_source(conn, gh("base"))
    collect_source(conn, gh("changed"))
    check(conn, cfg, gh("changed"))
    assert len(hook.calls) == 1


def test_change_that_is_over_wakes_nobody(conn, cfg, hook):
    collect_source(conn, gh("base"))
    collect_source(conn, gh("changed"))
    check(conn, cfg, gh("base"))  # CI recovered and the review request is gone
    assert hook.calls == []


def test_source_failure_fails_the_check(conn, cfg, hook):
    from agent_os.sources.base import SourceError

    def broken(args):
        raise SourceError("gh: not signed in")

    ok, line = check(conn, cfg, GitHubSource(GitHubConfig(), runner=broken))
    assert not ok and "not signed in" in line and hook.calls == []


def test_gh_that_never_returns_fails_the_check_and_changes_nothing(conn, cfg, hook, tmp_path):
    fake = tmp_path / "gh"
    fake.write_text("#!/bin/sh\nexec sleep 60\n")
    fake.chmod(0o755)
    check(conn, cfg, gh("base"))

    def state():
        items = conn.execute("SELECT * FROM work_items ORDER BY id").fetchall()
        return [tuple(r) for r in items], conn.execute("SELECT count(*) FROM events").fetchone()[0]

    before = state()
    stuck = GitHubSource(GitHubConfig(), runner=gh_runner(str(fake), timeout=1))
    ok, line = check(conn, cfg, stuck)
    assert not ok and "timed out after 1s" in line
    assert state() == before and hook.calls == []
    ok, _ = check(conn, cfg, gh("changed"))  # the next check still sees the change
    assert ok and len(hook.calls) == 1


def test_failure_on_the_second_page_changes_nothing(conn, cfg, hook):
    """The authored PRs arrive, then the review-request search fails."""
    from agent_os.sources.base import SourceError

    check(conn, cfg, gh("base"))
    changed = FakeGh("changed")

    def half(args):
        if any("review-requested" in a for a in args):
            raise SourceError("connection reset by peer")
        return changed(args)

    ok, _ = check(conn, cfg, GitHubSource(GitHubConfig(), runner=half))
    assert not ok and hook.calls == []
    assert conn.execute("SELECT count(*) FROM events WHERE needs_judgment").fetchone()[0] == 0


def test_wake_set_keeps_the_url_private(tmp_path, monkeypatch, capsys):
    import io

    home = tmp_path / "h"
    run = ["--home", str(home), "wake"]
    for bad in ("http://example.com/x", "ftp://example.com", "nonsense"):
        monkeypatch.setattr("sys.stdin", io.StringIO(bad))
        assert cli.main([*run, "set", "github"]) == 1
    monkeypatch.setattr("sys.stdin", io.StringIO(f"https://example.com/{SECRET}\n"))
    assert cli.main([*run, "set", "github"]) == 0
    path = home / "webhooks.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert wake.urls(home) == {"github": f"https://example.com/{SECRET}"}
    assert SECRET not in "".join(capsys.readouterr())
    assert cli.main([*run, "unset", "github"]) == 0 and wake.urls(home) == {}


def test_events_from_before_the_watcher_are_old_news(cfg):
    import sqlite3

    from agent_os.db import MIGRATIONS, connect

    path = cfg.home / "old.db"
    old = sqlite3.connect(path)
    for version, sql in MIGRATIONS:
        if version < 5:
            old.executescript(sql)
    old.execute("PRAGMA user_version = 4")
    old.execute(
        """INSERT INTO events (source_id, kind, summary, needs_judgment, dedupe_key, created_at)
           VALUES ('github', 'ci_failed', 's', 1, 'k1', 'now')"""
    )
    old.commit()
    old.close()
    conn = connect(path)
    assert wake.unsent(conn, ["k1", "k2"]) == ["k2"]
    conn.close()


# --- Dagu ---------------------------------------------------------------------


def test_install_script_renders_validates_and_removes(tmp_path):
    dags_dir, bin_dir = tmp_path / "dags", tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "dagu.log"
    (bin_dir / "dagu").write_text(
        f'#!/bin/sh\necho "$@" >> "{log}"\n'
        f'if [ "$1" = config ]; then echo "DAGs directory:   {dags_dir}"; fi\n'
    )
    for tool in ("uv", "gh", "claude", "orca"):
        (bin_dir / tool).write_text("#!/bin/sh\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "AGENT_OS_HOME": str(tmp_path / "data"),
    }
    script = str(REPO / "scripts/install-dagu.sh")
    subprocess.run([script], env=env, check=True, capture_output=True)
    names = {p.name for p in (REPO / "dags").glob("*.yaml")}
    assert {p.name for p in dags_dir.iterdir()} == names
    for name in names:
        text = (dags_dir / name).read_text()
        assert "__AGENT_OS" not in text and "__PATH__" not in text
        assert f'AGENT_OS_REPO: "{REPO}"' in text and str(bin_dir) in text
    # It validates; it never starts a job or the scheduler.
    assert {line.split()[0] for line in log.read_text().splitlines()} == {"config", "validate"}
    subprocess.run([script, "--uninstall"], env=env, check=True, capture_output=True)
    assert list(dags_dir.iterdir()) == []
