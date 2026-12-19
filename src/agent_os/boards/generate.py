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
from agent_os.decisions import service
from agent_os.decisions.brief import brief_from_row

LANE_W, LANE_GAP, LANE_Y, PAD, NOTE_H, NOTE_GAP = 400, 40, 260, 30, 120, 30
WORK_LANES = ["Checks", "Timeline", "Decisions", "Plan", "Reasoning", "Progress", "Cards"]
AGENT_LANES = ("plan", "reasoning", "progress")
STATUS_COLORS = {"failed": RED, "needs_you": ORANGE, "running": CYAN}
RISK_COLORS = {"high": RED, "medium": ORANGE, "low": GREEN}


def slugify(text: str, limit: int = 60) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:limit].rstrip("-") or "untitled"


def work_board_rel(item: sqlite3.Row | dict[str, Any]) -> str:
    return f"boards/work-{item['source_id']}-{slugify(item['external_id'])}.canvas"


def decision_board_rel(brief_id: int) -> str:
    return f"boards/decision-{brief_id}.canvas"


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

    for row in service.briefs_for_item(conn, item["id"]):
        choice = f" → {row['decision_option']}" if row["decision_option"] else ""
        lanes["Decisions"].add(
            f"brief:{row['id']}",
            f"**Decision #{row['id']}** ({row['status']}{choice})\n\n{row['bottom_line']}\n\n"
            f"{wikilink(decision_board_rel(row['id']), 'decision board')}",
            height=170,
            color=RISK_COLORS.get(row["risk_level"]),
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


def build_decision_board(
    conn: sqlite3.Connection, vault: Vault, row: sqlite3.Row, existing: dict[str, Any] | None
) -> Canvas:
    board = decision_board_rel(row["id"])
    brief = brief_from_row(row)
    c = Canvas()
    n_opts = len(brief.options)
    width = max(n_opts, 3) * (LANE_W + LANE_GAP) - LANE_GAP
    bluf = c.text(
        gen_id(f"{board}:bluf"),
        0,
        0,
        width,
        160,
        f"# Decision #{row['id']}: {brief.title}\n\n**Bottom line:** {brief.bottom_line}"
        f"\n\nStatus: **{row['status']}**",
        color=RISK_COLORS.get(brief.risk_level),
    )
    situation = c.text(
        gen_id(f"{board}:situation"), 0, 200, width, 200, f"## Situation\n\n{brief.situation}"
    )
    c.edge(gen_id(f"{board}:e:bluf"), bluf, situation, from_side="bottom", to_side="top")
    decided = [e for e in service.log_entries(conn, row["id"]) if e["entry"] == "decided"]
    chosen = decided[-1]["option"] if decided else row["decision_option"]
    y_opt = 460
    option_ids = {}
    for i, o in enumerate(brief.options):
        color = GREEN if o.key == chosen else (CYAN if o.key == brief.recommendation else None)
        tags = []
        if o.key == brief.recommendation:
            tags.append("recommended")
        if o.key == chosen:
            tags.append("chosen")
        if o.key == brief.default_option:
            tags.append("default")
        nid = c.text(
            gen_id(f"{board}:opt:{o.key}"),
            lane_x(i),
            y_opt,
            LANE_W,
            200,
            f"### {o.key}. {o.label}\n\n{o.consequences}"
            + (f"\n\n_{', '.join(tags)}_" if tags else ""),
            color=color,
        )
        option_ids[o.key] = nid
        c.edge(gen_id(f"{board}:e:opt:{o.key}"), situation, nid, from_side="bottom", to_side="top")
    y = y_opt + 260
    rec = c.text(
        gen_id(f"{board}:rec"),
        0,
        y,
        width // 2 - 20,
        180,
        f"## Recommendation: {brief.recommendation}\n\n{brief.recommendation_why}",
        color=CYAN,
    )
    c.edge(
        gen_id(f"{board}:e:rec"),
        option_ids[brief.recommendation],
        rec,
        label="why",
        from_side="bottom",
        to_side="top",
    )
    deadline = (
        f"\n\n**Deadline:** {brief.deadline}; default {brief.default_option}"
        if brief.deadline
        else ""
    )
    c.text(
        gen_id(f"{board}:risk"),
        width // 2 + 20,
        y,
        width // 2 - 20,
        180,
        f"## Risk: {brief.risk_level}, {brief.reversibility}\n\n{brief.risk_notes}{deadline}",
        color=RISK_COLORS.get(brief.risk_level),
    )
    y += 220
    if decided:
        d = decided[-1]
        note = f"\n\n> {d['note']}" if d.get("note") else ""
        dec = c.text(
            gen_id(f"{board}:decision"),
            0,
            y,
            width,
            150,
            f"## Owner chose {d['option']}. {d['option_label']} ({d['action']})"
            f"\n\n{d['created_at'][:16].replace('T', ' ')} UTC{note}",
            color=GREEN,
        )
        c.edge(
            gen_id(f"{board}:e:decision"), option_ids[d["option"]], dec, label="chosen", color=GREEN
        )
        y += 190
    outcomes = [e for e in service.log_entries(conn, row["id"]) if e["entry"] == "outcome"]
    if outcomes:
        o = outcomes[-1]
        c.text(
            gen_id(f"{board}:outcome"),
            0,
            y,
            width,
            120,
            f"## Outcome: {o['result']}\n\n{o.get('note', '')}",
        )
        y += 160
    links = []
    if row["work_item_id"]:
        item = conn.execute(
            "SELECT * FROM work_items WHERE id = ?", (row["work_item_id"],)
        ).fetchone()
        if item is not None:
            links.append(wikilink(work_board_rel(item), f"work board {item['external_id']}"))
    for rel in cards_for(vault, board):
        links.append(wikilink(rel))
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


def sync_brief(conn: sqlite3.Connection, vault: Vault, row: sqlite3.Row) -> str:
    rel = decision_board_rel(row["id"])
    write_board(vault, rel, build_decision_board(conn, vault, row, vault.read_canvas(rel)))
    if row["status"] in ("decided", "defaulted"):
        write_decision_card(conn, vault, row)
        # Rebuild once more so the new card is linked from the board.
        write_board(vault, rel, build_decision_board(conn, vault, row, vault.read_canvas(rel)))
    return rel


def sync_all(
    conn: sqlite3.Connection,
    vault: Vault,
    item_ids: list[int] | None = None,
    brief_ids: list[int] | None = None,
) -> list[str]:
    written = []
    if item_ids is None:
        items = conn.execute("SELECT * FROM work_items WHERE state = 'open'").fetchall()
    else:
        items = [
            r
            for i in item_ids
            if (r := conn.execute("SELECT * FROM work_items WHERE id = ?", (i,)).fetchone())
        ]
    for item in items:
        written.append(sync_item(conn, vault, item))
    if brief_ids is None:
        briefs = conn.execute("SELECT * FROM briefs").fetchall()
    else:
        briefs = [r for i in brief_ids if (r := service.get(conn, i))]
    for row in briefs:
        written.append(sync_brief(conn, vault, row))
    return written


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
    slug: str | None = None,
) -> str:
    rel = f"cards/{slug or slugify(title)}.md"
    vault.write_text(rel, card_text(title, body, boards or [], tags or [], source))
    return rel


def write_decision_card(conn: sqlite3.Connection, vault: Vault, row: sqlite3.Row) -> str:
    brief = brief_from_row(row)
    entries = service.log_entries(conn, row["id"])
    decided = next((e for e in reversed(entries) if e["entry"] in ("decided", "defaulted")), None)
    outcome = next((e for e in reversed(entries) if e["entry"] == "outcome"), None)
    if decided and decided["entry"] == "decided":
        chose = f"{decided['option']}. {decided['option_label']} ({decided['action']})"
        why = decided.get("note") or "(no reason given)"
    else:
        default = brief.option(row["decision_option"] or "")
        chose = f"{default.key}. {default.label} (default, no answer)" if default else "default"
        why = "deadline passed without an answer"
    rec = brief.option(brief.recommendation)
    body = "\n".join(
        [
            f"- question: {brief.bottom_line}",
            "- options: " + "; ".join(f"{o.key}. {o.label}" for o in brief.options),
            f"- recommended: {brief.recommendation}. {rec.label if rec else ''}"
            f" ({brief.recommendation_why})",
            f"- chose: {chose}",
            f"- why: {why}",
            f"- risk: {brief.risk_level}, {brief.reversibility}",
            "- outcome: "
            + (
                f"{outcome['result']}: {outcome.get('note', '')}" if outcome else "not recorded yet"
            ),
        ]
    )
    boards = [decision_board_rel(row["id"])]
    if row["work_item_id"]:
        item = conn.execute(
            "SELECT * FROM work_items WHERE id = ?", (row["work_item_id"],)
        ).fetchone()
        if item is not None:
            boards.append(work_board_rel(item))
    return write_card(
        vault,
        f"Decision {row['id']}: {brief.title}",
        body,
        boards,
        tags=["decision"],
        source=f"agent-os decision {row['id']}",
        slug=f"decision-{row['id']}-{slugify(brief.title, 40)}",
    )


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
