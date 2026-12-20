"""Filing briefs, deciding them, and the append-only decision log.

``decision_log`` is the record of truth: every filing, decision, default,
withdrawal and outcome is appended there with the full context, and SQLite
triggers refuse UPDATE and DELETE. ``briefs.status`` is a cached projection for
fast queries.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from agent_os.db import utcnow
from agent_os.decisions.brief import Brief, brief_from_row

ACTIONS = ("approve", "pick", "modify")
OUTCOMES = ("good", "mixed", "bad", "unknown")


class DecisionError(ValueError):
    pass


@dataclass
class Filed:
    id: int
    created: bool


def _log(
    conn: sqlite3.Connection, brief_id: int, entry: str, payload: dict[str, Any], now: str
) -> None:
    conn.execute(
        "INSERT INTO decision_log (brief_id, entry, payload_json, created_at) VALUES (?, ?, ?, ?)",
        (brief_id, entry, json.dumps(payload, sort_keys=True), now),
    )


def _resolve_item(conn: sqlite3.Connection, ref: str | None) -> int | None:
    if not ref:
        return None
    if ref.isdigit():
        row = conn.execute("SELECT id FROM work_items WHERE id = ?", (int(ref),)).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM work_items WHERE external_id = ? ORDER BY last_seen_at DESC LIMIT 1",
            (ref,),
        ).fetchone()
    return int(row["id"]) if row else None


def file_brief(conn: sqlite3.Connection, brief: Brief, now: str | None = None) -> Filed:
    """Store a brief once. A brief with a known dedupe key returns the existing id."""
    now = now or utcnow()
    with conn:
        if brief.dedupe_key:
            row = conn.execute(
                "SELECT id FROM briefs WHERE dedupe_key = ?", (brief.dedupe_key,)
            ).fetchone()
            if row:
                return Filed(int(row["id"]), False)
        item_id = _resolve_item(conn, brief.work_item)
        cur = conn.execute(
            """
            INSERT INTO briefs (title, bottom_line, situation, options_json, recommendation,
                recommendation_why, risk_level, reversibility, risk_notes, deadline,
                default_option, work_item_id, work_item_ref, source, dedupe_key, links_json,
                status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
            ON CONFLICT(dedupe_key) DO NOTHING
            """,
            (
                brief.title,
                brief.bottom_line,
                brief.situation,
                json.dumps([o.__dict__ for o in brief.options]),
                brief.recommendation,
                brief.recommendation_why,
                brief.risk_level,
                brief.reversibility,
                brief.risk_notes,
                brief.deadline,
                brief.default_option,
                item_id,
                brief.work_item,
                brief.source,
                brief.dedupe_key,
                json.dumps(brief.links),
                now,
            ),
        )
        if not cur.rowcount:  # lost a race with another writer using the same key
            row = conn.execute(
                "SELECT id FROM briefs WHERE dedupe_key = ?", (brief.dedupe_key,)
            ).fetchone()
            return Filed(int(row["id"]), False)
        brief_id = int(cur.lastrowid)
        _log(conn, brief_id, "filed", {"brief": brief.to_json(), "work_item_id": item_id}, now)
    return Filed(brief_id, True)


def get(conn: sqlite3.Connection, brief_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()


def _seconds_between(start: str, end: str) -> int:
    a = datetime.fromisoformat(start)
    b = datetime.fromisoformat(end)
    return max(int((b - a).total_seconds()), 0)


def decide(
    conn: sqlite3.Connection,
    brief_id: int,
    action: str,
    option: str | None = None,
    note: str = "",
    now: str | None = None,
) -> dict[str, Any]:
    """Record the owner's decision on an open brief and return the log payload.

    ``approve`` takes the recommendation; ``pick`` takes ``option``; ``modify``
    takes ``option`` with a required ``note`` saying what to change.
    """
    now = now or utcnow()
    note = (note or "").strip()
    if action not in ACTIONS:
        raise DecisionError(f"action must be one of {ACTIONS}")
    # Past its deadline the agent may already have taken the default; record that
    # instead of a late answer the agent never saw.
    expire_overdue(conn, now)
    with conn:
        row = get(conn, brief_id)
        if row is None:
            raise DecisionError(f"no brief {brief_id}")
        if row["status"] == "defaulted":
            raise DecisionError(
                f"brief {brief_id} passed its deadline; default {row['decision_option']} applied"
            )
        if row["status"] != "open":
            raise DecisionError(f"brief {brief_id} is already {row['status']}")
        brief = brief_from_row(row)
        if action == "approve":
            option = brief.recommendation
        elif option is None or brief.option(option) is None:
            raise DecisionError(f"option must be one of {[o.key for o in brief.options]}")
        if action == "modify" and not note:
            raise DecisionError("modify needs a note saying what to change")
        chosen = brief.option(option or "")
        assert chosen is not None
        payload = {
            "action": action,
            "option": chosen.key,
            "option_label": chosen.label,
            "note": note,
            "recommendation": brief.recommendation,
            "followed_recommendation": chosen.key == brief.recommendation and action != "modify",
            "seconds_to_decide": _seconds_between(row["created_at"], now),
            "decided_by": "owner",
        }
        _close(conn, brief_id, "decided", now, chosen.key, action)
        _log(conn, brief_id, "decided", payload, now)
    return payload


def _close(
    conn: sqlite3.Connection,
    brief_id: int,
    status: str,
    now: str,
    option: str | None = None,
    action: str | None = None,
) -> None:
    """Move an open brief to ``status``; the guard makes concurrent writers lose cleanly."""
    cur = conn.execute(
        "UPDATE briefs SET status = ?, decided_at = ?, decision_option = ?, decision_action = ? "
        "WHERE id = ? AND status = 'open'",
        (status, now, option, action, brief_id),
    )
    if cur.rowcount != 1:
        row = get(conn, brief_id)
        raise DecisionError(f"brief {brief_id} is already {row['status'] if row else 'gone'}")


def withdraw(conn: sqlite3.Connection, brief_id: int, reason: str, now: str | None = None) -> None:
    now = now or utcnow()
    with conn:
        row = get(conn, brief_id)
        if row is None:
            raise DecisionError(f"no brief {brief_id}")
        if row["status"] != "open":
            raise DecisionError(f"brief {brief_id} is already {row['status']}")
        _close(conn, brief_id, "withdrawn", now)
        _log(conn, brief_id, "withdrawn", {"reason": reason}, now)


def expire_overdue(conn: sqlite3.Connection, now: str | None = None) -> list[int]:
    """Apply the stated default to open briefs past their deadline (records only).

    Called lazily by every reader (dashboard, ``brief show``/``list``, the watcher)
    so an agent polling its brief sees ``defaulted`` once the deadline passes.
    """
    now = now or utcnow()
    now_dt = datetime.fromisoformat(now)
    expired = []
    with conn:
        rows = conn.execute(
            "SELECT * FROM briefs WHERE status = 'open' AND deadline IS NOT NULL"
        ).fetchall()
        for row in rows:
            if datetime.fromisoformat(row["deadline"]) > now_dt:
                continue
            cur = conn.execute(
                "UPDATE briefs SET status = 'defaulted', decided_at = ?, decision_option = ?, "
                "decision_action = 'default' WHERE id = ? AND status = 'open'",
                (now, row["default_option"], row["id"]),
            )
            if cur.rowcount != 1:
                continue  # someone decided it in the meantime
            _log(
                conn,
                row["id"],
                "defaulted",
                {"option": row["default_option"], "deadline": row["deadline"]},
                now,
            )
            expired.append(int(row["id"]))
    return expired


def link_briefs(conn: sqlite3.Connection) -> int:
    """Attach briefs filed before their work item was collected; returns how many."""
    with conn:
        cur = conn.execute(
            """
            UPDATE briefs SET work_item_id = (
                SELECT w.id FROM work_items w WHERE w.external_id = briefs.work_item_ref
                ORDER BY w.last_seen_at DESC LIMIT 1)
            WHERE work_item_id IS NULL AND work_item_ref IS NOT NULL
              AND EXISTS (SELECT 1 FROM work_items w WHERE w.external_id = briefs.work_item_ref)
            """
        )
    return cur.rowcount


def refresh(conn: sqlite3.Connection, now: str | None = None) -> None:
    """Bring the cached projections up to date before reading briefs."""
    expire_overdue(conn, now)
    link_briefs(conn)


def record_outcome(
    conn: sqlite3.Connection, brief_id: int, result: str, note: str = "", now: str | None = None
) -> None:
    """Append what happened after the decision; may be called more than once."""
    if result not in OUTCOMES:
        raise DecisionError(f"result must be one of {OUTCOMES}")
    now = now or utcnow()
    with conn:
        row = get(conn, brief_id)
        if row is None:
            raise DecisionError(f"no brief {brief_id}")
        if row["status"] == "open":
            raise DecisionError(f"brief {brief_id} is still open; decide it first")
        conn.execute("UPDATE briefs SET outcome = ? WHERE id = ?", (result, brief_id))
        _log(conn, brief_id, "outcome", {"result": result, "note": note.strip()}, now)


def open_briefs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM briefs WHERE status = 'open'
        ORDER BY CASE risk_level WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END,
                 COALESCE(deadline, '9999') ASC, id ASC
        """
    ).fetchall()


def list_briefs(
    conn: sqlite3.Connection, status: str | None = None, limit: int = 100
) -> list[sqlite3.Row]:
    if status:
        return conn.execute(
            "SELECT * FROM briefs WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit)
        ).fetchall()
    return conn.execute("SELECT * FROM briefs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


def briefs_for_item(conn: sqlite3.Connection, item_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM briefs WHERE work_item_id = ? ORDER BY id DESC", (item_id,)
    ).fetchall()


def log_entries(
    conn: sqlite3.Connection, brief_id: int | None = None, since: str | None = None
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM decision_log WHERE 1=1"
    params: list[Any] = []
    if brief_id is not None:
        sql += " AND brief_id = ?"
        params.append(brief_id)
    if since:
        sql += " AND created_at >= ?"
        params.append(since)  # callers pass UTC isoformat (see normalize_deadline)
    sql += " ORDER BY id"
    return [
        {
            "id": r["id"],
            "brief_id": r["brief_id"],
            "entry": r["entry"],
            "created_at": r["created_at"],
            **json.loads(r["payload_json"]),
        }
        for r in conn.execute(sql, params)
    ]


def status_from_log(conn: sqlite3.Connection, brief_id: int) -> str:
    """Rebuild a brief's status from the log alone (the record of truth)."""
    status = "missing"
    for e in log_entries(conn, brief_id):
        if e["entry"] == "filed":
            status = "open"
        elif e["entry"] in ("decided", "defaulted", "withdrawn"):
            status = e["entry"]
    return status


def overdue(row: sqlite3.Row, now: datetime | None = None) -> bool:
    if not row["deadline"]:
        return False
    return datetime.fromisoformat(row["deadline"]) <= (now or datetime.now(UTC))
