"""SQLite storage: connection setup and forward-only migrations."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

# Each entry is (version, SQL). Never edit a released migration; append a new one.
MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE sources (
            id                TEXT PRIMARY KEY,
            kind              TEXT NOT NULL,
            last_collected_at TEXT,
            last_status       TEXT,
            last_error        TEXT
        );

        CREATE TABLE work_items (
            id             INTEGER PRIMARY KEY,
            source_id      TEXT NOT NULL REFERENCES sources(id),
            external_id    TEXT NOT NULL,
            kind           TEXT NOT NULL,
            title          TEXT NOT NULL,
            url            TEXT,
            project        TEXT,
            author         TEXT,
            roles          TEXT NOT NULL DEFAULT '[]',
            state          TEXT NOT NULL,
            status         TEXT NOT NULL,
            status_reason  TEXT,
            ci_state       TEXT,
            snapshot_json  TEXT NOT NULL,
            first_seen_at  TEXT NOT NULL,
            last_seen_at   TEXT NOT NULL,
            changed_at     TEXT NOT NULL,
            external_updated_at TEXT,
            UNIQUE (source_id, external_id)
        );
        CREATE INDEX work_items_state ON work_items(state, status);

        CREATE TABLE events (
            id             INTEGER PRIMARY KEY,
            work_item_id   INTEGER REFERENCES work_items(id),
            source_id      TEXT NOT NULL,
            kind           TEXT NOT NULL,
            summary        TEXT NOT NULL,
            needs_judgment INTEGER NOT NULL DEFAULT 0,
            dedupe_key     TEXT UNIQUE,
            data_json      TEXT NOT NULL DEFAULT '{}',
            created_at     TEXT NOT NULL
        );
        CREATE INDEX events_item ON events(work_item_id, created_at);

        CREATE TABLE collect_runs (
            id             INTEGER PRIMARY KEY,
            source_id      TEXT NOT NULL,
            started_at     TEXT NOT NULL,
            finished_at    TEXT,
            status         TEXT NOT NULL,
            items_seen     INTEGER NOT NULL DEFAULT 0,
            items_changed  INTEGER NOT NULL DEFAULT 0,
            events_emitted INTEGER NOT NULL DEFAULT 0,
            error          TEXT
        );
        """,
    ),
]


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    # WAL lets the dashboard read while a watcher writes.
    conn.execute("PRAGMA journal_mode = WAL")
    migrate(conn)
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> int:
    current = schema_version(conn)
    for version, sql in MIGRATIONS:
        if version <= current:
            continue
        with conn:
            conn.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {version};\nCOMMIT;")
        current = version
    return current


@contextmanager
def open_db(path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()
