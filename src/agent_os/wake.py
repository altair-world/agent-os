"""Hand changes to an Orca bot, by starting its automation with ``orca automations run``.

The command carries no data. The changes wait in the ``changes`` table, and the
woken bot reads them with ``agent-os changes take`` and marks each one with
``agent-os changes done``. A change is:

- waiting  found, nobody has read it
- taken    read by a run, which has ``RUN_LIMIT`` to handle it
- done     handled, or over before anybody looked. Its key is never queued again

Orca's run history says whether a run is still working, so nothing about runs is
stored here. While one works or waits for the owner's approval, no other is
started. Once it ended, whatever it
left unhandled is free again and the next check starts a new run.
"""

from __future__ import annotations

import fcntl
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent_os import orca

QUEUES = ("github", "shadow")
# A run that Orca still shows as working after this long counts as dead.
RUN_LIMIT = timedelta(hours=2)
# Runs that end without handling anything are repeated after 8, 16, 32... minutes.
# 8 is less than the 10 minutes between checks, so the first repeat is the next check.
FIRST_WAIT, LONGEST_WAIT = timedelta(minutes=8), timedelta(hours=6)


@contextmanager
def exclusive(home: Path, name: str = "wake") -> Iterator[None]:
    """One run at a time (of starting bots, by default); a second one waits for the first."""
    with open(home / f"{name}.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def add(
    conn: sqlite3.Connection,
    queue: str,
    changes: Iterable[tuple[str, dict[str, Any]]],
    now: datetime,
) -> None:
    """Queue ``(key, what the bot gets to read)`` pairs. A key that was ever queued is skipped."""
    with conn:
        conn.executemany(
            """INSERT INTO changes (key, queue, body_json, found_at) VALUES (?, ?, ?, ?)
               ON CONFLICT (key) DO NOTHING""",
            [(key, queue, json.dumps(body), _iso(now)) for key, body in changes],
        )


def drop(conn: sqlite3.Connection, keys: Iterable[str], now: datetime) -> None:
    """Close changes that are over, whether or not somebody read them."""
    with conn:
        conn.executemany(
            "UPDATE changes SET done_at = ? WHERE key = ? AND done_at IS NULL",
            [(_iso(now), key) for key in keys],
        )


def take(
    conn: sqlite3.Connection, queue: str, now: datetime | None = None
) -> tuple[list[dict[str, Any]], int]:
    """Reserve and return the waiting changes, and count those another read holds."""
    now = now or datetime.now(UTC)
    with conn:  # one statement, so two runs reading at once never get the same change
        rows = conn.execute(
            """UPDATE changes SET taken_at = ?
               WHERE queue = ? AND done_at IS NULL AND (taken_at IS NULL OR taken_at <= ?)
               RETURNING id, body_json""",
            (_iso(now), queue, _iso(now - RUN_LIMIT)),
        ).fetchall()
    found = [
        {"id": r["id"], **json.loads(r["body_json"])} for r in sorted(rows, key=lambda r: r[0])
    ]
    return found, waiting(conn, queue) - len(found)


def done(conn: sqlite3.Connection, ids: list[int], now: datetime | None = None) -> list[int]:
    """Mark changes as handled; repeating it is harmless. Returns the ids that do not exist."""
    with conn:
        for n in ids:
            conn.execute(
                "UPDATE changes SET done_at = ? WHERE id = ? AND done_at IS NULL",
                (_iso(now or datetime.now(UTC)), n),
            )
    return [
        n for n in ids if not conn.execute("SELECT 1 FROM changes WHERE id = ?", (n,)).fetchone()
    ]


def waiting(conn: sqlite3.Connection, queue: str) -> int:
    """Changes that are not done, taken ones included."""
    return conn.execute(
        "SELECT count(*) FROM changes WHERE queue = ? AND done_at IS NULL", (queue,)
    ).fetchone()[0]


def start(
    conn: sqlite3.Connection,
    automations: dict[str, str],
    queue: str,
    run: orca.Runner,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Start the bot if changes wait and no run is working on them.

    Returns whether all is well, and what happened ("" if nothing waits; Orca is
    not called then). Call it inside ``exclusive``.
    """
    now = now or datetime.now(UTC)
    count = waiting(conn, queue)
    if not count:
        return True, ""
    what = f"{count} change(s) waiting"
    automation = automations.get(queue)
    if not automation:
        return False, f"{what}; set {queue} under [orca.automations] in config.toml"
    try:
        runs = orca.automation_runs(run, automation)
        active = [r for r in runs if not r.ended]
        if any(r.chat and orca.is_blocked(run, r.chat) for r in active):
            # Another run would only ask the same again.
            return False, f"{what}; the bot needs your approval or answer in its chat in Orca"
        if any(now - r.started < RUN_LIMIT for r in active):
            return True, f"{what}, the bot is still working"
        # Runs since the last sign of progress: a new change, or one that was closed.
        progress = datetime.fromisoformat(
            conn.execute(
                "SELECT max(max(found_at, coalesce(done_at, ''))) FROM changes WHERE queue = ?",
                (queue,),
            ).fetchone()[0]
        )
        futile = [r.started for r in runs if r.started >= progress]
        if futile:
            again = max(futile) + min(FIRST_WAIT * 2 ** (len(futile) - 1), LONGEST_WAIT)
            if now < again:
                return False, (
                    f"{what}, not handled by the last {len(futile)} run(s); "
                    f"next try after {again.astimezone():%H:%M}"
                )
        with conn:  # whoever took them is gone
            conn.execute(
                "UPDATE changes SET taken_at = NULL WHERE queue = ? AND done_at IS NULL", (queue,)
            )
        orca.run_automation(run, automation)
    except orca.OrcaError as exc:
        return False, f"{what}; {exc}"
    return True, f"bot started for {count} change(s)"
