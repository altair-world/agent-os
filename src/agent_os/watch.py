"""One deterministic check of a source. Dagu runs it on a schedule.

A check collects, compares with the stored state and exits. If nothing changed,
nothing else happens and no AI is called. A change that needs the owner's
judgment (CI failing on their PR, a review request, a conflict, requested
changes) is queued, and an Orca bot is started to handle it; see ``agent_os.wake``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import UTC, datetime

from agent_os import boards, orca, wake
from agent_os.collect import collect_source
from agent_os.config import Config
from agent_os.sources.base import SourceAdapter, WorkItemSnapshot

log = logging.getLogger("agent_os.watch")


def still_applies(event: sqlite3.Row, adapter: SourceAdapter) -> bool:
    """Is the event's condition still true of its item?"""
    triggers = getattr(adapter, "current_triggers", None)
    if triggers is None:
        return True
    if event["state"] != "open":
        return False
    snap = WorkItemSnapshot.from_json(json.loads(event["snapshot_json"]))
    return event["dedupe_key"] in {t.dedupe_key for t in triggers(snap)}


def refresh(conn: sqlite3.Connection, adapter: SourceAdapter, now: datetime) -> None:
    """Queue judgment events that hold, and close those that are over.

    Read from the events table rather than from this run's summary, so events
    recorded by ``agent-os collect`` or by a run that crashed are not lost.
    """
    events = conn.execute(
        """SELECT e.dedupe_key, e.kind, w.external_id, w.url, w.state, w.snapshot_json
           FROM events e JOIN work_items w ON w.id = e.work_item_id
           LEFT JOIN changes c ON c.key = e.dedupe_key
           WHERE e.source_id = ? AND e.needs_judgment = 1 AND e.dedupe_key IS NOT NULL
             AND c.done_at IS NULL
           ORDER BY e.id""",
        (adapter.id,),
    ).fetchall()
    wake.add(
        conn,
        adapter.id,
        [
            (e["dedupe_key"], {"kind": e["kind"], "ref": e["external_id"], "url": e["url"]})
            for e in events
        ],
        now,
    )
    wake.drop(conn, [e["dedupe_key"] for e in events if not still_applies(e, adapter)], now)


def check(
    conn: sqlite3.Connection,
    cfg: Config,
    adapter: SourceAdapter,
    run: orca.Runner,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Run one check. Returns whether it succeeded, and a line for the run history."""
    now = now or datetime.now(UTC)
    summary = collect_source(conn, adapter)
    if summary.ok:
        refresh(conn, adapter, now)
    woken, note = wake.start(conn, cfg.automations, adapter.id, run, now)
    touched = sorted({e.work_item_id for e in summary.events if e.work_item_id})
    vault = boards.get_vault(cfg) if touched else None
    if vault is not None:
        try:
            boards.sync_all(conn, vault, item_ids=touched)
        except Exception as exc:  # boards are a view; a vault problem must not fail the check
            log.warning("board sync failed: %s", exc)
    parts = [f"{len(summary.events)} events"] if summary.events else []
    if not summary.ok:
        parts.append(f"error: collect: {summary.error}")
    if note:
        parts.append(note if woken else f"error: {note}")
    line = f"watch {adapter.id}: " + ("; ".join(parts) or "no change, nobody woken")
    log.info("%s", line)
    return summary.ok and woken, line
