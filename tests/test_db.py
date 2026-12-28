from __future__ import annotations

from agent_os.db import MIGRATIONS, connect, migrate, schema_version


def test_migrations_idempotent(cfg):
    conn = connect(cfg.db_path)
    latest = MIGRATIONS[-1][0]
    assert schema_version(conn) == latest
    assert migrate(conn) == latest
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"sources", "work_items", "events", "collect_runs"} <= tables
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


def test_data_dir_is_private(cfg):
    assert (cfg.home.stat().st_mode & 0o777) == 0o700


def test_upgrade_keeps_old_briefs_and_log(cfg):
    """Homes at version 2 (main) and 3 (an unmerged branch) both reach the new schema."""
    import sqlite3

    for start in (2, 3):
        path = cfg.home / f"v{start}.db"
        old = sqlite3.connect(path)
        for version, sql in MIGRATIONS:
            if version <= 2:
                old.executescript(sql)
        old.execute(f"PRAGMA user_version = {start}")
        old.execute(
            """INSERT INTO briefs (title, bottom_line, situation, options_json, recommendation,
               recommendation_why, risk_level, reversibility, source, status, created_at)
               VALUES ('t', 'b', 's', '[]', 'A', 'w', 'low', 'reversible', 'x', 'open', 'now')"""
        )
        old.execute("INSERT INTO decision_log VALUES (1, 1, 'filed', '{}', 'now')")
        old.commit()
        old.close()
        conn = connect(path)
        assert schema_version(conn) == MIGRATIONS[-1][0]
        assert conn.execute("SELECT COUNT(*) FROM briefs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM decision_log").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] == 0
        conn.close()
