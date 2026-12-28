"""The owner's decisions, exported from Orca Items.

A bot asks on an Item (``orca bot item set <n> --status needs-you --ask ...``)
and the owner answers there. This module reads those Items, turns every
question into one ``Decision`` and records it in the local ``decisions`` table.
It never writes to Orca.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from agent_os import orca
from agent_os.db import utcnow

# Items about a missed prediction carry a link that starts like this. The owner's answer
# to one is feedback on the shadow review, not a decision to export and predict.
# ``.invalid`` is reserved, so the link can never lead anywhere.
SHADOW_LINK = "https://agent-os.invalid/shadow-review/"


@dataclass
class Decision:
    key: str  # stable across exports: "<item uid>:<ask event>:<question number>"
    ref: str  # short name for people and file names: "item-12-e40"
    item: int
    bot: str
    title: str  # the Item's title when the question was asked
    question: str
    asked_at: str
    context: str = ""
    options: list[dict[str, str]] = field(default_factory=list)  # label, detail
    recommended: str | None = None
    multi: bool = False
    status: str = "open"  # open | answered | skipped | unanswered
    picks: list[str] = field(default_factory=list)  # chosen option labels
    answer: str = ""  # the owner's words, or the chosen label
    answered_at: str | None = None
    links: list[str] = field(default_factory=list)  # PRs as owner/repo#n, URLs, file:<path>

    @property
    def followed_recommendation(self) -> bool | None:
        if self.status != "answered" or self.recommended is None:
            return None
        return self.picks == [self.recommended]


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="seconds")


def _plain(text: str) -> str:
    """Text without inline Markdown, as Orca writes a question back in a reply."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", re.sub(r"[*_`]", "", text)).strip()


def _picks(question: dict[str, Any], text: str) -> list[str]:
    """Option labels an answer names, or [] when the owner used their own words."""
    labels = {_plain(o["label"]): o["label"] for o in question["options"]}
    rest = _plain(text)
    if rest in labels:
        return [labels[rest]]
    if not question.get("multi"):
        return []
    found = []
    while rest:
        hit = next(
            (
                p
                for p in sorted(labels, key=len, reverse=True)
                if rest == p or rest.startswith(p + ", ")
            ),
            None,
        )
        if hit is None:
            return []
        found.append(labels[hit])
        rest = rest[len(hit) + 2 :]
    return found


def _split_reply(questions: list[dict[str, Any]], text: str) -> dict[int, str]:
    """Which part of a reply answers which question.

    Orca writes a reply to several questions as ``<question> → <answer>`` lines.
    A reply without such lines is about every question it could answer.
    """
    if len(questions) == 1:
        return {0: text.strip()}
    heads = sorted(
        ((f"{_plain(q['prompt'])} →", i) for i, q in enumerate(questions)),
        key=lambda h: -len(h[0]),
    )
    out: dict[int, str] = {}
    current = None
    for line in text.splitlines():
        plain = _plain(line)
        hit = next(((h, i) for h, i in heads if plain.startswith(h)), None)
        if hit:
            current = hit[1]
            out[current] = plain[len(hit[0]) :].strip()
        elif current is not None and line.strip():
            out[current] += "\n" + line.strip()
    return out or {i: text.strip() for i in range(len(questions))}


def _links(item: dict[str, Any]) -> list[str]:
    out = []
    for link in item.get("links") or []:
        if link["kind"] in ("pr", "url"):
            out.append(link["ref"])
        elif link["kind"] == "file":
            out.append(f"file:{link['ref']}")
        elif (link.get("pr") or {}).get("ref"):  # a worker's PR
            out.append(link["pr"]["ref"])
    return list(dict.fromkeys(out))


def from_item(item: dict[str, Any], events: Sequence[dict[str, Any]]) -> list[Decision]:
    """Every question asked on an Item, with the owner's answer if there is one."""
    answers: dict[str, list[dict[str, Any]]] = {}
    for e in events:
        target = e["data"].get("answers")
        if e["kind"] == "commented" and e["actor"]["kind"] == "owner" and target:
            answers.setdefault(target, []).append(e)
    current = (item.get("question") or {}).get("eventId")
    links = _links(item)
    title = ""
    asked: list[tuple[dict[str, Any], list[Decision]]] = []
    for e in events:
        data = e["data"]
        if e["kind"] == "made":
            title = str(data.get("title") or "")
        elif e["kind"] == "edited" and "title" in (data.get("fields") or {}):
            title = str(data["fields"]["title"].get("to") or "")
        if e["kind"] != "commented" or e["actor"]["kind"] != "bot":
            continue
        ask = data.get("ask")
        if not ask:
            if e["id"] != current and e["id"] not in answers:
                continue  # an ordinary comment
            ask = {"questions": [{"prompt": str(data.get("text") or ""), "options": []}]}
        questions = ask["questions"]
        decisions = []
        for n, q in enumerate(questions, 1):
            rec = q.get("recommended")
            decisions.append(
                Decision(
                    key=f"{item['uid']}:{e['id']}:{n}",
                    ref=f"item-{item['number']}-{e['id']}" + (f"-{n}" if n > 1 else ""),
                    item=item["number"],
                    bot=item["owner"].get("name") or item["owner"]["botId"],
                    title=title,
                    question=q["prompt"],
                    asked_at=_iso(e["at"]),
                    context=ask.get("context") or "",
                    options=[
                        {"label": o["label"], "detail": o.get("detail") or ""} for o in q["options"]
                    ],
                    recommended=None if rec is None else q["options"][rec]["label"],
                    multi=bool(q.get("multi")),
                    links=links,
                )
            )
        for reply in answers.get(e["id"], []):
            _apply_reply(questions, decisions, reply)
        asked.append((e, decisions))
    for i, (e, decisions) in enumerate(asked):
        is_current = e["id"] == current and i == len(asked) - 1
        for d in decisions:
            if d.status == "open" and not is_current:
                d.status = "unanswered"  # replaced by a newer question, or the Item moved on
    return [d for _, decisions in asked for d in decisions]


def _apply_reply(
    questions: list[dict[str, Any]], decisions: list[Decision], reply: dict[str, Any]
) -> None:
    data = reply["data"]
    skipped = {_plain(s) for s in data.get("skipped") or []}
    parts = _split_reply(questions, str(data.get("text") or ""))
    for i, (q, d) in enumerate(zip(questions, decisions, strict=True)):
        if _plain(d.question) in skipped:
            d.status = "skipped"
        elif parts.get(i):
            d.status = "answered"
            d.answer = parts[i]
            d.picks = _picks(q, parts[i])
            d.answered_at = _iso(reply["at"])


def export(
    conn: sqlite3.Connection,
    run: orca.Runner,
    since: str | None = None,
    bots: Sequence[str] = (),
) -> list[Decision]:
    """Read Items from Orca and record their decisions; returns what was read.

    ``since`` (UTC ISO) skips Items with no activity after it. A decision that is
    no longer in Orca stays in the table.
    """
    known = orca.bots(run)
    missing = set(bots) - {b["name"] for b in known}
    if missing:
        raise orca.OrcaError(f"no bot named {', '.join(sorted(missing))} on this computer")
    found: list[Decision] = []
    for bot in known:
        if bots and bot["name"] not in bots:
            continue
        for item in orca.items(run, bot["id"]):
            if since and _iso(max(item["updatedAt"], item["lastActivityAt"])) < since:
                continue
            item, events = orca.show(run, item["number"])
            if not any(link.startswith(SHADOW_LINK) for link in _links(item)):
                found += from_item(item, events)
    with conn:
        conn.executemany(
            """INSERT INTO decisions (key, status, asked_at, answered_at, record_json, exported_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET status = excluded.status,
                   answered_at = excluded.answered_at, record_json = excluded.record_json,
                   exported_at = excluded.exported_at""",
            [
                (d.key, d.status, d.asked_at, d.answered_at, json.dumps(asdict(d)), utcnow())
                for d in found
            ],
        )
    return found


def recorded(conn: sqlite3.Connection) -> list[Decision]:
    """Every recorded decision, oldest question first."""
    rows = conn.execute("SELECT record_json FROM decisions ORDER BY asked_at, key")
    return [Decision(**json.loads(r["record_json"])) for r in rows]
