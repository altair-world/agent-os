from __future__ import annotations

import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_os import cli, orca, wake, watch
from agent_os.collect import collect_source
from agent_os.config import GitHubConfig
from agent_os.db import MIGRATIONS, connect
from agent_os.demo import FakeAutomations, FakeGh
from agent_os.sources.base import SourceError
from agent_os.sources.github import GitHubSource, gh_runner

REPO = Path(__file__).resolve().parents[1]
NOON = datetime(2026, 12, 19, 12, tzinfo=UTC)


def gh(name):
    return GitHubSource(GitHubConfig(), runner=FakeGh(name))


class Watcher:
    """Checks GitHub at a minute past noon, against a synthetic Orca."""

    def __init__(self, conn, cfg):
        self.conn, self.cfg, self.orca = conn, cfg, FakeAutomations()
        cfg.automations = {"github": "auto-1"}

    def check(self, source, minute=0, orca=None):
        source = gh(source) if isinstance(source, str) else source
        now = self.orca.now = NOON + timedelta(minutes=minute)
        return watch.check(self.conn, self.cfg, source, orca or self.orca, now)

    def take(self, minute=0):
        return wake.take(self.conn, "github", NOON + timedelta(minutes=minute))[0]

    def done(self, changes, minute=0):
        return wake.done(self.conn, [c["id"] for c in changes], NOON + timedelta(minutes=minute))

    @property
    def runs(self):
        return len(self.orca.runs)


@pytest.fixture
def w(conn, cfg):
    watcher = Watcher(conn, cfg)
    watcher.check("base")
    assert watcher.runs == 0
    return watcher


def closed(args):
    raise orca.OrcaError("orca automations: app not running")


def test_unchanged_check_does_not_even_ask_orca(w):
    ok, line = w.check("base", orca=closed)
    assert ok and line == "watch github: no change, nobody woken"


def test_changes_of_one_check_start_the_bot_once(w):
    ok, line = w.check("changed")
    assert ok and "bot started for 2 change(s)" in line
    assert w.orca.runs[0]["automationId"] == "auto-1"
    found = w.take()
    assert {(c["kind"], c["ref"]) for c in found} == {
        ("ci_failed", "acme/widgets#102"),
        ("review_requested", "acme/api#61"),
    }
    assert w.done(found) == []
    w.orca.end()
    for n, name in enumerate(("changed", "base", "changed"), 1):  # the same failure, same commit
        assert w.check(name, minute=10 * n)[0]
    assert w.runs == 1 and w.take() == []


def test_no_second_run_while_one_works_and_later_changes_wait(w):
    collect_source(w.conn, gh("changed"))
    w.conn.execute("DELETE FROM events WHERE kind = 'ci_failed' AND needs_judgment = 1")
    w.check("changed")
    first = w.take()
    for status in ("pending", "dispatching", "dispatched", "a state from a later Orca"):
        w.orca.runs[0]["status"] = status
        ok, line = w.check("changed", minute=10)
        assert ok and "still working" in line and w.runs == 1
    w.conn.execute(  # found while the run works
        """INSERT INTO changes (key, queue, body_json, found_at)
           VALUES ('late', 'github', '{"kind": "ci_failed"}', '2026-12-19T12:15:00+00:00')"""
    )
    w.conn.commit()
    w.done(first, minute=16)
    w.orca.end()
    assert w.check("changed", minute=20)[0] and w.runs == 2
    assert [c["kind"] for c in w.take(20)] == ["ci_failed"]


@pytest.mark.parametrize("status", ["completed", "dispatch_failed", "skipped_unavailable"])
def test_run_that_dies_leaves_its_changes_to_the_next(w, status):
    w.check("changed")
    taken = w.take()
    w.done(taken[:1], minute=2)
    w.orca.end(status)
    assert w.take(minute=5) == []  # still reserved: nobody else may start on it by chance
    ok, line = w.check("changed", minute=10)
    assert ok and "bot started for 1 change(s)" in line
    assert w.take(minute=10) == taken[1:]


def test_run_that_never_ends_counts_as_dead_after_two_hours(w):
    w.check("changed")
    taken = w.take()
    assert w.check("changed", minute=119)[0] and w.runs == 1 and w.take(119) == []
    assert w.check("changed", minute=120)[0] and w.runs == 2
    assert w.take(120) == taken


def test_run_that_waits_for_an_approval_is_reported_and_not_repeated(w):
    w.check("changed")
    w.orca.blocked = True
    for minute in (10, 130, 900):
        ok, line = w.check("changed", minute=minute)
        assert not ok and "needs your approval or answer" in line and w.runs == 1
    w.orca.blocked = False  # Orca restarted and the question is gone
    assert w.check("changed", minute=910)[0] and w.runs == 2


def test_runs_that_handle_nothing_are_spaced_out_and_reported(w):
    started = []
    for minute in range(0, 24 * 60, 10):
        before = w.runs
        ok, line = w.check("changed", minute=minute)
        if w.runs > before:
            started.append(minute)
            w.orca.end()
        else:
            assert not ok and f"not handled by the last {w.runs} run(s)" in line
    assert started == [0, 10, 30, 70, 140, 270, 530, 890, 1250]
    w.done(w.take(1440)[:1], minute=1440)  # progress: no more waiting
    assert w.check("changed", minute=1441)[0]


def test_run_started_by_hand_counts(w):
    w.check("changed", orca=closed)
    w.orca(["automations", "run", "auto-1"])
    ok, line = w.check("changed", minute=10)
    assert ok and "still working" in line and w.runs == 1


def test_orca_closed_keeps_the_changes_for_the_next_check(w):
    ok, line = w.check("changed", orca=closed)
    assert not ok and "2 change(s) waiting; orca automations: app not running" in line
    ok, _ = w.check("changed", minute=10)
    assert ok and w.runs == 1 and len(w.take(10)) == 2


def test_lost_answer_does_not_start_a_second_run(w):
    """Orca accepted the run, but the command timed out before it said so."""

    def slow(args):
        reply = w.orca(args)
        if args[1] == "run":
            raise orca.OrcaError("orca automations run auto-1 timed out after 60s")
        return reply

    assert not w.check("changed", orca=slow)[0]
    ok, line = w.check("changed", minute=10)
    assert ok and "still working" in line and w.runs == 1


def test_changes_wait_for_an_automation(w):
    w.cfg.automations = {}
    ok, line = w.check("changed")
    assert not ok and "2 change(s) waiting; set github under [orca.automations]" in line
    w.cfg.automations = {"github": "auto-1"}
    assert w.check("changed")[0] and w.runs == 1


def test_changes_recorded_by_collect_still_start_the_bot(w):
    collect_source(w.conn, gh("changed"))
    w.check("changed")
    assert w.runs == 1


def test_change_that_is_over_is_closed(w):
    w.check("changed", orca=closed)
    ok, line = w.check("base", minute=10)  # CI recovered and the review request is gone
    assert ok and w.runs == 0 and w.take(10) == []


def test_two_readers_at_once_never_share_a_change(cfg):
    conn = connect(cfg.db_path)
    wake.add(conn, "github", [(f"k{n}", {"n": n}) for n in range(40)], NOON)
    conn.close()

    def read(_):
        c = connect(cfg.db_path)
        found = wake.take(c, "github", NOON)[0]
        c.close()
        return [x["n"] for x in found]

    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(read, range(8)))
    assert sorted(n for part in got for n in part) == list(range(40))


def test_changes_commands(w, capsys):
    w.check("changed")
    run = ["--home", str(w.cfg.home), "changes"]
    assert cli.main([*run, "take", "github"]) == 0
    ids = [str(c["id"]) for c in json.loads(capsys.readouterr().out)]
    assert cli.main([*run, "take", "github"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == [] and "2 more already taken" in err
    assert cli.main([*run, "done", ids[0]]) == 0
    assert cli.main([*run, "done", ids[0]]) == 0  # repeating it is harmless
    assert cli.main([*run, "done", ids[1], "999"]) == 1
    assert "no change 999" in capsys.readouterr().err
    assert cli.main([*run, "list"]) == 0
    out = capsys.readouterr().out
    assert out.count("done") == 2 and "ci_failed acme/widgets#102" in out


def test_source_failure_fails_the_check(w):
    def broken(args):
        raise SourceError("gh: not signed in")

    ok, line = w.check(GitHubSource(GitHubConfig(), runner=broken))
    assert not ok and "not signed in" in line and w.runs == 0


def test_gh_that_never_returns_fails_the_check_and_changes_nothing(w, tmp_path):
    fake = tmp_path / "gh"
    fake.write_text("#!/bin/sh\nexec sleep 60\n")
    fake.chmod(0o755)

    def state():
        items = w.conn.execute("SELECT * FROM work_items ORDER BY id").fetchall()
        return [tuple(r) for r in items], w.conn.execute("SELECT count(*) FROM events").fetchone()[
            0
        ]

    before = state()
    stuck = GitHubSource(GitHubConfig(), runner=gh_runner(str(fake), timeout=1))
    ok, line = w.check(stuck)
    assert not ok and "timed out after 1s" in line
    assert state() == before and w.runs == 0
    ok, _ = w.check("changed")  # the next check still sees the change
    assert ok and w.runs == 1


def test_failure_on_the_second_page_changes_nothing(w):
    """The authored PRs arrive, then the review-request search fails."""
    changed = FakeGh("changed")

    def half(args):
        if any("review-requested" in a for a in args):
            raise SourceError("connection reset by peer")
        return changed(args)

    ok, _ = w.check(GitHubSource(GitHubConfig(), runner=half))
    assert not ok and w.runs == 0
    assert w.conn.execute("SELECT count(*) FROM events WHERE needs_judgment").fetchone()[0] == 0


def old_database(path, version):
    old = sqlite3.connect(path)
    for v, sql in MIGRATIONS:
        if v <= version:
            old.executescript(sql)
    old.execute(f"PRAGMA user_version = {version}")
    return old


def test_events_from_before_the_watcher_are_old_news(cfg):
    path = cfg.home / "old.db"
    old = old_database(path, 4)
    old.execute(
        """INSERT INTO events (source_id, kind, summary, needs_judgment, dedupe_key, created_at)
           VALUES ('github', 'ci_failed', 's', 1, 'k1', 'now')"""
    )
    old.commit()
    old.close()
    conn = connect(path)
    wake.add(conn, "github", [("k1", {}), ("k2", {})], NOON)
    assert wake.waiting(conn, "github") == 1
    conn.close()


def test_changes_waiting_for_a_webhook_carry_over(cfg):
    """A version 6 database: one change delivered, one failed, one never sent."""
    path = cfg.home / "v6.db"
    old_database(path, 6).close()
    old = sqlite3.connect(path)
    old.row_factory = sqlite3.Row
    collect_source(old, gh("base"))
    collect_source(old, gh("changed"))
    keys = [
        r[0]
        for r in old.execute("SELECT dedupe_key FROM events WHERE needs_judgment = 1 ORDER BY id")
    ]
    assert len(keys) == 2
    for n, (key, status) in enumerate([("gone", "delivered"), (keys[0], "failed")]):
        old.execute(
            "INSERT INTO outbox VALUES (?, 'github', '{}', ?, 1, NULL, 'x', 'x')", (str(n), status)
        )
        old.execute("INSERT INTO outbox_keys VALUES (?, ?)", (key, str(n)))
    old.commit()
    old.close()
    conn = connect(path)
    w = Watcher(conn, cfg)
    assert w.check("changed")[0] and w.runs == 1
    assert {c["ref"] for c in w.take()} == {"acme/widgets#102", "acme/api#61"}
    wake.add(conn, "github", [("gone", {})], NOON)
    assert w.take() == []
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
