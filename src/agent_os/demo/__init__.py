"""Synthetic data for demos, screenshots and tests. Every name here is made up."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

OWNER = "octo-dev"


def _check(name: str, status: str = "COMPLETED", conclusion: str | None = "SUCCESS") -> dict:
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "detailsUrl": f"https://github.com/acme/actions/runs/{sum(map(ord, name)) * 7}",
    }


def _pr(
    repo: str,
    number: int,
    title: str,
    *,
    author: str = OWNER,
    draft: bool = False,
    mergeable: str = "MERGEABLE",
    review: str | None = "REVIEW_REQUIRED",
    sha: str = "a1b2c3",
    rollup: str | None = "SUCCESS",
    checks: list[dict] | None = None,
    updated: str = "2026-12-19T10:00:00Z",
    reviews: list[str] | None = None,
    requested_at: str | None = None,
) -> dict[str, Any]:
    checks = checks if checks is not None else [_check("tests"), _check("lint")]
    status = None
    if rollup is not None:
        status = {"state": rollup, "contexts": {"totalCount": len(checks), "nodes": checks}}
    return {
        "number": number,
        "title": title,
        "url": f"https://github.com/{repo}/pull/{number}",
        "isDraft": draft,
        "state": "OPEN",
        "mergeable": mergeable,
        "reviewDecision": review,
        "createdAt": "2026-12-15T09:00:00Z",
        "updatedAt": updated,
        "headRefName": f"topic-{number}",
        "repository": {"nameWithOwner": repo},
        "author": {"login": author},
        "latestOpinionatedReviews": {"nodes": [{"state": r} for r in reviews or []]},
        "timelineItems": {"nodes": [{"createdAt": requested_at}] if requested_at else []},
        "commits": {"nodes": [{"commit": {"oid": f"{sha}{number}", "statusCheckRollup": status}}]},
    }


def scenario(name: str = "base") -> dict[str, list[dict[str, Any]]]:
    """Synthetic GraphQL search results keyed by role: ``base`` then ``changed``."""
    authored = [
        _pr(
            "acme/widgets",
            101,
            "Add retry to webhook sender",
            rollup="FAILURE",
            checks=[_check("unit-tests", conclusion="FAILURE"), _check("lint")],
            updated="2026-12-19T11:40:00Z",
        ),
        _pr(
            "acme/widgets",
            102,
            "Bump web framework to 0.115",
            rollup="PENDING",
            checks=[_check("unit-tests", status="IN_PROGRESS", conclusion=None), _check("lint")],
            updated="2026-12-19T11:55:00Z",
        ),
        _pr(
            "acme/api",
            60,
            "Refactor auth middleware",
            mergeable="CONFLICTING",
            updated="2026-12-18T16:20:00Z",
        ),
        _pr(
            "acme/docs",
            12,
            "Document webhook payloads",
            review="APPROVED",
            updated="2026-12-19T08:05:00Z",
        ),
        _pr(
            "acme/widgets",
            99,
            "Spike: new cache layer",
            draft=True,
            rollup=None,
            checks=[],
            review=None,
            updated="2026-12-17T13:00:00Z",
        ),
        _pr("example-org/infra", 7, "Add staging bucket", updated="2026-12-18T09:30:00Z"),
    ]
    reviewer = [
        _pr(
            "acme/api",
            57,
            "Rate-limit public endpoints",
            author="teammate-a",
            updated="2026-12-19T09:15:00Z",
            requested_at="2026-12-19T09:10:00Z",
        ),
    ]
    if name == "changed":
        authored[1] = _pr(
            "acme/widgets",
            102,
            "Bump web framework to 0.115",
            rollup="FAILURE",
            checks=[_check("unit-tests", conclusion="FAILURE"), _check("lint")],
            updated="2026-12-19T12:10:00Z",
        )
        authored = [pr for pr in authored if pr["number"] != 12]  # merged
        reviewer.append(
            _pr(
                "acme/api",
                61,
                "Add audit log table",
                author="teammate-b",
                updated="2026-12-19T12:05:00Z",
                requested_at="2026-12-19T12:01:00Z",
            )
        )
    elif name != "base":
        raise ValueError(f"unknown scenario {name!r}")
    return {"author": authored, "reviewer": reviewer}


class FakeGh:
    """Stands in for ``gh api graphql``; records every call."""

    def __init__(self, scenario_name: str = "base") -> None:
        self.scenario_name = scenario_name
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args)
        fields = {}
        for i, arg in enumerate(args):
            if arg in ("-f", "-F") and i + 1 < len(args):
                key, _, value = args[i + 1].partition("=")
                fields[key] = value
        query = fields.get("q", "")
        data = scenario(self.scenario_name)
        nodes = data["author"] if "author:@me" in query else data["reviewer"]
        repo = re.search(r"repo:(\S+)", query)
        org = re.search(r"org:(\S+)", query)
        if repo:
            nodes = [n for n in nodes if n["repository"]["nameWithOwner"] == repo.group(1)]
        if org:
            nodes = [
                n for n in nodes if n["repository"]["nameWithOwner"].split("/")[0] == org.group(1)
            ]
        start = int(fields.get("after") or 0)
        first = int(fields.get("first") or 50)
        page = nodes[start : start + first]
        more = start + first < len(nodes)
        return json.dumps(
            {
                "data": {
                    "search": {
                        "issueCount": len(nodes),
                        "pageInfo": {
                            "hasNextPage": more,
                            "endCursor": str(start + first) if more else None,
                        },
                        "nodes": page,
                    }
                }
            }
        )


def agent_brief(now: datetime) -> dict[str, Any]:
    """A brief as an agent would file it (synthetic)."""
    return {
        "title": "Drop the legacy sessions table in acme/api",
        "bottom_line": "Approve dropping the unused sessions table before Friday's release, "
        "or keep it one more cycle.",
        "situation": "acme/api#60 moved sessions to Redis two releases ago. The table has had "
        "no reads for 30 days. It holds 2.1 GB.",
        "options": [
            {
                "key": "A",
                "label": "Drop it in this release",
                "consequences": "Frees 2.1 GB; cannot be undone without the nightly backup.",
            },
            {
                "key": "B",
                "label": "Rename it now, drop next release",
                "consequences": "A hidden reader fails loudly but recoverably; one more cycle of "
                "storage.",
            },
            {
                "key": "C",
                "label": "Keep it",
                "consequences": "No risk, no cleanup; the question comes back.",
            },
        ],
        "recommendation": "B",
        "recommendation_why": "Renaming flushes out any reader we missed while staying "
        "reversible; one more cycle of storage is cheap.",
        "risk_level": "high",
        "reversibility": "costly",
        "risk_notes": "If a hidden reader exists it errors after the rename; renaming back "
        "restores it in seconds.",
        "deadline": (now + timedelta(hours=30)).isoformat(timespec="seconds"),
        "default_option": "C",
        "work_item": "acme/api#60",
        "source": "claude-code:api-cleanup",
        "dedupe_key": "acme/api#60:drop-sessions-table",
    }
