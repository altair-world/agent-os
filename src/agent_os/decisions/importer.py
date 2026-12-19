"""Open briefs from source events: a failing CI run, a review request, a conflict.

The templates are deterministic. The watcher (phase 4) can ask ``claude -p`` to
draft a richer brief, and falls back to these when AI is off or fails. The
dedupe key of a brief equals the dedupe key of the event that caused it, so the
same event never produces two briefs, whichever path files it.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from agent_os.decisions.brief import Brief, Option
from agent_os.decisions.service import Filed, file_brief
from agent_os.sources.base import WorkItemSnapshot
from agent_os.store import insert_event

JUDGMENT_KINDS = ("ci_failed", "review_requested", "conflict", "review_changed")
DEFAULT_DEADLINE_HOURS = 24


def _deadline(now: datetime, hours: int = DEFAULT_DEADLINE_HOURS) -> str:
    return (now + timedelta(hours=hours)).astimezone(UTC).isoformat(timespec="seconds")


def _check_lines(details: dict[str, Any]) -> str:
    failing = [c for c in details.get("checks", []) if c.get("bucket") == "fail"]
    if not failing:
        return "- (no failing check details reported)"
    return "\n".join(
        f"- {c['name']}: {c['state'].lower()} {c.get('url') or ''}".rstrip() for c in failing
    )


def ci_failed(item: dict[str, Any], details: dict[str, Any], key: str, now: datetime) -> Brief:
    ext, title = item["external_id"], item["title"]
    failing = ", ".join(details.get("failing_checks") or []) or "a check"
    return Brief(
        title=f"CI failing on {ext}",
        bottom_line=f'{failing} fails on "{title}". Decide who fixes it.',
        situation=(
            f"{ext} ({item['url']}) on branch {details.get('head_ref', '?')} at "
            f"{(details.get('head_sha') or '')[:7]}.\nFailing checks:\n{_check_lines(details)}"
        ),
        options=[
            Option(
                "A",
                "Dispatch an agent to fix it",
                "An agent reads the failing log and pushes a fix. Costs agent time; the PR "
                "stays blocked until it lands.",
            ),
            Option(
                "B",
                "Re-run the failed checks",
                "Cheap and right if the failure is flaky; wastes a cycle if it is real.",
            ),
            Option(
                "C",
                "I will fix it myself",
                "Takes your time; fastest when the cause is obvious to you.",
            ),
            Option(
                "D",
                "Leave it for now",
                "Nothing happens; the PR stays red and keeps showing as failed.",
            ),
        ],
        recommendation="A",
        recommendation_why=(
            "A failure on a fresh push is usually real, and an agent can read the log and "
            "try a fix without spending your attention."
        ),
        risk_level="low",
        reversibility="reversible",
        risk_notes="A fix is a new commit on the PR branch; it can be reverted or force-pushed.",
        deadline=_deadline(now),
        default_option="D",
        work_item=ext,
        source="importer",
        dedupe_key=key,
        links=[item["url"]] if item.get("url") else [],
    )


def review_requested(
    item: dict[str, Any], details: dict[str, Any], key: str, now: datetime
) -> Brief:
    ext, title = item["external_id"], item["title"]
    author = item.get("author") or "someone"
    return Brief(
        title=f"Review requested: {ext}",
        bottom_line=f'{author} asks for your review of "{title}". Decide how to handle it.',
        situation=(
            f"{ext} ({item['url']}), CI {item.get('ci_state') or 'unknown'}, review state "
            f"{(details.get('review_decision') or 'none').lower()}."
        ),
        options=[
            Option(
                "A", "Review it now", "Unblocks the author soonest; costs your focused time now."
            ),
            Option(
                "B",
                "Have an agent pre-review, then skim",
                "An agent flags mechanical issues first so your time goes to design "
                "questions; its summary can miss context.",
            ),
            Option("C", "Decline or reassign", "Frees you; the author waits for another reviewer."),
        ],
        recommendation="B",
        recommendation_why=(
            "A pre-review catches the mechanical problems cheaply and leaves you the "
            "judgment calls."
        ),
        risk_level="low",
        reversibility="reversible",
        deadline=_deadline(now),
        default_option="A",
        work_item=ext,
        source="importer",
        dedupe_key=key,
        links=[item["url"]] if item.get("url") else [],
    )


def conflict(item: dict[str, Any], details: dict[str, Any], key: str, now: datetime) -> Brief:
    ext, title = item["external_id"], item["title"]
    return Brief(
        title=f"Merge conflict on {ext}",
        bottom_line=f'"{title}" no longer merges cleanly. Decide who resolves it.',
        situation=f"{ext} ({item['url']}) on branch {details.get('head_ref', '?')} conflicts "
        "with its base branch.",
        options=[
            Option(
                "A",
                "Agent rebases and resolves",
                "Fast; a wrong resolution can silently drop changes, so read its diff.",
            ),
            Option("B", "I will rebase it myself", "Safest for tricky conflicts; costs your time."),
            Option(
                "C",
                "Close the PR",
                "Right if the base moved past it; the work is lost unless reopened.",
            ),
        ],
        recommendation="A",
        recommendation_why="Most conflicts are mechanical; reviewing the agent's resolution "
        "costs less than doing it.",
        risk_level="medium",
        reversibility="reversible",
        risk_notes="A bad resolution can drop changes; the old head stays in the PR history.",
        deadline=_deadline(now),
        default_option="B",
        work_item=ext,
        source="importer",
        dedupe_key=key,
        links=[item["url"]] if item.get("url") else [],
    )


def changes_requested(
    item: dict[str, Any], details: dict[str, Any], key: str, now: datetime
) -> Brief:
    ext, title = item["external_id"], item["title"]
    return Brief(
        title=f"Changes requested on {ext}",
        bottom_line=f'A reviewer asked for changes on "{title}". Decide who answers.',
        situation=f"{ext} ({item['url']}) has a changes-requested review.",
        options=[
            Option(
                "A",
                "Agent addresses the comments",
                "Fast for concrete comments; may miss the reviewer's intent.",
            ),
            Option(
                "B",
                "I will respond myself",
                "Best when the comments question the approach; costs your time.",
            ),
            Option(
                "C",
                "Push back and discuss",
                "Right if you disagree; the PR waits on the conversation.",
            ),
        ],
        recommendation="A",
        recommendation_why="Most review comments are concrete edits an agent can make.",
        risk_level="low",
        reversibility="reversible",
        deadline=_deadline(now),
        default_option="B",
        work_item=ext,
        source="importer",
        dedupe_key=key,
        links=[item["url"]] if item.get("url") else [],
    )


TEMPLATES: dict[str, Callable[[dict[str, Any], dict[str, Any], str, datetime], Brief]] = {
    "ci_failed": ci_failed,
    "review_requested": review_requested,
    "conflict": conflict,
    "review_changed": changes_requested,
}


def brief_for_event(
    conn: sqlite3.Connection, event: sqlite3.Row, now: datetime | None = None
) -> Brief | None:
    template = TEMPLATES.get(event["kind"])
    if template is None or event["work_item_id"] is None or not event["dedupe_key"]:
        return None
    item = conn.execute(
        "SELECT * FROM work_items WHERE id = ?", (event["work_item_id"],)
    ).fetchone()
    if item is None:
        return None
    details = json.loads(item["snapshot_json"]).get("details", {})
    return template(dict(item), details, event["dedupe_key"], now or datetime.now(UTC))


def still_applies(conn: sqlite3.Connection, event: sqlite3.Row, adapters: Sequence[Any]) -> bool:
    """Is the event's condition still true of its item (same dedupe key, item open)?"""
    item = conn.execute(
        "SELECT * FROM work_items WHERE id = ?", (event["work_item_id"],)
    ).fetchone()
    adapter = next((a for a in adapters if a.id == event["source_id"]), None)
    triggers = getattr(adapter, "current_triggers", None)
    if item is None or item["state"] != "open" or triggers is None:
        return False
    snap = WorkItemSnapshot.from_json(json.loads(item["snapshot_json"]))
    return event["dedupe_key"] in {d.dedupe_key for d in triggers(snap)}


def import_event(
    conn: sqlite3.Connection,
    event_id: int,
    now: datetime | None = None,
    adapters: Sequence[Any] | None = None,
) -> Filed | None:
    """Open a brief for one event. With ``adapters``, only if it still applies."""
    event = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if event is None or not event["dedupe_key"]:
        return None
    if adapters is not None and not still_applies(conn, event, adapters):
        return None
    brief = brief_for_event(conn, event, now)
    return file_brief(conn, brief) if brief else None


def import_current(
    conn: sqlite3.Connection, adapters: Sequence[Any], now: datetime | None = None
) -> list[Filed]:
    """Open briefs for everything that needs judgment right now (deduplicated).

    Each adapter reports the judgment-worthy facts of an item's current state
    (``current_triggers``) with the same dedupe keys its change events use, so
    a brief opened here is never opened again by the watcher, and vice versa.
    """
    by_source = {a.id: a for a in adapters}
    filed = []
    for item in conn.execute("SELECT * FROM work_items WHERE state = 'open' ORDER BY id"):
        adapter = by_source.get(item["source_id"])
        triggers = getattr(adapter, "current_triggers", None)
        if triggers is None:
            continue
        snap = WorkItemSnapshot.from_json(json.loads(item["snapshot_json"]))
        for draft in triggers(snap):
            if draft.kind not in TEMPLATES or not draft.dedupe_key:
                continue
            with conn:
                insert_event(conn, item["source_id"], item["id"], draft)
            event = conn.execute(
                "SELECT * FROM events WHERE dedupe_key = ?", (draft.dedupe_key,)
            ).fetchone()
            brief = brief_for_event(conn, event, now)
            if brief is not None:
                filed.append(file_brief(conn, brief))
    return filed
