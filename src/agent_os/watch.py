"""One deterministic check of a source. Dagu runs it on a schedule.

A check collects, compares with the stored state and exits. If nothing changed,
nothing else happens and no AI is called. A change that needs the owner's
judgment (CI failing on their PR, a review request, a conflict, requested
changes) wakes an Orca bot once through its webhook; see ``agent_os.wake``.
"""

from __future__ import annotations

import json
import logging
import sqlite3

from agent_os import boards, wake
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


def new_changes(conn: sqlite3.Connection, adapter: SourceAdapter) -> list[dict[str, str]]:
    """Judgment events that still hold and that nobody was woken for yet.

    Read from the events table rather than from this run's summary, so events
    recorded by ``agent-os collect`` or by a run that crashed are not lost.
    """
    events = conn.execute(
        """SELECT e.dedupe_key, e.kind, w.external_id, w.url, w.state, w.snapshot_json
           FROM events e JOIN work_items w ON w.id = e.work_item_id
           LEFT JOIN outbox_keys k ON k.key = e.dedupe_key
           WHERE e.source_id = ? AND e.needs_judgment = 1 AND e.dedupe_key IS NOT NULL
             AND k.key IS NULL
           ORDER BY e.id""",
        (adapter.id,),
    ).fetchall()
    current = [e for e in events if still_applies(e, adapter)]
    wake.forget(conn, [e["dedupe_key"] for e in events if e not in current])
    # No titles or check names: the body passes through Orca's webhook service.
    return [
        {"key": e["dedupe_key"], "kind": e["kind"], "ref": e["external_id"], "url": e["url"]}
        for e in current
    ]


def check(
    conn: sqlite3.Connection, cfg: Config, adapter: SourceAdapter, send: wake.Sender = wake.post
) -> tuple[bool, str]:
    """Run one check. Returns whether it succeeded, and a line for the run history."""
    summary = collect_source(conn, adapter)
    errors = [] if summary.ok else [f"collect: {summary.error}"]
    if changes := new_changes(conn, adapter) if summary.ok else []:
        if adapter.id in wake.urls(cfg.home):
            wake.enqueue(conn, adapter.id, changes)
        else:  # they stay in the events table and go out as one call once there is a webhook
            errors.append(
                f"{len(changes)} change(s) waiting; run `agent-os wake set {adapter.id}` first"
            )
    delivered, failed = wake.deliver(conn, cfg.home, adapter.id, send)
    errors += failed
    touched = sorted({e.work_item_id for e in summary.events if e.work_item_id})
    vault = boards.get_vault(cfg) if touched else None
    if vault is not None:
        try:
            boards.sync_all(conn, vault, item_ids=touched)
        except Exception as exc:  # boards are a view; a vault problem must not fail the check
            log.warning("board sync failed: %s", exc)
    if errors:
        line = f"watch {adapter.id}: error: {'; '.join(errors)}"
    elif not summary.events and not delivered:
        line = f"watch {adapter.id}: no change, nobody woken"
    else:
        line = f"watch {adapter.id}: {len(summary.events)} events, bot woken {delivered} time(s)"
    log.info("%s", line)
    return not errors, line
