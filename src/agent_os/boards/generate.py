"""Whiteboards per work item and per decision, plus Markdown cards.

A board is a JSON Canvas file in ``<vault>/agent-os/boards/``. The top row is
for the owner: one summary card in plain words. The lanes below hold details
for agents: checks, the event timeline, decisions, and the agent-written lanes
(plan, reasoning, progress) that ``agent-os board note`` appends to.
Reusable knowledge goes into cards (``<vault>/agent-os/cards/*.md``), linked
from boards as file nodes and with wikilinks.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agent_os.boards.canvas import (
    CYAN,
    GREEN,
    ORANGE,
    PURPLE,
    RED,
    Canvas,
    gen_id,
    is_generated,
    merge_generated,
    random_id,
    validate,
)
from agent_os.boards.vault import Vault
from agent_os.decisions import Decision, recorded

LANE_W, LANE_GAP, LANE_Y, PAD, NOTE_H, NOTE_GAP = 400, 40, 260, 30, 120, 30
WORK_LANES = ["Checks", "Timeline", "Decisions", "Plan", "Reasoning", "Progress", "Cards"]
AGENT_LANES = ("plan", "reasoning", "progress")
STATUS_COLORS = {"failed": RED, "needs_you": ORANGE, "running": CYAN}
DECISION_COLORS = {"open": ORANGE, "answered": GREEN}


def slugify(text: str, limit: int = 60) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:limit].rstrip("-") or "untitled"


def work_board_rel(item: sqlite3.Row | dict[str, Any]) -> str:
    return f"boards/work-{item['source_id']}-{slugify(item['external_id'])}.canvas"


def decision_board_rel(d: Decision) -> str:
    return f"boards/decision-{d.ref}.canvas"


def item_decisions(conn: sqlite3.Connection, item: sqlite3.Row) -> list[Decision]:
    """Decisions whose Orca Item links this work item, newest first."""
    names = {item["external_id"], item["url"]}
    return [d for d in reversed(recorded(conn)) if names.intersection(d.links)]


def wikilink(rel: str, alias: str | None = None) -> str:
    target = rel.split("/")[-1]
    if target.endswith(".md"):
        target = target[:-3]
    return f"[[{target}|{alias}]]" if alias else f"[[{target}]]"


def lane_x(index: int) -> int:
    return index * (LANE_W + LANE_GAP)


@dataclass
class Lane:
    canvas: Canvas
    board: str
    label: str
    index: int
    color: str | None = None

    def __post_init__(self) -> None:
        self.y = LANE_Y + PAD + 30
        self.prev: str | None = None
        self.count = 0

    @property
    def gid(self) -> str:
        return gen_id(f"{self.board}:lane:{self.label.lower()}")

    def add(
        self,
        name: str,
        text: str,
        height: int = NOTE_H,
        color: str | None = None,
        chain: bool = False,
        file: str | None = None,
    ) -> str:
        nid = gen_id(f"{self.board}:{self.label}:{name}")
        x = lane_x(self.index) + PAD
        if file:
            self.canvas.file(nid, x, self.y, LANE_W - 2 * PAD, height, file, color=color)
        else:
            self.canvas.text(nid, x, self.y, LANE_W - 2 * PAD, height, text, color=color)
        if chain and self.prev:
            self.canvas.edge(
                gen_id(f"{self.board}:{self.label}:edge:{name}"),
                self.prev,
                nid,
                from_side="bottom",
                to_side="top",
            )
        self.prev = nid
        self.y += height + NOTE_GAP
        self.count += 1
        return nid

    def close(self, min_bottom: int = 0) -> None:
        bottom = max(self.y, min_bottom + NOTE_GAP, LANE_Y + 260)
        self.canvas.group(
            self.gid,
            lane_x(self.index),
            LANE_Y,
            LANE_W,
            bottom - LANE_Y + PAD,
            self.label,
            color=self.color,
        )


def _hand_made_bottoms(existing: dict[str, Any] | None) -> dict[int, int]:
    """Lowest edge of hand-made nodes per lane column, so lanes grow around them."""
    bottoms: dict[int, int] = {}
    for node in (existing or {}).get("nodes", []):
        if is_generated(str(node.get("id", ""))) or node.get("type") == "group":
            continue
        try:
            col = int(node["x"]) // (LANE_W + LANE_GAP)
            bottom = int(node["y"]) + int(node["height"])
        except (KeyError, TypeError, ValueError):
            continue
        bottoms[col] = max(bottoms.get(col, 0), bottom)
    return bottoms


def item_summary(item: sqlite3.Row) -> str:
    snap = json.loads(item["snapshot_json"])
    d = snap.get("details", {})
    roles = ", ".join(json.loads(item["roles"])) or "none"
    lines = [
        f"# {item['external_id']}: {item['title']}",
        "",
        f"**Status:** {item['status'].replace('_', ' ')}: {item['status_reason']}",
        f"**CI:** {item['ci_state'] or 'none'} · **Role:** {roles} · **State:** {item['state']}",
    ]
    if d.get("review_decision") or d.get("merge_known"):
        lines.append(
            f"**Review:** {(d.get('review_decision') or 'none').lower()} · "
            f"**Merge:** {(d.get('merge_known') or 'unknown').lower()}"
        )
    if item["url"]:
        lines.append(f"[Open on {item['source_id']}]({item['url']})")
    lines.append(
        f"_Board regenerated {datetime.now(UTC).strftime('%Y-%m-%d %H:%M')} UTC; "
        "notes you add by hand are kept._"
    )
    return "\n".join(lines)


def build_work_board(
    conn: sqlite3.Connection, vault: Vault, item: sqlite3.Row, existing: dict[str, Any] | None
) -> Canvas:
    board = work_board_rel(item)
    c = Canvas()
    width = len(WORK_LANES) * (LANE_W + LANE_GAP) - LANE_GAP
    c.text(
        gen_id(f"{board}:summary"),
        0,
        0,
        width - 440,
        220,
        item_summary(item),
        color=STATUS_COLORS.get(item["status"]),
    )
    if item["url"]:
        c.link(gen_id(f"{board}:link"), width - 400, 0, 400, 220, item["url"])
    bottoms = _hand_made_bottoms(existing)
    lanes = {name: Lane(c, board, name, i) for i, name in enumerate(WORK_LANES)}
    lanes["Plan"].color = PURPLE
    lanes["Reasoning"].color = PURPLE
    lanes["Progress"].color = PURPLE

    snap = json.loads(item["snapshot_json"])
    checks = snap.get("details", {}).get("checks", [])
    if checks:
        mark = {"pass": "✅", "fail": "❌", "running": "⏳"}
        text = "## Checks\n" + "\n".join(
            f"- {mark.get(ch['bucket'], '•')} {ch['name']}: {ch['state'].lower()}" for ch in checks
        )
        lanes["Checks"].add("checks", text, height=max(120, 40 + 26 * len(checks)))
    else:
        lanes["Checks"].add("checks", "No checks reported.", height=80)

    events = list(
        reversed(
            conn.execute(
                "SELECT * FROM events WHERE work_item_id = ? ORDER BY id DESC LIMIT 12",
                (item["id"],),
            ).fetchall()
        )
    )
    for ev in events:
        color = ORANGE if ev["needs_judgment"] else None
        lanes["Timeline"].add(
            f"event:{ev['id']}",
            f"**{ev['kind']}** · {ev['created_at'][:16].replace('T', ' ')}\n\n{ev['summary']}",
            height=110,
            color=color,
            chain=True,
        )

    for d in item_decisions(conn, item):
        lanes["Decisions"].add(
            f"decision:{d.ref}",
            f"**{d.question}**\n\n{answer_text(d)}\n\n"
            f"{wikilink(decision_board_rel(d), 'decision board')}",
            height=170,
            color=DECISION_COLORS.get(d.status),
        )

    for lane in AGENT_LANES:
        name = lane.capitalize()
        if bottoms.get(WORK_LANES.index(name), 0) == 0:
            lanes[name].add(
                "hint",
                f"_Agents: add {lane} notes with_\n"
                f"`agent-os board note {item['external_id']} --lane {lane}`",
                height=90,
            )

    for rel in cards_for(vault, board):
        lanes["Cards"].add(f"card:{rel}", "", height=200, file=vault.vault_rel(rel))

    for i, name in enumerate(WORK_LANES):
        lanes[name].close(min_bottom=bottoms.get(i, 0))
    return c


def build_task_board(board: str, title: str) -> Canvas:
    """The agent lanes alone, in the same columns as on a PR's board."""
    c = Canvas()
    first = WORK_LANES.index("Plan")
    width = len(AGENT_LANES) * (LANE_W + LANE_GAP) - LANE_GAP
    c.text(gen_id(f"{board}:summary"), lane_x(first), 0, width, 220, f"# {title}")
    for i in range(first, first + len(AGENT_LANES)):
        Lane(c, board, WORK_LANES[i], i, PURPLE).close()
    return c


def answer_text(d: Decision) -> str:
    if d.status == "answered":
        return f"Owner: {d.answer}"
    return {"open": "Waiting for the owner", "skipped": "Skipped by the owner"}.get(
        d.status, "Closed without an answer"
    )


def build_decision_board(vault: Vault, d: Decision, item: sqlite3.Row | None) -> Canvas:
    board = decision_board_rel(d)
    c = Canvas()
    width = max(len(d.options), 3) * (LANE_W + LANE_GAP) - LANE_GAP
    question = c.text(
        gen_id(f"{board}:question"),
        0,
        0,
        width,
        160,
        f"# {d.question}\n\nOrca Item {d.item} ({d.bot}): {d.title}\n\nStatus: **{d.status}**",
        color=DECISION_COLORS.get(d.status),
    )
    y, above = 200, question
    if d.context:
        above = c.text(gen_id(f"{board}:context"), 0, y, width, 200, f"## Context\n\n{d.context}")
        c.edge(gen_id(f"{board}:e:q"), question, above, from_side="bottom", to_side="top")
        y += 260
    for i, o in enumerate(d.options):
        chosen, recommended = o["label"] in d.picks, o["label"] == d.recommended
        tags = [t for t, on in (("recommended", recommended), ("chosen", chosen)) if on]
        nid = c.text(
            gen_id(f"{board}:opt:{i}"),
            lane_x(i),
            y,
            LANE_W,
            200,
            f"### {o['label']}\n\n{o['detail']}" + (f"\n\n_{', '.join(tags)}_" if tags else ""),
            color=GREEN if chosen else (CYAN if recommended else None),
        )
        c.edge(gen_id(f"{board}:e:opt:{i}"), above, nid, from_side="bottom", to_side="top")
    if d.options:
        y += 260
    if d.status == "answered":
        when = (d.answered_at or "")[:16].replace("T", " ")
        c.text(
            gen_id(f"{board}:answer"),
            0,
            y,
            width,
            150,
            f"## Owner's answer\n\n{d.answer}\n\n{when} UTC",
            color=GREEN,
        )
        y += 190
    links = [wikilink(rel) for rel in cards_for(vault, board)]
    if item is not None:
        links.insert(0, wikilink(work_board_rel(item), f"work board {item['external_id']}"))
    if links:
        c.text(gen_id(f"{board}:links"), 0, y, width, 100, "**Links:** " + " · ".join(links))
    return c


def cards_for(vault: Vault, board_rel: str) -> list[str]:
    """Cards whose ``boards:`` line names this board."""
    target = wikilink(board_rel)
    found = []
    for rel in vault.list("cards", "*.md"):
        text = vault.read_text(rel) or ""
        if target in text:
            found.append(rel)
    return found


def write_board(vault: Vault, rel: str, canvas: Canvas) -> dict[str, Any]:
    existing = vault.read_canvas(rel)
    data = merge_generated(existing, canvas)
    errors = validate(data)
    if errors:
        raise ValueError(f"generated board {rel} is not valid JSON Canvas: {errors[:3]}")
    vault.write_canvas(rel, data)
    return data


def sync_item(conn: sqlite3.Connection, vault: Vault, item: sqlite3.Row) -> str:
    rel = work_board_rel(item)
    write_board(vault, rel, build_work_board(conn, vault, item, vault.read_canvas(rel)))
    return rel


def sync_decision(conn: sqlite3.Connection, vault: Vault, d: Decision) -> str:
    rel = decision_board_rel(d)
    item = next(
        (
            r
            for link in d.links
            if (
                r := conn.execute(
                    "SELECT * FROM work_items WHERE external_id = ? OR url = ?", (link, link)
                ).fetchone()
            )
        ),
        None,
    )
    if d.status == "answered":  # first, so that the board links its card
        write_decision_card(vault, d, item)
    write_board(vault, rel, build_decision_board(vault, d, item))
    return rel


def sync_all(
    conn: sqlite3.Connection, vault: Vault, item_ids: list[int] | None = None
) -> list[str]:
    """Regenerate the boards of ``item_ids``, or of every open item and decision."""
    if item_ids is None:
        items = conn.execute("SELECT * FROM work_items WHERE state = 'open'").fetchall()
        decisions = recorded(conn)
    else:
        items = [
            r
            for i in item_ids
            if (r := conn.execute("SELECT * FROM work_items WHERE id = ?", (i,)).fetchone())
        ]
        decisions = list({d.key: d for i in items for d in item_decisions(conn, i)}.values())
    written = [sync_decision(conn, vault, d) for d in decisions]
    return written + [sync_item(conn, vault, i) for i in items]


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def card_text(title: str, body: str, boards: list[str], tags: list[str], source: str) -> str:
    tag_list = ", ".join(["agent-os", "card", *tags])
    links = " · ".join(wikilink(b) for b in boards)
    return (
        f"---\nsource: {source}\ncaptured: {_today()}\ntags: [{tag_list}]\n---\n\n"
        f"# {title}\n\n{body.strip()}\n\nboards: {links}\n"
    )


def write_card(
    vault: Vault,
    title: str,
    body: str,
    boards: list[str] | None = None,
    tags: list[str] | None = None,
    source: str = "agent-os",
) -> str:
    rel = f"cards/{slugify(title)}.md"
    vault.write_text(rel, card_text(title, body, boards or [], tags or [], source))
    return rel


def write_decision_card(vault: Vault, d: Decision, item: sqlite3.Row | None) -> str:
    body = "\n".join(
        [
            f"- question: {d.question}",
            "- options: " + ("; ".join(o["label"] for o in d.options) or "none given"),
            f"- recommended: {d.recommended or 'nothing'}",
            f"- answer: {d.answer}",
            f"- when: {(d.answered_at or '')[:10]}",
        ]
    )
    boards = [decision_board_rel(d)] + ([work_board_rel(item)] if item is not None else [])
    rel = f"cards/decision-{d.ref}.md"
    # A rewrite of the same answer keeps the card's date.
    old = vault.read_text(rel)
    captured = re.search(r"^captured: (\S+)$", old or "", re.MULTILINE)
    text = card_text(f"Decision: {d.question}", body, boards, ["decision"], f"Orca Item {d.item}")
    if captured:
        text = text.replace(f"captured: {_today()}", captured.group(0), 1)
    if text != old:
        vault.write_text(rel, text)
    return rel


def add_note(vault: Vault, board_rel: str, lane: str, text: str) -> str:
    """Append an agent note to a lane of a work board; returns the new node id."""
    lane = lane.lower()
    if lane not in AGENT_LANES:
        raise ValueError(f"lane must be one of {AGENT_LANES}")
    data = vault.read_canvas(board_rel)
    if data is None:
        raise ValueError(f"no board {board_rel}; run `agent-os board open` first")
    col = WORK_LANES.index(lane.capitalize())
    x0 = lane_x(col)
    in_lane = [
        n
        for n in data.get("nodes", [])
        if n.get("type") != "group"
        and x0 <= int(n.get("x", -1)) < x0 + LANE_W
        and not (is_generated(n["id"]) and n.get("text", "").startswith("_Agents:"))
    ]
    y = max([int(n["y"]) + int(n["height"]) for n in in_lane], default=LANE_Y + PAD) + NOTE_GAP
    if not in_lane:
        y = LANE_Y + PAD + 30
    taken = {n["id"] for n in data.get("nodes", [])} | {e["id"] for e in data.get("edges", [])}
    nid = random_id(taken)
    height = min(400, 60 + 22 * (text.count("\n") + 1 + len(text) // 50))
    data.setdefault("nodes", []).append(
        {
            "id": nid,
            "type": "text",
            "x": x0 + PAD,
            "y": y,
            "width": LANE_W - 2 * PAD,
            "height": height,
            "text": text,
        }
    )
    hand = [n for n in in_lane if not is_generated(n["id"])]
    if hand:
        prev = max(hand, key=lambda n: int(n["y"]))
        data.setdefault("edges", []).append(
            {
                "id": random_id(taken | {nid}),
                "fromNode": prev["id"],
                "toNode": nid,
                "fromSide": "bottom",
                "toSide": "top",
            }
        )
    # Drop the hint and stretch the lane's group so the note sits inside it.
    data["nodes"] = [
        n
        for n in data["nodes"]
        if not (
            is_generated(n["id"])
            and n.get("type") == "text"
            and x0 <= int(n.get("x", -1)) < x0 + LANE_W
            and n.get("text", "").startswith("_Agents:")
        )
    ]
    for n in data["nodes"]:
        if n.get("type") == "group" and n.get("x") == x0 and n.get("label", "").lower() == lane:
            n["height"] = max(int(n["height"]), y + height + PAD - int(n["y"]))
    errors = validate(data)
    if errors:
        raise ValueError(f"board would become invalid: {errors[:3]}")
    vault.write_canvas(board_rel, data)
    return nid
