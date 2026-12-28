from __future__ import annotations

from agent_os.collect import collect_source
from agent_os.config import GitHubConfig
from agent_os.demo import FakeGh
from agent_os.sources.github import GitHubSource


def src(name):
    return GitHubSource(GitHubConfig(), runner=FakeGh(name))


def kinds(summary):
    return sorted((e.kind, e.needs_judgment) for e in summary.events)


def test_first_collect_is_a_baseline(conn):
    s = collect_source(conn, src("base"))
    assert s.ok and s.baseline
    assert s.items_seen == 7 and s.items_new == 7
    assert s.judgment_events == []
    # Dedupe keys of current failures are recorded so they never re-fire later.
    rows = conn.execute("SELECT dedupe_key FROM events WHERE dedupe_key IS NOT NULL")
    keys = {r[0] for r in rows}
    assert any(":ci_failed:" in k for k in keys)


def test_unchanged_state_emits_nothing(conn):
    collect_source(conn, src("base"))
    s = collect_source(conn, src("base"))
    assert not s.baseline
    assert s.items_changed == 0 and s.items_new == 0
    assert s.events == []


def test_changes_emit_judgment_events(conn):
    collect_source(conn, src("base"))
    s = collect_source(conn, src("changed"))
    got = kinds(s)
    assert ("ci_failed", True) in got  # acme/widgets#102 started failing
    assert ("review_requested", True) in got  # acme/api#61 is new and requests review
    assert ("item_left", False) in got  # acme/docs#12 merged
    assert s.items_gone == 1
    rows = {r["external_id"]: r for r in conn.execute("SELECT * FROM work_items")}
    assert rows["acme/docs#12"]["state"] == "gone"
    assert rows["acme/widgets#102"]["status"] == "failed"


def test_same_change_never_fires_twice(conn):
    collect_source(conn, src("base"))
    collect_source(conn, src("changed"))
    collect_source(conn, src("base"))  # flips back
    s = collect_source(conn, src("changed"))
    assert [e for e in s.judgment_events if e.kind == "ci_failed"] == []


def test_incomplete_collection_keeps_unseen_items(conn):
    collect_source(conn, src("base"))
    truncated = GitHubSource(GitHubConfig(max_items=2), runner=FakeGh("base"))
    s = collect_source(conn, truncated)
    assert s.items_gone == 0
    assert conn.execute("SELECT COUNT(*) FROM work_items WHERE state = 'open'").fetchone()[0] == 7


def test_source_error_recorded(conn):
    class Broken:
        id = "github"
        kind = "github"

        def collect(self):
            from agent_os.sources.base import SourceError

            raise SourceError("gh: not signed in")

    s = collect_source(conn, Broken())
    assert not s.ok and "not signed in" in s.error
    row = conn.execute("SELECT * FROM sources WHERE id='github'").fetchone()
    assert row["last_status"] == "error"


def test_counts(conn):
    collect_source(conn, src("base"))
    counts = dict(conn.execute("SELECT status, COUNT(*) FROM work_items GROUP BY status"))
    assert counts == {"failed": 1, "needs_you": 3, "running": 1, "waiting": 2}


def _one_pr_source(mergeables):
    """A source whose single PR reports the given mergeable values, one per collect."""
    import json as _json

    from agent_os.demo import scenario

    seq = iter(mergeables)

    def runner(args):
        node = _json.loads(_json.dumps(scenario("base")["author"][5]))  # example-org/infra#7
        q = next(a for a in args if a.startswith("q="))
        nodes = [] if "review-requested" in q else [node]
        if nodes:
            node["mergeable"] = runner.current
        return _json.dumps(
            {
                "data": {
                    "search": {
                        "issueCount": len(nodes),
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": nodes,
                    }
                }
            }
        )

    class Src(GitHubSource):
        def collect(self):
            runner.current = next(seq)
            return super().collect()

    return Src(GitHubConfig(), runner=runner)


def test_conflict_from_before_the_baseline_is_not_an_event(conn):
    src_ = _one_pr_source(
        ["UNKNOWN", "CONFLICTING", "UNKNOWN", "CONFLICTING", "MERGEABLE", "CONFLICTING"]
    )
    collect_source(conn, src_)  # baseline, mergeability not computed yet
    assert collect_source(conn, src_).events == []
    s = collect_source(conn, src_)  # GitHub recomputing: no change, still a conflict
    assert s.events == [] and s.items_changed == 0
    row = conn.execute("SELECT status, status_reason FROM work_items").fetchone()
    assert tuple(row) == ("needs_you", "merge conflict")
    assert collect_source(conn, src_).events == []
    assert collect_source(conn, src_).events == []  # resolved
    s = collect_source(conn, src_)  # a new conflict on the same commit does count
    assert [(e.kind, e.needs_judgment) for e in s.events] == [("conflict", True)]


def test_clean_then_conflict_needs_judgment(conn):
    src_ = _one_pr_source(["MERGEABLE", "UNKNOWN", "CONFLICTING"])
    collect_source(conn, src_)
    assert collect_source(conn, src_).events == []
    s = collect_source(conn, src_)
    assert [(e.kind, e.needs_judgment) for e in s.events] == [("conflict", True)]


def _scripted(sequence):
    """A source returning the given (authored, reviewer) node lists, one pair per collect."""
    import json as _json

    steps = iter(sequence)

    class Src(GitHubSource):
        def collect(self):
            self.current = next(steps)
            return super().collect()

    def runner(args):
        q = next(a for a in args if a.startswith("q="))
        authored, reviewer = src_.current
        nodes = reviewer if "review-requested" in q else authored
        return _json.dumps(
            {
                "data": {
                    "search": {
                        "issueCount": len(nodes),
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": nodes,
                    }
                }
            }
        )

    src_ = Src(GitHubConfig(), runner=runner)
    return src_


def _node(i, **over):
    import json as _json

    from agent_os.demo import scenario

    node = _json.loads(_json.dumps(scenario("base")["author"][i]))
    node.update(over)
    return node


def test_new_pr_after_baseline_unknown_then_conflict_needs_judgment(conn):
    src_ = _scripted(
        [
            ([], []),  # empty baseline
            ([_node(5, mergeable="UNKNOWN")], []),  # new PR, not computed yet
            ([_node(5, mergeable="CONFLICTING")], []),
        ]
    )
    collect_source(conn, src_)
    collect_source(conn, src_)
    s = collect_source(conn, src_)
    assert [(e.kind, e.needs_judgment) for e in s.events] == [("conflict", True)]


def test_re_requested_review_on_same_commit_fires_again(conn):
    first = _node(
        0,
        author={"login": "teammate"},
        timelineItems={"nodes": [{"createdAt": "2026-12-19T09:00:00Z"}]},
    )
    again = _node(
        0,
        author={"login": "teammate"},
        timelineItems={"nodes": [{"createdAt": "2026-12-19T15:00:00Z"}]},
    )
    src_ = _scripted([([], []), ([], [first]), ([], []), ([], [again])])
    collect_source(conn, src_)
    s = collect_source(conn, src_)
    assert ("review_requested", True) in [(e.kind, e.needs_judgment) for e in s.events]
    collect_source(conn, src_)  # owner reviewed; request cleared
    s = collect_source(conn, src_)
    assert ("review_requested", True) in [(e.kind, e.needs_judgment) for e in s.events]


def test_unexpected_adapter_exception_is_recorded(conn):
    class Exploding:
        id = "github"
        kind = "github"

        def collect(self):
            raise PermissionError("gh is not executable")

    s = collect_source(conn, Exploding())
    assert not s.ok and "PermissionError" in s.error
    run = conn.execute("SELECT status, finished_at FROM collect_runs").fetchone()
    assert run["status"] == "error" and run["finished_at"]
    assert conn.execute("SELECT last_status FROM sources").fetchone()[0] == "error"
