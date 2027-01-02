"""Synthetic data for demos, screenshots and tests. Every name here is made up."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

from agent_os.orca import OrcaError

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


def _at(clock: str) -> int:
    return int(datetime.fromisoformat(f"2026-12-19T{clock}:00+00:00").timestamp() * 1000)


BOT = {"kind": "bot", "botId": "bot-builder", "chatId": "chat-1"}
YOU = {"kind": "owner"}


def _item(
    number: int,
    title: str,
    log: list[tuple[str, str, dict, dict]],
    links: list[dict] = (),  # type: ignore[assignment]
    status: str = "in_progress",
    now_titled: str | None = None,
) -> dict[str, Any]:
    """An Item and its events, in the shape ``orca bot item show --json`` prints."""
    log = [("09:00", "made", BOT, {"title": title, "status": "planned"}), *log]
    events = [
        {"id": f"e{number}{n:02}", "kind": kind, "actor": actor, "data": data, "at": _at(clock)}
        for n, (clock, kind, actor, data) in enumerate(log, 1)
    ]
    asks = [e for e in events if "ask" in e["data"]]
    question = {"eventId": asks[-1]["id"], "text": "..."} if status == "needs_you" else None
    return {
        "item": {
            "uid": f"uid-{number}",
            "number": number,
            "owner": {"botId": "bot-builder", "name": "Builder"},
            "title": now_titled or title,
            "status": status,
            "question": question,
            "links": list(links),
            "createdAt": events[0]["at"],
            "updatedAt": events[-1]["at"],
            "lastActivityAt": events[-1]["at"],
        },
        "events": events,
    }


def orca_items() -> list[dict[str, Any]]:
    """Synthetic Items: one overruled recommendation, one two-part question, one still open."""
    drop = {
        "context": "acme/api#60 moved sessions to Redis two releases ago. The old table has had "
        "no reads for 30 days and holds 2.1 GB.",
        "questions": [
            {
                "prompt": "Drop the unused `sessions` table before Friday?",
                "options": [
                    {"label": "Drop it now", "detail": "frees 2.1 GB; only a backup restores it"},
                    {"label": "Rename it first", "detail": "a hidden reader fails loudly"},
                    {"label": "Keep it", "detail": "no risk, the question comes back"},
                ],
                "recommended": 1,
            }
        ],
    }
    release = {
        "context": "Version 2.4 is ready.",
        "questions": [
            {
                "prompt": "Release today?",
                "options": [{"label": "Today"}, {"label": "Monday"}],
                "recommended": 0,
            },
            {
                "prompt": "Which channels get the note?",
                "options": [{"label": "Blog"}, {"label": "Email"}, {"label": "Changelog"}],
                "multi": True,
            },
        ],
    }
    cache = {
        "questions": [
            {
                "prompt": "Merge the cache spike?",
                "options": [{"label": "Merge"}, {"label": "Close it"}],
                "recommended": 1,
            }
        ]
    }
    return [
        _item(
            21,
            "Sessions table in acme/api",
            [
                ("10:00", "commented", BOT, {"text": "...", "ask": drop}),
                ("10:00", "status", BOT, {"from": "in_progress", "to": "needs_you"}),
                ("10:20", "commented", YOU, {"text": "Keep it", "answers": "e2102"}),
                ("10:20", "status", YOU, {"from": "needs_you", "to": "in_progress"}),
                ("11:00", "commented", YOU, {"text": "Keeping it until the audit is over."}),
            ],
            links=[{"kind": "pr", "ref": "acme/api#60", "pr": None}],
            now_titled="Sessions table in acme/api: kept",
        ),
        _item(
            22,
            "Release 2.4",
            [
                ("12:00", "commented", BOT, {"text": "...", "ask": release}),
                (
                    "12:30",
                    "commented",
                    YOU,
                    {
                        "text": "Release today? → Today\n"
                        "Which channels get the note? → Blog, Changelog",
                        "answers": "e2202",
                    },
                ),
            ],
            status="done",
        ),
        _item(
            23,
            "Cache spike",
            [("13:00", "commented", BOT, {"text": "...", "ask": cache})],
            links=[{"kind": "url", "ref": "https://github.com/acme/widgets/pull/99"}],
            status="needs_you",
        ),
        _item(24, "Weekly summary", [("14:00", "commented", BOT, {"text": "Sent."})]),
    ]


def fake_claude(prompt: str) -> dict[str, Any]:
    """Stands in for ``claude -p``: agrees with the agent, abstains without a recommendation."""
    asked = json.loads(prompt[prompt.index("\n{") :])
    number = next(
        (o["number"] for o in asked["options"] if o["label"] == asked["agent_recommends"]), None
    )
    reason = "The agent recommends it." if number else "Nothing hints at the answer."
    reply = {"choice": number, "answer": None, "confidence": 0.7, "reason": reason}
    return {"is_error": False, "result": json.dumps(reply), "modelUsage": {"synthetic-model": {}}}


def fake_orca(args: list[str]) -> dict[str, Any]:
    """Stands in for the read commands of ``orca``, with small pages."""

    def flag(name: str) -> str:
        return args[args.index(name) + 1] if name in args else ""

    if args[:2] == ["bot", "list"]:
        paired = {"id": "bot-paired", "name": "Paired", "server": {"name": "server-1"}}
        return {"bots": [{"id": "bot-builder", "name": "Builder"}, paired]}
    if args[:3] == ["bot", "item", "list"]:
        if flag("--bot") != "bot-builder":  # as Orca answers for a bot on a paired server
            raise OrcaError(f"orca bot item list: No bot named {flag('--bot')}")
        rows, start = [i["item"] for i in orca_items()], int(flag("--cursor") or 0)
        more = {"nextCursor": str(start + 3)} if start + 3 < len(rows) else {}
        return {"items": rows[start : start + 3], **more}
    if args[:3] == ["bot", "item", "show"]:
        found = next(i for i in orca_items() if str(i["item"]["number"]) == args[3])
        ids = [e["id"] for e in found["events"]]
        start = ids.index(flag("--after")) + 1 if "--after" in args else 0
        page = found["events"][start : start + 3]
        more = {"nextCursor": page[-1]["id"]} if start + 3 < len(ids) else {}
        return {"item": found["item"], "events": page, **more}
    raise ValueError(f"the synthetic orca does not know {args}")


class FakeAutomations:
    """Stands in for ``orca automations run|runs``. A run works until ``end`` is called."""

    def __init__(self, runs: list[dict[str, Any]] | None = None) -> None:
        self.runs = runs if runs is not None else []
        self.now: datetime | None = None
        self.blocked = False

    def __call__(self, args: list[str]) -> dict[str, Any]:
        if args[:2] == ["automations", "runs"]:
            return {"runs": self.runs}
        if args[:2] == ["automations", "run"]:
            at = self.now or datetime.now(UTC)
            run = {"id": f"run-{len(self.runs) + 1}", "automationId": args[2], "status": "pending"}
            run["chatSessionId"] = f"chat-{len(self.runs) + 1}"
            self.runs.insert(0, {**run, "createdAt": int(at.timestamp() * 1000)})
            return {"run": self.runs[0]}
        if args[:2] == ["agent", "show"]:
            return {"places": [{"state": "blocked" if self.blocked else "working"}]}
        return fake_orca(args)

    def end(self, status: str = "completed") -> None:
        self.runs[0]["status"] = status
