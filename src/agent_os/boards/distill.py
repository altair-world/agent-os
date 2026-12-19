"""Distill recurring board patterns into template proposals.

Deterministic: read every work board, normalise the notes agents wrote in the
plan / reasoning / progress lanes and the event kinds on the timeline, and keep
the steps that recur on at least ``min_support`` boards. Each proposal is a
canvas plus a Markdown note under ``<vault>/agent-os/templates/proposals/``.
Nothing is applied: a proposal becomes the template for new boards only when
the owner moves it to ``templates/work.canvas``.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median
from typing import Any

from agent_os.boards.canvas import Canvas, gen_id, is_generated, validate
from agent_os.boards.generate import AGENT_LANES, LANE_GAP, LANE_W, WORK_LANES, lane_x, wikilink
from agent_os.boards.vault import Vault

ACCEPTED_TEMPLATE = "templates/work.canvas"
BOOKKEEPING_EVENTS = {"item_new", "item_left"}  # on every board; not a pattern
NOISE = re.compile(r"(#\d+|\b[0-9a-f]{7,40}\b|\b\d+(\.\d+)*\b|`[^`]*`|[*_>#\[\]()])")


def normalize_step(text: str) -> str:
    first = text.strip().splitlines()[0] if text.strip() else ""
    first = NOISE.sub(" ", first.lower())
    first = re.sub(r"[^a-z\s-]", " ", first)
    words = first.split()
    return " ".join(words[:6])


@dataclass
class Pattern:
    lane: str
    step: str
    boards: set[str] = field(default_factory=set)
    positions: list[int] = field(default_factory=list)

    @property
    def support(self) -> int:
        return len(self.boards)


def lane_notes(data: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Text nodes per lane label, top to bottom."""
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for node in data.get("nodes", []):
        if node.get("type") != "text":
            continue
        try:
            col = int(node["x"]) // (LANE_W + LANE_GAP)
        except (KeyError, TypeError, ValueError):
            continue
        if 0 <= col < len(WORK_LANES) and int(node.get("y", 0)) >= 0:
            out[WORK_LANES[col].lower()].append(node)
    for nodes in out.values():
        nodes.sort(key=lambda n: int(n.get("y", 0)))
    return out


def board_steps(data: dict[str, Any]) -> dict[str, list[str]]:
    steps: dict[str, list[str]] = {}
    notes = lane_notes(data)
    for lane in AGENT_LANES:
        hand = [n for n in notes.get(lane, []) if not is_generated(str(n.get("id", "")))]
        steps[lane] = [s for n in hand if (s := normalize_step(n.get("text", "")))]
    timeline = []
    for n in notes.get("timeline", []):
        m = re.match(r"\*\*([a-z_]+)\*\*", n.get("text", ""))
        if m and m.group(1) not in BOOKKEEPING_EVENTS:
            timeline.append(m.group(1).replace("_", " "))
    steps["timeline"] = timeline
    return steps


def find_patterns(vault: Vault, min_support: int = 3) -> tuple[list[Pattern], int]:
    found: dict[tuple[str, str], Pattern] = {}
    boards = vault.list("boards", "work-*.canvas")
    for rel in boards:
        data = vault.read_canvas(rel)
        if not data:
            continue
        for lane, steps in board_steps(data).items():
            seen: set[str] = set()
            for pos, step in enumerate(steps):
                if step in seen:
                    continue
                seen.add(step)
                p = found.setdefault((lane, step), Pattern(lane, step))
                p.boards.add(rel)
                p.positions.append(pos)
    keep = [p for p in found.values() if p.support >= min_support]
    keep.sort(key=lambda p: (p.lane, median(p.positions), -p.support, p.step))
    return keep, len(boards)


def proposal_canvas(patterns: list[Pattern], name: str) -> Canvas:
    c = Canvas()
    lanes = [lane for lane in ("timeline", *AGENT_LANES) if any(p.lane == lane for p in patterns)]
    for lane in lanes:
        col = WORK_LANES.index(lane.capitalize())
        y = 60
        prev = None
        for p in [p for p in patterns if p.lane == lane]:
            nid = gen_id(f"{name}:{lane}:{p.step}")
            c.text(
                nid,
                lane_x(col) + 30,
                y,
                LANE_W - 60,
                100,
                f"{p.step}\n\n_seen on {p.support} boards_",
            )
            if prev:
                c.edge(
                    gen_id(f"{name}:{lane}:e:{p.step}"),
                    prev,
                    nid,
                    from_side="bottom",
                    to_side="top",
                )
            prev = nid
            y += 130
        c.group(gen_id(f"{name}:lane:{lane}"), lane_x(col), 0, LANE_W, y + 30, lane.capitalize())
    return c


def distill(vault: Vault, min_support: int = 3, today: str | None = None) -> dict[str, Any]:
    patterns, n_boards = find_patterns(vault, min_support)
    result: dict[str, Any] = {"boards": n_boards, "patterns": len(patterns), "files": []}
    if not patterns:
        return result
    day = today or datetime.now().strftime("%Y-%m-%d")
    name = f"templates/proposals/{day}-work"
    canvas = proposal_canvas(patterns, name).to_json()
    errors = validate(canvas)
    if errors:
        raise ValueError(f"proposal is not valid JSON Canvas: {errors[:3]}")
    vault.write_canvas(f"{name}.canvas", canvas)
    lines = [
        f"# Template proposal {day}: work board",
        "",
        f"Distilled from {n_boards} work boards; steps that recur on at least "
        f"{min_support} boards.",
        "This is a proposal. It is not applied. To adopt it, move the canvas to "
        f"`agent-os/{ACCEPTED_TEMPLATE}`; new work boards then start with these steps.",
        "",
        f"Canvas: {wikilink(name + '.canvas')}",
        "",
    ]
    for lane in ("timeline", *AGENT_LANES):
        rows = [p for p in patterns if p.lane == lane]
        if not rows:
            continue
        lines += [f"## {lane.capitalize()}", ""]
        for p in rows:
            sources = ", ".join(wikilink(b) for b in sorted(p.boards)[:5])
            more = f" and {p.support - 5} more" if p.support > 5 else ""
            lines.append(f"- {p.step} (seen on {p.support} boards: {sources}{more})")
        lines.append("")
    vault.write_text(f"{name}.md", "\n".join(lines))
    result["files"] = [f"{name}.canvas", f"{name}.md"]
    return result


def accepted_template_steps(vault: Vault) -> dict[str, list[str]]:
    """Steps from the owner-accepted template, per agent lane (empty if none)."""
    data = vault.read_canvas(ACCEPTED_TEMPLATE)
    if not data or validate(data):
        return {}
    out: dict[str, list[str]] = {}
    for lane, nodes in lane_notes(data).items():
        if lane in AGENT_LANES:
            out[lane] = [n["text"].split("\n")[0] for n in nodes if n.get("text")]
    return out
