from __future__ import annotations

import json

import pytest

from agent_os.config import GitHubConfig
from agent_os.demo import FakeGh, scenario
from agent_os.sources.base import SourceError
from agent_os.sources.github import GitHubSource, build_queries, classify_check, snapshot_from_node


def by_id(items):
    return {i.external_id: i for i in items}


def test_default_queries_cover_authored_and_review_requested():
    queries = build_queries(GitHubConfig())
    assert queries == [
        ("author", "is:pr is:open archived:false author:@me"),
        ("reviewer", "is:pr is:open archived:false review-requested:@me"),
    ]


def test_queries_scoped_to_repos_and_orgs():
    queries = build_queries(
        GitHubConfig(repos=["acme/api"], orgs=["example-org"], include_review_requested=False)
    )
    assert [q for _, q in queries] == [
        "is:pr is:open archived:false author:@me repo:acme/api",
        "is:pr is:open archived:false author:@me org:example-org",
    ]


def test_collect_maps_statuses():
    result = GitHubSource(GitHubConfig(), runner=FakeGh("base")).collect()
    assert result.complete
    items = by_id(result.items)
    assert items["acme/widgets#101"].status == "failed"
    assert items["acme/widgets#101"].ci_state == "failing"
    assert "unit-tests" in items["acme/widgets#101"].status_reason
    assert items["acme/widgets#102"].status == "running"
    assert items["acme/api#60"].status == "needs_you"
    assert items["acme/api#60"].status_reason == "merge conflict"
    assert items["acme/docs#12"].status_reason == "approved, ready to merge"
    assert items["acme/widgets#99"].status == "waiting"
    assert items["acme/widgets#99"].ci_state == "none"
    assert items["acme/api#57"].roles == ("reviewer",)
    assert items["acme/api#57"].status == "needs_you"
    assert items["example-org/infra#7"].status_reason == "awaiting review"


def test_roles_merge_when_pr_in_both_queries():
    data = scenario("base")
    both = data["author"][0]

    def runner(args):
        q = next(a for a in args if a.startswith("q="))
        nodes = [both]
        return json.dumps(
            {
                "data": {
                    "search": {
                        "issueCount": 1,
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": nodes,
                    }
                },
                "q": q,
            }
        )

    items = GitHubSource(GitHubConfig(), runner=runner).collect().items
    assert len(items) == 1
    assert items[0].roles == ("author", "reviewer")


def test_pagination_and_truncation():
    fake = FakeGh("base")
    src = GitHubSource(GitHubConfig(include_review_requested=False, max_items=4), runner=fake)
    result = src.collect()
    assert len(result.items) == 4
    assert result.complete is False
    assert result.warnings


def test_scope_filter_in_fake():
    src = GitHubSource(GitHubConfig(repos=["acme/api"]), runner=FakeGh("base"))
    ids = {i.external_id for i in src.collect().items}
    assert ids == {"acme/api#60", "acme/api#57"}


def test_graphql_error_raises():
    def runner(args):
        return json.dumps({"errors": [{"message": "Bad credentials"}]})

    with pytest.raises(SourceError, match="Bad credentials"):
        GitHubSource(GitHubConfig(), runner=runner).collect()


def test_invalid_json_raises():
    with pytest.raises(SourceError):
        GitHubSource(GitHubConfig(), runner=lambda args: "not json").collect()


def test_missing_gh_binary():
    from agent_os.sources.github import gh_runner

    with pytest.raises(SourceError, match="not found"):
        gh_runner("definitely-not-a-real-gh-binary")(["--version"])


@pytest.mark.parametrize(
    ("node", "bucket"),
    [
        (
            {"__typename": "CheckRun", "name": "a", "status": "COMPLETED", "conclusion": "FAILURE"},
            "fail",
        ),
        (
            {"__typename": "CheckRun", "name": "a", "status": "IN_PROGRESS", "conclusion": None},
            "running",
        ),
        (
            {"__typename": "CheckRun", "name": "a", "status": "COMPLETED", "conclusion": "SKIPPED"},
            "pass",
        ),
        ({"__typename": "StatusContext", "context": "ci/x", "state": "ERROR"}, "fail"),
        ({"__typename": "StatusContext", "context": "ci/x", "state": "PENDING"}, "running"),
    ],
)
def test_classify_check(node, bucket):
    assert classify_check(node)["bucket"] == bucket


def test_snapshot_without_rollup_uses_checks():
    node = scenario("base")["author"][0]
    node = json.loads(json.dumps(node))
    node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["state"] = None
    snap = snapshot_from_node(node, {"author"})
    assert snap.ci_state == "failing"


def test_pagination_follows_cursor():
    fake = FakeGh("base")
    src = GitHubSource(GitHubConfig(include_review_requested=False), runner=fake, page_size=2)
    result = src.collect()
    assert result.complete and len(result.items) == 6
    afters = [a for call in fake.calls for a in call if a.startswith("after=")]
    assert afters == ["after=2", "after=4"]


def test_review_state_falls_back_to_latest_reviews():
    from agent_os.sources.github import review_state

    assert review_state({"reviewDecision": "APPROVED"}) == "APPROVED"
    node = {
        "reviewDecision": None,
        "latestOpinionatedReviews": {
            "nodes": [{"state": "APPROVED"}, {"state": "CHANGES_REQUESTED"}]
        },
    }
    assert review_state(node) == "CHANGES_REQUESTED"
    node["latestOpinionatedReviews"]["nodes"] = [{"state": "APPROVED"}]
    assert review_state(node) == "APPROVED"
    assert review_state({"reviewDecision": None}) is None


def test_unprotected_repo_changes_requested_needs_you():
    node = json.loads(json.dumps(scenario("base")["author"][5]))
    node["reviewDecision"] = None
    node["latestOpinionatedReviews"] = {"nodes": [{"state": "CHANGES_REQUESTED"}]}
    snap = snapshot_from_node(node, {"author"})
    assert (snap.status, snap.status_reason) == ("needs_you", "changes requested")


def test_partial_graphql_errors_keep_data_and_mark_incomplete():
    good = scenario("base")["author"][:2]

    def runner(args):
        return json.dumps(
            {
                "data": {
                    "search": {
                        "issueCount": 3,
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [*good, None],
                    }
                },
                "errors": [{"message": "Resource protected by organization SAML enforcement"}],
            }
        )

    result = GitHubSource(GitHubConfig(include_review_requested=False), runner=runner).collect()
    assert len(result.items) == 2
    assert result.complete is False
    assert any("SAML" in w for w in result.warnings)


def test_gh_runner_keeps_stdout_with_data_on_nonzero_exit():
    from agent_os.sources.github import gh_runner

    run = gh_runner("sh")
    out = run(["-c", 'echo \'{"data": {"search": null}}\'; exit 1'])
    assert json.loads(out)["data"] == {"search": None}
    with pytest.raises(SourceError, match="failed"):
        run(["-c", "echo boom >&2; exit 1"])


def test_gh_runner_permission_error(tmp_path):
    from agent_os.sources.github import gh_runner

    not_exec = tmp_path / "gh"
    not_exec.write_text("#!/bin/sh\n")
    with pytest.raises(SourceError, match="could not run"):
        gh_runner(str(not_exec))(["--version"])
