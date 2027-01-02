from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from agent_os import decisions, review, wake
from agent_os.boards.vault import Vault
from agent_os.demo import FakeAutomations, fake_claude, fake_orca, orca_items
from agent_os.orca import OrcaError

DAY = date(2026, 12, 19)
REPORT = "reviews/2026-12-19.md"


@pytest.fixture
def vault(tmp_path):
    (tmp_path / "vault").mkdir()
    return Vault(tmp_path / "vault")


class Harness:
    def __init__(self, conn, cfg, vault):
        cfg.timezone = "UTC"
        self.conn, self.cfg, self.vault = conn, cfg, vault
        self.orca, self.predict = fake_orca, self.agree
        self.prompts, self.reads, self.automations = [], 0, FakeAutomations()
        self.closed = False

    def agree(self, system, prompt):
        reply = fake_claude(prompt)
        return reply["result"], "synthetic-model"

    def run(self, now="2026-12-19T23:00", day=None):
        def predict(system, prompt):
            self.prompts.append(prompt)
            return self.predict(system, prompt)

        def read(args):
            if args[0] == "automations":
                if self.closed:
                    raise OrcaError("orca automations: app not running")
                return self.automations(args)
            self.reads += 1
            return self.orca(args)

        self.automations.now = datetime.fromisoformat(now).replace(tzinfo=UTC)

        return review.run(
            self.conn,
            self.cfg,
            self.vault,
            read,
            predict,
            day=day,
            now=self.automations.now,
        )

    @property
    def runs(self):
        return len(self.automations.runs)

    def take(self):
        return wake.take(self.conn, "shadow", self.automations.now)[0]

    def handle(self):
        """What the bot does: raise every miss, mark it done, end."""
        wake.done(self.conn, [c["id"] for c in self.take()], self.automations.now)
        self.automations.end()

    def statuses(self):
        rows = self.conn.execute("SELECT ref, status FROM shadow_predictions ORDER BY ref")
        return {r["ref"]: r["status"] for r in rows}


@pytest.fixture
def h(conn, cfg, vault):
    cfg.automations = {"shadow": "auto-2"}
    return Harness(conn, cfg, vault)


def test_predicts_compares_reports_and_wakes_once(h):
    ok, line = h.run()
    assert ok and "bot started for 1 change(s)" in line
    assert h.statuses() == {
        "item-21-e2102": "mismatch",
        "item-22-e2202": "match",
        "item-22-e2202-2": "abstained",
    }
    text = h.vault.read_text(REPORT)
    assert "today: 1 of 2 predictions matched" in text
    assert "recommendation in 1 of 2" in text
    assert "- predicted: Rename it first (70% sure)\n" in text and "- you: Keep it\n" in text
    assert h.runs == 1 and h.automations.runs[0]["automationId"] == "auto-2"
    [miss] = h.take()
    assert miss["link"].endswith("item-21-e2102") and len(miss["ask"]) < 140
    assert "You: Keep it" in miss["comment"] and len(miss["options"]) == 2


def test_predictor_never_sees_the_answer_or_what_came_later(h):
    h.run()
    assert len(h.prompts) == 3
    drop = next(p for p in h.prompts if "sessions" in p)
    asked = json.loads(drop[drop.index("\n{") :])
    assert asked["work"] == "Sessions table in acme/api"  # not the later title "...: kept"
    assert "audit is over" not in drop and "kept" not in drop
    assert not {"answer", "picks", "answered_at", "status", "links"} & set(asked)
    # Each question goes alone: the other half of the reply is not there either.
    assert not any("Release today?" in p and "Which channels" in p for p in h.prompts)


def test_rerun_of_a_day_repeats_nothing(h):
    h.run()
    h.handle()
    before = h.vault.path(REPORT).stat().st_mtime_ns
    ok, line = h.run()
    assert ok and line == "review: nothing due"
    ok, _ = h.run(day=DAY)
    assert ok and len(h.prompts) == 3 and h.runs == 1
    assert h.vault.path(REPORT).stat().st_mtime_ns == before
    assert h.vault.list("reviews", "*.md") == [REPORT]


def test_day_without_decisions(h):
    ok, line = h.run(now="2026-12-18T23:30")
    assert ok and line == "review: 2026-12-18: no decisions"
    assert h.prompts == [] and h.runs == 0 and h.vault.list("reviews", "*.md") == []


def test_day_is_reviewed_only_after_23_local(h):
    assert h.run(now="2026-12-19T22:59")[1] == "review: 2026-12-18: no decisions"
    ok, line = h.run(now="2026-12-19T22:59", day=DAY)
    assert not ok and "is not over" in line
    assert h.run(now="2026-12-19T23:00")[1].startswith("review: 2026-12-19: 1 abstained")
    # 23:00 in New York is 04:00 UTC.
    assert review.closes_at(DAY, "America/New_York").isoformat() == "2026-12-20T04:00:00+00:00"


def test_answer_after_23_belongs_to_the_next_day(h):
    def late(args):
        reply = json.loads(json.dumps(fake_orca(args)))
        for e in reply.get("events", []):
            if e["data"].get("answers") == "e2102":
                e["at"] += 13 * 3600 * 1000  # 23:20
        if args[:3] == ["bot", "item", "list"]:
            for item in reply["items"]:
                item["lastActivityAt"] += 13 * 3600 * 1000
        return reply

    h.orca = late
    h.run()
    assert "item-21-e2102" not in h.statuses()
    ok, line = h.run(now="2026-12-20T23:00")
    assert ok and line.startswith("review: 2026-12-20: 1 mismatch")


def test_days_the_mac_slept_through_are_made_up_once(h):
    h.run(now="2026-12-17T23:00")
    ok, line = h.run(now="2026-12-21T09:00")  # asleep on the 18th, 19th and 20th
    assert ok and "2026-12-18: no decisions" in line and "2026-12-20: no decisions" in line
    assert h.vault.list("reviews", "*.md") == [REPORT] and h.runs == 1
    h.handle()
    reads = h.reads
    assert h.run(now="2026-12-21T10:00")[1] == "review: nothing due"
    assert h.reads == reads and h.runs == 1  # nothing due: Orca is not even read


def test_two_weeks_away_are_made_up_and_a_failure_then_is_retried_for_a_week(h):
    def down(system, prompt):
        raise review.CallFailed("offline")

    h.run(now="2026-12-17T23:00")
    h.predict = down
    assert not h.run(now="2027-01-02T09:00")[0] and len(h.prompts) == 1
    h.predict = h.agree
    assert h.run(now="2027-01-02T10:00")[0] and len(h.prompts) == 4
    assert "failed" not in h.statuses().values() and h.runs == 1


def test_failed_calls_are_given_up_after_a_week(h):
    def down(system, prompt):
        raise review.CallFailed("offline")

    h.predict = down
    for hour in range(3):  # one new decision per run, then only retries
        h.run(now=f"2026-12-20T0{hour}:00")
    assert not h.run(now="2026-12-26T09:00")[0]
    calls = len(h.prompts)
    h.run(now="2026-12-28T09:00")
    assert len(h.prompts) == calls


def test_asking_for_an_old_day_does_not_start_a_backfill(h):
    h.run(now="2026-12-21T23:00")
    h.run(now="2026-12-21T23:10", day=date(2026, 12, 1))
    assert h.run(now="2026-12-22T09:00")[1] == "review: nothing due"


def test_failed_call_is_recorded_and_finished_later(h):
    def down(system, prompt):
        raise review.CallFailed("claude timed out after 180s")

    h.predict = down
    ok, line = h.run()
    assert not ok and "timed out after 180s; 2 more not tried" in line
    assert len(h.prompts) == 1  # the next call would fail too
    text = h.vault.read_text(REPORT)
    assert "the AI call failed" in text and "not predicted yet" in text and h.runs == 0
    h.predict = h.agree
    ok, line = h.run(now="2026-12-20T00:00")
    assert ok and f"wrote {REPORT}" in line and h.runs == 1
    assert "failed" not in h.vault.read_text(REPORT)


@pytest.mark.parametrize("reply", ["I would keep it.", '{"choice": 9}', '{"choice": [1, 2]}'])
def test_bad_reply_does_not_stop_the_others_and_is_given_up(h, reply):
    def odd(system, prompt):
        return (reply, "m") if "sessions" in prompt else h.agree(system, prompt)

    h.predict = odd
    ok, _ = h.run()
    assert not ok
    assert h.statuses()["item-21-e2102"] == "failed" and h.statuses()["item-22-e2202"] == "match"
    h.run(now="2026-12-20T00:00")
    h.run(now="2026-12-20T01:00")
    calls = len(h.prompts)
    assert h.run(now="2026-12-20T02:00")[1] == "review: nothing due"
    assert len(h.prompts) == calls == 5
    h.run(now="2026-12-20T02:00", day=DAY)  # by hand it tries again
    assert len(h.prompts) == 6


def test_orca_closed_keeps_the_day_due(h):
    def closed(args):
        raise OrcaError("orca bot list: app not running")

    h.orca = closed
    ok, line = h.run()
    assert not ok and "app not running" in line
    h.orca = fake_orca
    assert h.run(now="2026-12-20T00:00")[0] and h.vault.exists(REPORT)


def test_miss_waits_while_orca_is_closed_and_is_raised_once(h):
    h.closed = True
    ok, line = h.run()
    assert not ok and "1 change(s) waiting; orca automations: app not running" in line
    assert h.vault.exists(REPORT)
    h.closed = False
    assert h.run(now="2026-12-20T00:00")[0] and h.runs == 1
    h.handle()
    assert h.run(now="2026-12-20T01:00")[1] == "review: nothing due"
    assert h.run(now="2026-12-20T02:00", day=DAY)[0]  # by hand, the same miss again
    assert h.runs == 1 and len(h.prompts) == 3


def test_run_that_dies_is_followed_by_another(h):
    h.run()
    missed = h.take()
    h.automations.end("dispatch_failed")
    assert h.run(now="2026-12-20T00:00")[0] and h.runs == 2
    assert h.take() == missed and len(h.prompts) == 3


def test_miss_from_before_this_version_is_still_raised(h):
    h.run()
    h.conn.execute("DELETE FROM changes")  # as in a database that only had the webhook
    h.conn.commit()
    h.automations.runs.clear()
    assert h.run(now="2026-12-20T00:00")[0] and h.runs == 1 and len(h.take()) == 1


def test_misses_wait_for_an_automation(h):
    h.cfg.automations = {}
    ok, line = h.run()
    assert not ok and "1 change(s) waiting; set shadow under" in line and h.vault.exists(REPORT)
    h.cfg.automations = {"shadow": "auto-2"}
    assert h.run(now="2026-12-20T00:00")[0] and h.runs == 1


def test_items_about_misses_are_not_decisions(h, conn):
    h.run()
    [miss] = h.take()
    items = orca_items()
    items[0]["item"]["links"].append({"kind": "url", "ref": miss["link"]})

    def tagged(args):
        reply = fake_orca(args)
        return {**reply, "item": items[0]["item"]} if args[3:4] == ["21"] else reply

    found = decisions.export(conn, tagged)
    assert {d.item for d in found} == {22, 23}


def test_stale_sign_in_after_sleep_recovers_on_a_later_hourly_run(h, tmp_path):
    """The Google sign-in is renewed by another job; until then every call fails."""
    message = (
        "API Error: Could not load Google Cloud credentials. Error code invalid_grant: "
        "ID Token issued at 1798688472 is stale to sign-in."
    )
    reply = json.dumps({"is_error": True, "result": message})
    stale = review.claude(fake_command(tmp_path, f"cat > /dev/null; echo '{reply}'; exit 1"))
    h.predict = stale
    for hour in range(4, 9):  # more failures than MAX_BAD_REPLIES allows for bad replies
        ok, line = h.run(now=f"2026-12-20T0{hour}:00")
        assert not ok and "stale to sign-in" in line
    assert len(h.prompts) == 5  # one call per hour; the others are not tried
    h.predict = h.agree
    ok, line = h.run(now="2026-12-20T09:00")
    assert ok and "error" not in line and h.runs == 1
    assert set(h.statuses().values()) == {"mismatch", "match", "abstained"}
    assert "failed" not in h.vault.read_text(REPORT)


def test_free_text_answers_are_left_to_the_owner(h):
    def own_words(args):
        reply = json.loads(json.dumps(fake_orca(args)))
        for e in reply.get("events", []):
            if e["data"].get("answers") == "e2102":
                e["data"]["text"] = "Archive it to S3, then drop it"
        return reply

    h.orca = own_words
    h.run()
    assert h.statuses()["item-21-e2102"] == "unscored" and h.runs == 0


def test_rules_reach_the_predictor_and_are_never_written(h):
    h.vault.write_text(review.RULES, "- keeps data unless it costs money\n")
    h.run()
    assert all("keeps data unless it costs money" in p for p in h.prompts)
    assert h.vault.read_text(review.RULES) == "- keeps data unless it costs money\n"


# --- the claude command -------------------------------------------------------


def fake_command(tmp_path, body):
    path = tmp_path / "claude"
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return str(path)


def test_claude_runs_without_tools_or_context(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCA_AGENT_SESSION_ID", "x")
    out = tmp_path / "seen"
    command = fake_command(
        tmp_path,
        f'{{ pwd; echo "orca=$ORCA_AGENT_SESSION_ID"; echo "$@"; cat; }} > "{out}"\n'
        'echo \'{"is_error": false, "result": "{}", "modelUsage": {"m-1": {}}}\'',
    )
    assert review.claude(command, "m")("SYS", "PROMPT") == ("{}", "m-1")
    folder, env, args, prompt = out.read_text().splitlines()
    assert str(tmp_path) not in folder and env == "orca=" and prompt == "PROMPT"
    assert "--tools  --safe-mode --strict-mcp-config --no-session-persistence --model m" in args


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("exec sleep 60", "timed out after 1s"),
        ("echo boom >&2; exit 3", "exit 3: boom"),
        ('echo \'{"is_error": true, "result": "API Error"}\'; exit 1', "API Error"),
    ],
)
def test_claude_failures(tmp_path, body, message):
    with pytest.raises(review.CallFailed, match=message):
        review.claude(fake_command(tmp_path, body), timeout=1)("s", "p")


def test_missing_claude():
    with pytest.raises(review.CallFailed, match="could not run"):
        review.claude("/nowhere/claude")("s", "p")


def test_window_survives_the_clock_change():
    # Clocks go back on 2026-11-01 in New York: that day has 25 hours, and none is skipped.
    a, b = (review.closes_at(date(2026, 10, 31) + timedelta(n), "America/New_York") for n in (0, 1))
    assert b - a == timedelta(hours=25)
