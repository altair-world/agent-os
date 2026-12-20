"""Generic collector: snapshot every source, diff against stored state, record events.

The first successful collection of a source is a baseline: its events are stored
(so their dedupe keys are known) but none is flagged as needing judgment, so a
fresh install does not raise an alarm for every PR that was already red.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field, replace

from agent_os import store
from agent_os.db import utcnow
from agent_os.sources.base import EventDraft, SourceAdapter, SourceError, reconcile

log = logging.getLogger("agent_os.collect")


@dataclass
class NewEvent:
    id: int
    work_item_id: int | None
    kind: str
    summary: str
    needs_judgment: bool
    dedupe_key: str | None


@dataclass
class SourceSummary:
    source_id: str
    ok: bool
    baseline: bool = False
    items_seen: int = 0
    items_new: int = 0
    items_changed: int = 0
    items_gone: int = 0
    events: list[NewEvent] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def judgment_events(self) -> list[NewEvent]:
        return [e for e in self.events if e.needs_judgment]

    def line(self) -> str:
        if not self.ok:
            return f"{self.source_id}: error: {self.error}"
        tag = " (baseline)" if self.baseline else ""
        return (
            f"{self.source_id}{tag}: {self.items_seen} items, {self.items_new} new, "
            f"{self.items_changed} changed, {self.items_gone} gone, {len(self.events)} events, "
            f"{len(self.judgment_events)} need judgment"
        )


def _record(
    conn: sqlite3.Connection,
    summary: SourceSummary,
    source_id: str,
    item_id: int | None,
    draft: EventDraft,
    now: str,
) -> None:
    if summary.baseline and draft.needs_judgment:
        draft = EventDraft(
            draft.kind, draft.summary, False, draft.dedupe_key, {**draft.data, "baseline": True}
        )
    event_id = store.insert_event(conn, source_id, item_id, draft, now=now)
    if event_id is not None:
        summary.events.append(
            NewEvent(
                event_id, item_id, draft.kind, draft.summary, draft.needs_judgment, draft.dedupe_key
            )
        )


def collect_source(conn: sqlite3.Connection, adapter: SourceAdapter) -> SourceSummary:
    now = utcnow()
    with conn:
        store.ensure_source(conn, adapter.id, adapter.kind)
        baseline = not store.source_has_collected(conn, adapter.id)
        run_id = conn.execute(
            "INSERT INTO collect_runs (source_id, started_at, status) VALUES (?, ?, 'running')",
            (adapter.id, now),
        ).lastrowid
    summary = SourceSummary(source_id=adapter.id, ok=True, baseline=baseline)
    try:
        _apply(conn, adapter, summary, now, run_id)
    except Exception as exc:  # a broken source must not take down the others
        if not isinstance(exc, SourceError):
            log.exception("collect %s failed", adapter.id)
        message = str(exc) if isinstance(exc, SourceError) else f"{type(exc).__name__}: {exc}"
        summary.ok, summary.error = False, message
        summary.events = []  # the transaction rolled back; nothing was recorded
        summary.items_seen = summary.items_new = summary.items_changed = summary.items_gone = 0
        with conn:
            conn.execute(
                "UPDATE collect_runs SET finished_at = ?, status = 'error', error = ? WHERE id = ?",
                (utcnow(), message, run_id),
            )
            conn.execute(
                "UPDATE sources SET last_status = 'error', last_error = ? WHERE id = ?",
                (message, adapter.id),
            )
    return summary


def _apply(
    conn: sqlite3.Connection, adapter: SourceAdapter, summary: SourceSummary, now: str, run_id: int
) -> None:
    result = adapter.collect()
    summary.warnings = result.warnings
    seen: set[str] = set()
    with conn:
        for snap in result.items:
            seen.add(snap.external_id)
            row = store.get_item_row(conn, adapter.id, snap.external_id)
            old = store.row_snapshot(row)
            if old is not None and row is not None and row["state"] != "open":
                old = None  # a PR that left the watch set and came back counts as new
            snap = replace(snap, baseline=old.baseline if old is not None else summary.baseline)
            snap = reconcile(adapter, old, snap)
            changed = old is None or adapter.state_key(old) != adapter.state_key(snap)
            item_id = store.upsert_item(conn, snap, changed=changed, now=now)
            summary.items_seen += 1
            if old is None:
                summary.items_new += 1
            elif changed:
                summary.items_changed += 1
            if changed:
                for draft in adapter.diff(old, snap):
                    _record(conn, summary, adapter.id, item_id, draft, now)

        if result.complete:
            for row in conn.execute(
                "SELECT id, external_id FROM work_items WHERE source_id = ? AND state = 'open'",
                (adapter.id,),
            ).fetchall():
                if row["external_id"] in seen:
                    continue
                conn.execute(
                    "UPDATE work_items SET state = 'gone', changed_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
                summary.items_gone += 1
                _record(
                    conn,
                    summary,
                    adapter.id,
                    row["id"],
                    EventDraft(
                        "item_left",
                        f"{row['external_id']} left the watch set (closed, merged or "
                        "no longer requested)",
                    ),
                    now,
                )

        conn.execute(
            """UPDATE collect_runs SET finished_at = ?, status = 'ok', items_seen = ?,
               items_changed = ?, events_emitted = ?, error = ? WHERE id = ?""",
            (
                utcnow(),
                summary.items_seen,
                summary.items_changed + summary.items_new,
                len(summary.events),
                json.dumps(result.warnings) if result.warnings else None,
                run_id,
            ),
        )
        conn.execute(
            """UPDATE sources SET last_collected_at = ?, last_status = 'ok', last_error = NULL
               WHERE id = ?""",
            (now, adapter.id),
        )


def collect_all(conn: sqlite3.Connection, adapters: list[SourceAdapter]) -> list[SourceSummary]:
    return [collect_source(conn, adapter) for adapter in adapters]
