"""Deterministic watchers. Dagu runs them on a schedule; each run diffs and exits.

A run collects every source and compares it with stored state. Unchanged state
produces no events, so it costs zero AI calls. For each new event that needs
judgment (a new CI failure, a new review request, a conflict, requested
changes), the watcher:

1. skips it if a brief with the event's dedupe key already exists. This is the
   one stable outbound interface: an event never opens two briefs, and the
   check happens before any AI is woken;
2. skips it if the condition no longer holds;
3. drafts the brief from the deterministic template and, if AI is on and the
   per-run budget allows, wakes ``claude -p`` once to sharpen the wording,
   keeping the template's key fields;
4. files it into the decision inbox.

It also applies defaults past their deadline, withdraws watcher briefs whose
condition cleared (CI green again, review request gone, PR merged), and
refreshes the affected whiteboards. Every run is a ``watch_runs`` row and one
log line. Every wake is a ``wakes`` row.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent_os.ai import AIResult, extract_json, record_wake
from agent_os.collect import collect_all
from agent_os.config import Config
from agent_os.db import utcnow
from agent_os.decisions import importer, service
from agent_os.decisions.brief import Brief, BriefError, parse_brief
from agent_os.sources.base import SourceAdapter, WorkItemSnapshot

log = logging.getLogger("agent_os.watch")
AUTO_SOURCES = ("importer", "watcher")


class Asker(Protocol):
    def ask(self, prompt: str) -> AIResult: ...


@dataclass
class WatchSummary:
    watcher: str
    ok: bool = True
    changed: int = 0
    events: int = 0
    judgment_events: int = 0
    briefs_filed: list[int] = field(default_factory=list)
    briefs_deduped: int = 0
    briefs_withdrawn: list[int] = field(default_factory=list)
    briefs_defaulted: list[int] = field(default_factory=list)
    ai_calls: int = 0
    tokens: int = 0
    errors: list[str] = field(default_factory=list)
    changed_items: set[int] = field(default_factory=set)

    def line(self) -> str:
        if not self.ok:
            return f"watch {self.watcher}: error: {'; '.join(self.errors)}"
        if (
            self.changed == 0
            and self.events == 0
            and not (self.briefs_withdrawn or self.briefs_defaulted)
        ):
            return f"watch {self.watcher}: no state change; ai_calls=0"
        return (
            f"watch {self.watcher}: {self.changed} changed, {self.events} events, "
            f"{self.judgment_events} need judgment, briefs filed={len(self.briefs_filed)} "
            f"deduped={self.briefs_deduped} withdrawn={len(self.briefs_withdrawn)} "
            f"defaulted={len(self.briefs_defaulted)}; ai_calls={self.ai_calls} "
            f"tokens={self.tokens}"
        )


DRAFT_PROMPT = """You draft decision briefs for a solo developer who runs many coding agents.
An automated watcher noticed this change on one of their GitHub pull requests:

EVENT: {event}

PULL REQUEST (JSON):
{item}

Here is a template brief for it (JSON):
{template}

Rewrite the template so the owner can decide in under a minute. Use only the facts
above; do not invent logs, causes or people. Keep the same option keys, and keep two to
five mutually exclusive options. Make the bottom line one or two sentences, put the facts
in the situation, give each option its concrete consequences, and explain the
recommendation in one to three sentences. Rate risk_level (low|medium|high) and
reversibility (reversible|costly|irreversible) honestly.

Reply with one JSON object with exactly these keys: title, bottom_line, situation,
options (list of {{key, label, consequences}}), recommendation, recommendation_why,
risk_level, reversibility, risk_notes. No prose outside the JSON.
"""

# Fields the AI may rewrite; everything else comes from the template.
DRAFTABLE = (
    "title",
    "bottom_line",
    "situation",
    "options",
    "recommendation",
    "recommendation_why",
    "risk_level",
    "reversibility",
    "risk_notes",
)


def ai_draft(
    asker: Asker, template: Brief, event: sqlite3.Row, item: sqlite3.Row
) -> tuple[Brief, AIResult]:
    """Let the AI sharpen a template; fall back to the template on any problem."""
    snap = json.loads(item["snapshot_json"])
    facts = {
        "external_id": item["external_id"],
        "title": item["title"],
        "url": item["url"],
        "author": item["author"],
        "roles": snap.get("roles"),
        "status": item["status"],
        "ci_state": item["ci_state"],
        "checks": snap.get("details", {}).get("checks"),
        "review": snap.get("details", {}).get("review_decision"),
        "merge": snap.get("details", {}).get("merge_known"),
        "branch": snap.get("details", {}).get("head_ref"),
    }
    prompt = DRAFT_PROMPT.format(
        event=f"{event['kind']}: {event['summary']}",
        item=json.dumps(facts, indent=2),
        template=json.dumps({k: template.to_json()[k] for k in DRAFTABLE}, indent=2),
    )
    result = asker.ask(prompt)
    if not result.ok:
        return template, result
    try:
        reply = extract_json(result.text)
        merged = template.to_json()
        merged.update({k: reply[k] for k in DRAFTABLE if k in reply})
        # The template owns these: they make dedupe, deadlines and defaults deterministic.
        for key in ("deadline", "default_option", "work_item", "dedupe_key", "links"):
            merged[key] = template.to_json()[key]
        merged["source"] = "watcher"
        draft = parse_brief(merged)
        if draft.option(template.default_option or "") is None:
            raise BriefError("draft dropped the default option")
        return draft, result
    except (ValueError, KeyError, TypeError, BriefError) as exc:
        result.error = f"draft rejected, used template: {exc}"[:500]
        return template, result


def key_kind(dedupe_key: str) -> str:
    """Kind part of a source dedupe key ``<source>:<external id>:<kind>:<suffix>``."""
    parts = dedupe_key.split(":")
    return parts[2] if len(parts) >= 4 else ""


def _withdraw_cleared(
    conn: sqlite3.Connection, adapters: list[SourceAdapter], summary: WatchSummary
) -> None:
    """Withdraw auto briefs whose kind of condition no longer holds for their item.

    The check is per kind, not per exact key: a conflict that survives a push keeps
    its brief, even though the key (which names the old head) no longer matches.
    """
    by_source = {a.id: a for a in adapters}
    rows = conn.execute(
        f"""SELECT b.id, b.dedupe_key, w.* FROM briefs b JOIN work_items w
            ON w.id = b.work_item_id
            WHERE b.status = 'open' AND b.source IN ({",".join("?" * len(AUTO_SOURCES))})
              AND b.dedupe_key IS NOT NULL""",
        AUTO_SOURCES,
    ).fetchall()
    for row in rows:
        adapter = by_source.get(row["source_id"])
        triggers = getattr(adapter, "current_triggers", None)
        if triggers is None:
            continue
        if row["state"] != "open":
            reason = f"{row['external_id']} left the watch set (closed, merged or reassigned)"
        else:
            snap = WorkItemSnapshot.from_json(json.loads(row["snapshot_json"]))
            kinds = {key_kind(d.dedupe_key or "") for d in triggers(snap)}
            if key_kind(row["dedupe_key"]) in kinds:
                continue
            reason = "the condition cleared (CI green, review request gone or conflict resolved)"
        try:
            service.withdraw(conn, row[0], reason)
            summary.briefs_withdrawn.append(row[0])
        except service.DecisionError:
            pass  # decided in the meantime


def run_watch(
    conn: sqlite3.Connection,
    cfg: Config,
    adapters: list[SourceAdapter],
    asker: Asker | None,
    watcher: str = "github",
) -> WatchSummary:
    summary = WatchSummary(watcher)
    started = utcnow()
    with conn:
        run_id = conn.execute(
            "INSERT INTO watch_runs (watcher, started_at, status) VALUES (?, ?, 'running')",
            (watcher, started),
        ).lastrowid
    try:
        for s in collect_all(conn, adapters):
            if not s.ok:
                summary.ok = False
                summary.errors.append(f"{s.source_id}: {s.error}")
                continue
            summary.changed += s.items_changed + s.items_new + s.items_gone
            summary.events += len(s.events)
            summary.changed_items |= {e.work_item_id for e in s.events if e.work_item_id}
            for ev in s.judgment_events:
                summary.judgment_events += 1
                _handle(conn, cfg, adapters, asker, ev.id, summary)
        service.link_briefs(conn)
        summary.briefs_defaulted = service.expire_overdue(conn)
        _withdraw_cleared(conn, adapters, summary)
        _sync_boards(conn, cfg, summary)
    except Exception as exc:  # a run must always be recorded
        log.exception("watch %s failed", watcher)
        summary.ok = False
        summary.errors.append(f"{type(exc).__name__}: {exc}")
    with conn:
        conn.execute(
            """UPDATE watch_runs SET finished_at = ?, status = ?, changed = ?, events = ?,
               judgment_events = ?, briefs_filed = ?, briefs_deduped = ?, briefs_withdrawn = ?,
               briefs_defaulted = ?, ai_calls = ?, tokens = ?, summary = ?, error = ?
               WHERE id = ?""",
            (
                utcnow(),
                "ok" if summary.ok else "error",
                summary.changed,
                summary.events,
                summary.judgment_events,
                len(summary.briefs_filed),
                summary.briefs_deduped,
                len(summary.briefs_withdrawn),
                len(summary.briefs_defaulted),
                summary.ai_calls,
                summary.tokens,
                summary.line(),
                "; ".join(summary.errors) or None,
                run_id,
            ),
        )
    log.info("%s", summary.line())
    return summary


def _handle(
    conn: sqlite3.Connection,
    cfg: Config,
    adapters: list[SourceAdapter],
    asker: Asker | None,
    event_id: int,
    summary: WatchSummary,
) -> None:
    event = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if event is None or not event["dedupe_key"]:
        return
    if conn.execute("SELECT 1 FROM briefs WHERE dedupe_key = ?", (event["dedupe_key"],)).fetchone():
        summary.briefs_deduped += 1  # same event, same brief: nothing to send, no AI
        return
    if not importer.still_applies(conn, event, adapters):
        return
    template = importer.brief_for_event(conn, event)
    if template is None:
        return
    template.source = "watcher"
    brief = template
    if asker is not None and cfg.ai.enabled and summary.ai_calls < cfg.ai.max_wakes_per_run:
        item = conn.execute(
            "SELECT * FROM work_items WHERE id = ?", (event["work_item_id"],)
        ).fetchone()
        brief, result = ai_draft(asker, template, event, item)
        summary.ai_calls += 1
        summary.tokens += result.tokens
        record_wake(
            conn, "draft_brief", f"{event['kind']}: {event['summary']}", event["dedupe_key"], result
        )
    filed = service.file_brief(conn, brief)
    if not filed.created:
        summary.briefs_deduped += 1
        return
    summary.briefs_filed.append(filed.id)
    # A newer brief of the same kind for the same item (CI failing again on a new
    # commit) supersedes older open ones, so the inbox holds one question per issue.
    kind = key_kind(event["dedupe_key"])
    older = conn.execute(
        f"""SELECT id, dedupe_key FROM briefs WHERE status = 'open' AND id != ?
            AND work_item_id = ? AND source IN ({",".join("?" * len(AUTO_SOURCES))})""",
        (filed.id, event["work_item_id"], *AUTO_SOURCES),
    ).fetchall()
    for row in older:
        if row["dedupe_key"] and key_kind(row["dedupe_key"]) == kind:
            try:
                service.withdraw(conn, row["id"], f"superseded by brief #{filed.id}")
                summary.briefs_withdrawn.append(row["id"])
            except service.DecisionError:
                pass


def _sync_boards(conn: sqlite3.Connection, cfg: Config, summary: WatchSummary) -> None:
    from agent_os.boards import get_vault, sync_all

    vault = get_vault(cfg)
    if vault is None:
        return
    briefs = summary.briefs_filed + summary.briefs_withdrawn + summary.briefs_defaulted
    if not summary.changed_items and not briefs:
        return
    try:
        sync_all(conn, vault, item_ids=sorted(summary.changed_items), brief_ids=briefs)
    except Exception as exc:  # boards are a view; never fail the watcher for them
        log.warning("board sync failed: %s", exc)


def savings(conn: sqlite3.Connection, since: str | None = None) -> dict[str, Any]:
    """How many runs needed no AI, and what the wakes cost, for the dashboard."""
    where, params = ("WHERE started_at >= ?", [since]) if since else ("", [])
    runs = conn.execute(
        f"""SELECT COUNT(*) AS runs, COALESCE(SUM(ai_calls = 0), 0) AS zero_ai,
                   COALESCE(SUM(ai_calls), 0) AS ai_calls, COALESCE(SUM(tokens), 0) AS tokens,
                   COALESCE(SUM(status = 'error'), 0) AS errors
            FROM watch_runs {where}""",
        params,
    ).fetchone()
    wakes = conn.execute(
        f"""SELECT COUNT(*) AS n, COALESCE(SUM(cost_usd), 0) AS cost,
                   COALESCE(SUM(input_tokens + output_tokens + cache_read_tokens
                                + cache_creation_tokens), 0) AS tokens
            FROM wakes {where}""",
        params,
    ).fetchone()
    last = conn.execute("SELECT * FROM watch_runs ORDER BY id DESC LIMIT 1").fetchone()
    return {
        "runs": runs["runs"],
        "zero_ai": runs["zero_ai"],
        "ai_calls": runs["ai_calls"],
        "errors": runs["errors"],
        "wakes": wakes["n"],
        "wake_tokens": wakes["tokens"],
        "cost_usd": round(wakes["cost"], 4),
        "last": last,
    }
