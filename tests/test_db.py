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
