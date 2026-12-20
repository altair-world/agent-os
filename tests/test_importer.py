from __future__ import annotations

from datetime import UTC, datetime

from agent_os.collect import collect_source
from agent_os.config import GitHubConfig
from agent_os.decisions import importer, service
from agent_os.decisions.brief import parse_brief
from agent_os.demo import FakeGh
from agent_os.sources.github import GitHubSource

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)


def collect(conn, name):
    return collect_source(conn, GitHubSource(GitHubConfig(), runner=FakeGh(name)))


def current(conn):
    return importer.import_current(conn, [GitHubSource(GitHubConfig(), runner=FakeGh())], NOW)


def test_import_current_opens_briefs_for_baseline_state(conn):
    collect(conn, "base")
    filed = current(conn)
    titles = sorted(service.get(conn, f.id)["title"] for f in filed)
    assert titles == [
        "CI failing on acme/widgets#101",
        "Merge conflict on acme/api#60",
        "Review requested: acme/api#57",
    ]
    # Running it again files nothing new.
    again = current(conn)
    assert all(not f.created for f in again)
    assert conn.execute("SELECT COUNT(*) FROM briefs").fetchone()[0] == 3


def test_event_and_import_share_dedupe_keys(conn):
    collect(conn, "base")
    s = collect(conn, "changed")
    ev = next(e for e in s.judgment_events if e.kind == "ci_failed")
    first = importer.import_event(conn, ev.id, now=NOW)
    assert first.created
    ids = [f.id for f in current(conn)]
    assert first.id in ids
    row = service.get(conn, first.id)
    assert row["dedupe_key"] == ev.dedupe_key
    assert row["work_item_ref"] == "acme/widgets#102"


def test_templates_produce_valid_briefs(conn):
    collect(conn, "base")
    collect(conn, "changed")
    for ev in conn.execute("SELECT * FROM events WHERE dedupe_key IS NOT NULL"):
        b = importer.brief_for_event(conn, ev, NOW)
        if b is None:
            continue
        parse_brief(b.to_json())  # round-trips through the validator
        assert b.deadline and b.default_option


def test_ci_brief_content(conn):
    collect(conn, "base")
    ev = conn.execute("SELECT * FROM events WHERE kind='ci_failed'").fetchone()
    b = importer.brief_for_event(conn, ev, NOW)
    assert b.bottom_line.startswith("unit-tests fails on")
    assert "unit-tests: failure" in b.situation
    assert b.recommendation == "A" and b.default_option == "D"
    assert b.deadline == "2026-12-20T12:00:00+00:00"


def test_review_request_cleared_is_not_current(conn):
    collect(conn, "base")
    conn.execute(
        "UPDATE work_items SET snapshot_json = json_set(snapshot_json, '$.roles', json('[]')) "
        "WHERE external_id = 'acme/api#57'"
    )
    conn.commit()
    titles = [service.get(conn, f.id)["title"] for f in current(conn)]
    assert "Review requested: acme/api#57" not in titles


def test_current_state_without_prior_event_gets_a_brief(conn):
    """Changes requested at baseline has no change event; the importer still sees it."""
    collect(conn, "base")
    conn.execute(
        "UPDATE work_items SET snapshot_json = json_set(snapshot_json, "
        "'$.details.review_decision', 'CHANGES_REQUESTED') "
        "WHERE external_id = 'example-org/infra#7'"
    )
    conn.commit()
    titles = [service.get(conn, f.id)["title"] for f in current(conn)]
    assert "Changes requested on example-org/infra#7" in titles


def test_watcher_event_and_importer_agree_on_review_key(conn):
    collect(conn, "base")
    s = collect(conn, "changed")
    ev = next(e for e in s.judgment_events if e.kind == "review_requested")
    filed = importer.import_event(conn, ev.id, now=NOW)
    again = [f for f in current(conn) if f.id == filed.id]
    assert again and not again[0].created


def test_import_event_skips_events_that_no_longer_apply(conn):
    collect(conn, "base")
    s = collect(conn, "changed")
    ev = next(e for e in s.judgment_events if e.kind == "ci_failed")  # acme/widgets#102
    collect(conn, "base")  # CI on #102 is running again, not failing
    adapters = [GitHubSource(GitHubConfig(), runner=FakeGh())]
    assert importer.import_event(conn, ev.id, now=NOW, adapters=adapters) is None
    assert conn.execute("SELECT COUNT(*) FROM briefs").fetchone()[0] == 0


def test_change_events_and_current_triggers_share_keys():
    """For every judgment kind, the diff and the importer produce the same dedupe key."""
    import json as _json

    from agent_os.demo import scenario
    from agent_os.sources.github import snapshot_from_node

    src = GitHubSource(GitHubConfig(), runner=FakeGh())
    node = _json.loads(_json.dumps(scenario("base")["author"][0]))  # failing CI
    node["mergeable"] = "CONFLICTING"
    node["reviewDecision"] = "CHANGES_REQUESTED"
    node["timelineItems"] = {"nodes": [{"createdAt": "2026-12-19T09:00:00Z"}]}
    clean = _json.loads(_json.dumps(node))
    clean.update(mergeable="MERGEABLE", reviewDecision="REVIEW_REQUIRED")
    clean["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = "SUCCESS"
    old = src.reconcile(None, snapshot_from_node(clean, {"author"}))
    new = src.reconcile(old, snapshot_from_node(node, {"author", "reviewer"}))
    diff_keys = {e.dedupe_key for e in src.diff(old, new) if e.needs_judgment}
    trigger_keys = {e.dedupe_key for e in src.current_triggers(new)}
    assert trigger_keys == diff_keys
    assert {k.split(":")[2] for k in trigger_keys} == {
        "ci_failed",
        "review_requested",
        "conflict",
        "changes_requested",
    }
