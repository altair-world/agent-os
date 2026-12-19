"""Read and write helpers over the SQLite schema."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from agent_os.db import utcnow
from agent_os.sources.base import EventDraft, WorkItemSnapshot


def ensure_source(conn: sqlite3.Connection, source_id: str, kind: str) -> None:
    conn.execute(
        "INSERT INTO sources (id, kind) VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
        (source_id, kind),
    )


def source_has_collected(conn: sqlite3.Connection, source_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM collect_runs WHERE source_id = ? AND status = 'ok' LIMIT 1", (source_id,)
    ).fetchone()
    return row is not None


def get_item_row(conn: sqlite3.Connection, source_id: str, external_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM work_items WHERE source_id = ? AND external_id = ?",
        (source_id, external_id),
    ).fetchone()


def row_snapshot(row: sqlite3.Row | None) -> WorkItemSnapshot | None:
    if row is None:
        return None
    return WorkItemSnapshot.from_json(json.loads(row["snapshot_json"]))


def upsert_item(
    conn: sqlite3.Connection, snap: WorkItemSnapshot, changed: bool, now: str | None = None
) -> int:
    now = now or utcnow()
    params: dict[str, Any] = {
        "source_id": snap.source_id,
        "external_id": snap.external_id,
        "kind": snap.kind,
        "title": snap.title,
        "url": snap.url,
        "project": snap.project,
        "author": snap.author,
        "roles": json.dumps(list(snap.roles)),
        "state": snap.state,
        "status": snap.status,
        "status_reason": snap.status_reason,
        "ci_state": snap.ci_state,
        "snapshot_json": json.dumps(snap.to_json(), sort_keys=True),
        "now": now,
        "changed": 1 if changed else 0,
        "external_updated_at": snap.external_updated_at,
    }
    conn.execute(
        """
        INSERT INTO work_items (source_id, external_id, kind, title, url, project, author, roles,
            state, status, status_reason, ci_state, snapshot_json, first_seen_at, last_seen_at,
            changed_at, external_updated_at)
        VALUES (:source_id, :external_id, :kind, :title, :url, :project, :author, :roles,
            :state, :status, :status_reason, :ci_state, :snapshot_json, :now, :now, :now,
            :external_updated_at)
        ON CONFLICT(source_id, external_id) DO UPDATE SET
            kind = excluded.kind, title = excluded.title, url = excluded.url,
            project = excluded.project, author = excluded.author, roles = excluded.roles,
            state = excluded.state, status = excluded.status,
            status_reason = excluded.status_reason, ci_state = excluded.ci_state,
            snapshot_json = excluded.snapshot_json, last_seen_at = excluded.last_seen_at,
            external_updated_at = excluded.external_updated_at,
            changed_at = CASE WHEN :changed THEN :now ELSE work_items.changed_at END
        """,
        params,
    )
    row = get_item_row(conn, snap.source_id, snap.external_id)
    assert row is not None
    return int(row["id"])


def insert_event(
    conn: sqlite3.Connection,
    source_id: str,
    work_item_id: int | None,
    draft: EventDraft,
    now: str | None = None,
    extra: dict[str, Any] | None = None,
) -> int | None:
    """Insert an event; returns its id, or None if its dedupe key was seen before."""
    data = dict(draft.data)
    if extra:
        data.update(extra)
    cur = conn.execute(
        """
        INSERT INTO events (work_item_id, source_id, kind, summary, needs_judgment, dedupe_key,
            data_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dedupe_key) DO NOTHING
        """,
        (
            work_item_id,
            source_id,
            draft.kind,
            draft.summary,
            1 if draft.needs_judgment else 0,
            draft.dedupe_key,
            json.dumps(data, sort_keys=True),
            now or utcnow(),
        ),
    )
    return cur.lastrowid if cur.rowcount else None


def open_items(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM work_items WHERE state = 'open'
        ORDER BY CASE status WHEN 'needs_you' THEN 0 WHEN 'failed' THEN 1
                 WHEN 'running' THEN 2 ELSE 3 END,
                 COALESCE(external_updated_at, changed_at) DESC
        """
    ).fetchall()


def item(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM work_items WHERE id = ?", (item_id,)).fetchone()


def item_events(conn: sqlite3.Connection, item_id: int, limit: int = 20) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM events WHERE work_item_id = ? ORDER BY id DESC LIMIT ?", (item_id, limit)
    ).fetchall()


def status_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {"failed": 0, "needs_you": 0, "running": 0, "waiting": 0}
    for row in conn.execute(
        "SELECT status, COUNT(*) AS n FROM work_items WHERE state = 'open' GROUP BY status"
    ):
        counts[row["status"]] = row["n"]
    return counts


def sources(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM sources ORDER BY id").fetchall()
