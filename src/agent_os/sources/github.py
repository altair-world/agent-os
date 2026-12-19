"""GitHub source: open PRs and their CI, read through the signed-in ``gh`` CLI.

Default watch set: open PRs authored by the owner and open PRs requesting the
owner's review, across every repository the account can see. ``repos`` and
``orgs`` in the config narrow that set.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from agent_os.config import GitHubConfig
from agent_os.sources.base import CollectResult, EventDraft, SourceError, WorkItemSnapshot

SOURCE_ID = "github"
PAGE_SIZE = 50

SEARCH_QUERY = """
query($q: String!, $first: Int!, $after: String) {
  search(query: $q, type: ISSUE, first: $first, after: $after) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number title url isDraft state mergeable reviewDecision
        createdAt updatedAt headRefName
        repository { nameWithOwner }
        author { login }
        commits(last: 1) {
          nodes {
            commit {
              oid
              statusCheckRollup {
                state
                contexts(first: 50) {
                  totalCount
                  nodes {
                    __typename
                    ... on CheckRun { name status conclusion detailsUrl }
                    ... on StatusContext { context state targetUrl }
                  }
                }
              }
            }
          }
        }
      }
    }
  }
}
"""

ROLE_QUALIFIERS = {
    "author": "author:@me",
    "reviewer": "review-requested:@me",
}

PASS_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
FAIL_CONCLUSIONS = {
    "FAILURE",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
}

Runner = Callable[[list[str]], str]


def gh_runner(command: str = "gh", timeout: int = 60) -> Runner:
    def run(args: list[str]) -> str:
        try:
            proc = subprocess.run(
                [command, *args], capture_output=True, text=True, timeout=timeout, check=False
            )
        except FileNotFoundError as exc:
            raise SourceError(f"{command} not found; install the GitHub CLI") from exc
        except subprocess.TimeoutExpired as exc:
            raise SourceError(f"{command} timed out after {timeout}s") from exc
        if proc.returncode != 0:
            raise SourceError(f"{command} failed: {proc.stderr.strip()[:500]}")
        return proc.stdout

    return run


def build_queries(cfg: GitHubConfig) -> list[tuple[str, str]]:
    """(role, search query) pairs covering the configured watch set."""
    roles = []
    if cfg.include_authored:
        roles.append("author")
    if cfg.include_review_requested:
        roles.append("reviewer")
    scopes = [f"repo:{r}" for r in cfg.repos] + [f"org:{o}" for o in cfg.orgs] or [""]
    queries = []
    for role in roles:
        for scope in scopes:
            parts = ["is:pr", "is:open", "archived:false", ROLE_QUALIFIERS[role], scope]
            queries.append((role, " ".join(p for p in parts if p)))
    return queries


def classify_check(node: dict[str, Any]) -> dict[str, Any]:
    if node.get("__typename") == "StatusContext":
        state = node.get("state") or "PENDING"
        bucket = {"SUCCESS": "pass", "FAILURE": "fail", "ERROR": "fail"}.get(state, "running")
        return {
            "name": node.get("context") or "status",
            "state": state,
            "bucket": bucket,
            "url": node.get("targetUrl") or "",
        }
    status = node.get("status") or "QUEUED"
    conclusion = node.get("conclusion")
    if status != "COMPLETED":
        bucket, state = "running", status
    elif conclusion in FAIL_CONCLUSIONS:
        bucket, state = "fail", conclusion
    elif conclusion in PASS_CONCLUSIONS:
        bucket, state = "pass", conclusion
    else:
        bucket, state = "pass", conclusion or "COMPLETED"
    return {
        "name": node.get("name") or "check",
        "state": state,
        "bucket": bucket,
        "url": node.get("detailsUrl") or "",
    }


def ci_from(rollup: dict[str, Any] | None, checks: list[dict[str, Any]]) -> str:
    if rollup and rollup.get("state"):
        state = rollup["state"]
        if state == "SUCCESS":
            return "passing"
        if state in ("FAILURE", "ERROR"):
            return "failing"
        return "running"
    if not checks:
        return "none"
    buckets = {c["bucket"] for c in checks}
    if "fail" in buckets:
        return "failing"
    if "running" in buckets:
        return "running"
    return "passing"


def pr_status(
    roles: set[str], ci: str, review: str | None, merge: str, draft: bool, failing: list[str]
) -> tuple[str, str]:
    if "author" not in roles:
        return "needs_you", "review requested"
    if ci == "failing":
        names = ", ".join(failing[:3]) + (" ..." if len(failing) > 3 else "")
        return "failed", f"CI failing: {names}" if names else "CI failing"
    if merge == "CONFLICTING":
        return "needs_you", "merge conflict"
    if review == "CHANGES_REQUESTED":
        return "needs_you", "changes requested"
    if "reviewer" in roles:
        return "needs_you", "review requested"
    if ci == "running":
        return "running", "checks running"
    if draft:
        return "waiting", "draft"
    if review == "APPROVED" and merge == "MERGEABLE":
        return "needs_you", "approved, ready to merge"
    if review == "REVIEW_REQUIRED":
        return "waiting", "awaiting review"
    return "waiting", "checks passed" if ci == "passing" else "open"


def snapshot_from_node(node: dict[str, Any], roles: set[str]) -> WorkItemSnapshot:
    repo = node["repository"]["nameWithOwner"]
    commits = (node.get("commits") or {}).get("nodes") or []
    commit = commits[0]["commit"] if commits else {}
    rollup = commit.get("statusCheckRollup")
    contexts = (rollup or {}).get("contexts") or {}
    checks = [classify_check(n) for n in contexts.get("nodes") or [] if n]
    ci = ci_from(rollup, checks)
    failing = [c["name"] for c in checks if c["bucket"] == "fail"]
    review = node.get("reviewDecision")
    merge = node.get("mergeable") or "UNKNOWN"
    draft = bool(node.get("isDraft"))
    status, reason = pr_status(roles, ci, review, merge, draft, failing)
    return WorkItemSnapshot(
        source_id=SOURCE_ID,
        external_id=f"{repo}#{node['number']}",
        kind="pull_request",
        title=node.get("title") or "",
        url=node.get("url") or "",
        project=repo,
        author=(node.get("author") or {}).get("login") or "",
        roles=tuple(sorted(roles)),
        state="open",
        status=status,
        status_reason=reason,
        ci_state=ci,
        external_updated_at=node.get("updatedAt"),
        details={
            "number": node["number"],
            "head_sha": commit.get("oid") or "",
            "head_ref": node.get("headRefName") or "",
            "is_draft": draft,
            "review_decision": review,
            "mergeable": merge,
            "checks": checks,
            "checks_total": contexts.get("totalCount", len(checks)),
            "failing_checks": failing,
            "created_at": node.get("createdAt"),
        },
    )


class GitHubSource:
    id = SOURCE_ID
    kind = "github"

    def __init__(self, cfg: GitHubConfig, runner: Runner | None = None) -> None:
        self.cfg = cfg
        self.run = runner or gh_runner(cfg.gh_command)

    def _search(self, query: str, budget: int) -> tuple[list[dict[str, Any]], bool]:
        nodes: list[dict[str, Any]] = []
        after: str | None = None
        while budget > len(nodes):
            args = [
                "api",
                "graphql",
                "-f",
                f"query={SEARCH_QUERY}",
                "-f",
                f"q={query}",
                "-F",
                f"first={min(PAGE_SIZE, budget - len(nodes))}",
            ]
            if after:
                args += ["-f", f"after={after}"]
            raw = self.run(args)
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise SourceError(f"gh returned invalid JSON: {exc}") from exc
            if payload.get("errors"):
                raise SourceError(f"GitHub GraphQL error: {payload['errors'][0].get('message')}")
            search = payload["data"]["search"]
            nodes.extend(n for n in search["nodes"] if n and "number" in n)
            page = search["pageInfo"]
            if not page["hasNextPage"]:
                return nodes, True
            after = page["endCursor"]
        return nodes, False

    def collect(self) -> CollectResult:
        found: dict[str, tuple[dict[str, Any], set[str]]] = {}
        complete = True
        warnings: list[str] = []
        for role, query in build_queries(self.cfg):
            budget = self.cfg.max_items - len(found)
            if budget <= 0:
                complete = False
                warnings.append(f"max_items={self.cfg.max_items} reached; skipped: {query}")
                continue
            nodes, done = self._search(query, budget)
            if not done:
                complete = False
                warnings.append(f"truncated at max_items={self.cfg.max_items}: {query}")
            for node in nodes:
                key = f"{node['repository']['nameWithOwner']}#{node['number']}"
                entry = found.setdefault(key, (node, set()))
                entry[1].add(role)
        items = [snapshot_from_node(node, roles) for node, roles in found.values()]
        return CollectResult(items=items, complete=complete, warnings=warnings)

    def reconcile(self, old: WorkItemSnapshot | None, new: WorkItemSnapshot) -> WorkItemSnapshot:
        """Carry the last known merge state over GitHub's transient ``UNKNOWN``.

        GitHub computes mergeability lazily, so a PR flips to ``UNKNOWN`` after
        every push or base-branch move. Without this, a conflict that already
        existed would look new the moment GitHub finishes computing it.
        """
        d = dict(new.details)
        merge = d.get("mergeable")
        if merge and merge != "UNKNOWN":
            d["merge_known"] = merge
        else:
            d["merge_known"] = (old.details.get("merge_known") if old else None) or None
        roles = set(new.roles)
        status, reason = pr_status(
            roles,
            new.ci_state or "none",
            d.get("review_decision"),
            d["merge_known"] or "UNKNOWN",
            bool(d.get("is_draft")),
            d.get("failing_checks") or [],
        )
        return replace(new, details=d, status=status, status_reason=reason)

    def state_key(self, snap: WorkItemSnapshot) -> dict[str, Any]:
        d = snap.details
        return {
            "title": snap.title,
            "status": snap.status,
            "ci": snap.ci_state,
            "roles": list(snap.roles),
            "head": d.get("head_sha"),
            "merge": d.get("merge_known"),
            "review": d.get("review_decision"),
            "draft": d.get("is_draft"),
            "failing": d.get("failing_checks"),
        }

    def diff(self, old: WorkItemSnapshot | None, new: WorkItemSnapshot) -> list[EventDraft]:
        ext = new.external_id
        d = new.details
        head = d.get("head_sha") or "nohead"
        is_author = "author" in new.roles
        events: list[EventDraft] = []

        def key(kind: str) -> str:
            return f"{SOURCE_ID}:{ext}:{kind}:{head}"

        if old is None:
            events.append(EventDraft("item_new", f"Now watching {ext}: {new.title}"))
        od = old.details if old else {}

        failing_now = new.ci_state == "failing"
        failing_before = old is not None and old.ci_state == "failing"
        head_moved = old is not None and od.get("head_sha") != d.get("head_sha")
        if failing_now and (not failing_before or head_moved):
            names = ", ".join(d.get("failing_checks") or []) or "unknown check"
            events.append(
                EventDraft(
                    "ci_failed",
                    f"CI failing on {ext}: {names}",
                    needs_judgment=is_author,
                    dedupe_key=key("ci_failed"),
                    data={"failing_checks": d.get("failing_checks")},
                )
            )
        elif failing_before and new.ci_state == "passing":
            events.append(EventDraft("ci_recovered", f"CI passing again on {ext}"))

        was_reviewer = old is not None and "reviewer" in old.roles
        if "reviewer" in new.roles and not was_reviewer:
            events.append(
                EventDraft(
                    "review_requested",
                    f"Review requested on {ext}: {new.title}",
                    needs_judgment=True,
                    dedupe_key=key("review_requested"),
                )
            )
        elif was_reviewer and "reviewer" not in new.roles:
            events.append(EventDraft("review_request_cleared", f"Review request cleared on {ext}"))

        known_before = od.get("merge_known")
        if d.get("merge_known") == "CONFLICTING" and known_before != "CONFLICTING":
            # A conflict counts as new only against a known clean state (or a new PR);
            # the first time GitHub resolves an old UNKNOWN is not a change.
            fresh = old is None or known_before is not None
            events.append(
                EventDraft(
                    "conflict",
                    f"Merge conflict on {ext}",
                    needs_judgment=is_author and fresh,
                    dedupe_key=key("conflict"),
                )
            )

        review = d.get("review_decision")
        if old is not None and review != od.get("review_decision") and review:
            judged = is_author and review == "CHANGES_REQUESTED"
            events.append(
                EventDraft(
                    "review_changed",
                    f"Review on {ext} is now {review.lower().replace('_', ' ')}",
                    needs_judgment=judged,
                    dedupe_key=key("changes_requested") if judged else None,
                )
            )

        if head_moved:
            events.append(EventDraft("pushed", f"New commits on {ext}", data={"head_sha": head}))
        return events
