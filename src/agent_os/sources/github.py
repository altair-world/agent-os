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
        latestOpinionatedReviews(first: 20, writersOnly: true) { nodes { state } }
        timelineItems(itemTypes: [REVIEW_REQUESTED_EVENT], last: 1) {
          nodes { ... on ReviewRequestedEvent { createdAt } }
        }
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


def _has_data(text: str) -> bool:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and isinstance(payload.get("data"), dict)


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
        except OSError as exc:
            raise SourceError(f"{command} could not run: {exc}") from exc
        # GraphQL partial errors (an SSO-protected org, a deleted repo) make gh exit
        # non-zero while stdout still carries usable data; let the caller keep it.
        if proc.returncode != 0 and not _has_data(proc.stdout):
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


def review_state(node: dict[str, Any]) -> str | None:
    """GitHub's review decision, or one derived from the latest reviews.

    ``reviewDecision`` is null on branches without required reviews, so fall back
    to the latest approving or change-requesting review of each writer.
    """
    decision = node.get("reviewDecision")
    if decision:
        return decision
    states = {
        (r or {}).get("state")
        for r in ((node.get("latestOpinionatedReviews") or {}).get("nodes") or [])
    }
    if "CHANGES_REQUESTED" in states:
        return "CHANGES_REQUESTED"
    if "APPROVED" in states:
        return "APPROVED"
    return None


def last_review_request(node: dict[str, Any]) -> str | None:
    events = (node.get("timelineItems") or {}).get("nodes") or []
    times = [e.get("createdAt") for e in events if e and e.get("createdAt")]
    return times[-1] if times else None


def snapshot_from_node(node: dict[str, Any], roles: set[str]) -> WorkItemSnapshot:
    repo = node["repository"]["nameWithOwner"]
    commits = (node.get("commits") or {}).get("nodes") or []
    commit = commits[0]["commit"] if commits else {}
    rollup = commit.get("statusCheckRollup")
    contexts = (rollup or {}).get("contexts") or {}
    checks = [classify_check(n) for n in contexts.get("nodes") or [] if n]
    ci = ci_from(rollup, checks)
    failing = [c["name"] for c in checks if c["bucket"] == "fail"]
    review = review_state(node)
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
            "review_requested_at": last_review_request(node),
        },
    )


class GitHubSource:
    id = SOURCE_ID
    kind = "github"

    def __init__(
        self, cfg: GitHubConfig, runner: Runner | None = None, page_size: int = PAGE_SIZE
    ) -> None:
        self.cfg = cfg
        self.run = runner or gh_runner(cfg.gh_command)
        self.page_size = page_size

    def _search(self, query: str, budget: int) -> tuple[list[dict[str, Any]], bool, list[str]]:
        """Nodes for one search; ``done`` is False if truncated or partly failed."""
        nodes: list[dict[str, Any]] = []
        warnings: list[str] = []
        after: str | None = None
        partial = False
        while budget > len(nodes):
            args = [
                "api",
                "graphql",
                "-f",
                f"query={SEARCH_QUERY}",
                "-f",
                f"q={query}",
                "-F",
                f"first={min(self.page_size, budget - len(nodes))}",
            ]
            if after:
                args += ["-f", f"after={after}"]
            raw = self.run(args)
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise SourceError(f"gh returned invalid JSON: {exc}") from exc
            errors = payload.get("errors") or []
            search = (payload.get("data") or {}).get("search")
            if not isinstance(search, dict):
                message = errors[0].get("message") if errors else "no search result"
                raise SourceError(f"GitHub GraphQL error: {message}")
            if errors:
                partial = True
                warnings += [
                    f"GitHub GraphQL error (partial result): {e.get('message')}" for e in errors[:3]
                ]
            nodes.extend(n for n in search.get("nodes") or [] if n and "number" in n)
            page = search.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                return nodes, not partial, warnings
            after = page.get("endCursor")
        warnings.append(f"truncated at max_items={self.cfg.max_items}: {query}")
        return nodes, False, warnings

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
            nodes, done, notes = self._search(query, budget)
            warnings += notes
            if not done:
                complete = False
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

    @staticmethod
    def judgment_key(snap: WorkItemSnapshot, kind: str) -> str:
        """Dedupe key shared by change events and the current-state importer."""
        d = snap.details
        head = d.get("head_sha") or "nohead"
        if kind == "review_requested":
            # The request time, so a re-request on the same commit is new.
            return f"{SOURCE_ID}:{snap.external_id}:review_requested:" + (
                d.get("review_requested_at") or head
            )
        return f"{SOURCE_ID}:{snap.external_id}:{kind}:{head}"

    def current_triggers(self, snap: WorkItemSnapshot) -> list[EventDraft]:
        """Judgment-worthy facts true right now, as events with the usual dedupe keys."""
        d = snap.details
        ext = snap.external_id
        author = "author" in snap.roles
        out = []
        if author and snap.ci_state == "failing":
            names = ", ".join(d.get("failing_checks") or []) or "unknown check"
            out.append(
                EventDraft(
                    "ci_failed",
                    f"CI failing on {ext}: {names}",
                    True,
                    self.judgment_key(snap, "ci_failed"),
                    {"failing_checks": d.get("failing_checks")},
                )
            )
        if "reviewer" in snap.roles:
            out.append(
                EventDraft(
                    "review_requested",
                    f"Review requested on {ext}: {snap.title}",
                    True,
                    self.judgment_key(snap, "review_requested"),
                )
            )
        if author and d.get("merge_known") == "CONFLICTING":
            out.append(
                EventDraft(
                    "conflict",
                    f"Merge conflict on {ext}",
                    True,
                    self.judgment_key(snap, "conflict"),
                )
            )
        if author and d.get("review_decision") == "CHANGES_REQUESTED":
            out.append(
                EventDraft(
                    "review_changed",
                    f"Review on {ext} is now changes requested",
                    True,
                    self.judgment_key(snap, "changes_requested"),
                )
            )
        return out

    def diff(self, old: WorkItemSnapshot | None, new: WorkItemSnapshot) -> list[EventDraft]:
        ext = new.external_id
        d = new.details
        head = d.get("head_sha") or "nohead"
        is_author = "author" in new.roles
        events: list[EventDraft] = []

        def key(kind: str) -> str:
            return self.judgment_key(new, kind)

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
            # GitHub works out merge states late. A PR whose state was still unknown at
            # the baseline may have had the conflict all along, so its first known state
            # completes the baseline and is not a change.
            late_baseline = old is not None and known_before is None and old.baseline
            if not late_baseline:
                events.append(
                    EventDraft(
                        "conflict",
                        f"Merge conflict on {ext}",
                        needs_judgment=is_author,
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
