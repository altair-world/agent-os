"""Whiteboards (JSON Canvas) and cards in the Obsidian vault.

Entry points used by the CLI.
"""

from __future__ import annotations

import logging
import sqlite3

from agent_os.boards.distill import accepted_template_steps
from agent_os.boards.generate import (
    add_note,
    build_task_board,
    slugify,
    sync_all,
    sync_item,
    work_board_rel,
    write_board,
)
from agent_os.boards.vault import Vault, VaultError
from agent_os.config import Config

log = logging.getLogger("agent_os.boards")

__all__ = [
    "Vault",
    "VaultError",
    "board_for_ref",
    "get_vault",
    "open_board",
    "open_task_board",
    "resolve_item",
    "sync_all",
    "work_board_rel",
]


def get_vault(cfg: Config) -> Vault | None:
    """The configured vault, or None when boards are off or the vault is missing."""
    if cfg.vault is None:
        return None
    try:
        return Vault(cfg.vault)
    except VaultError as exc:
        log.warning("%s", exc)
        return None


def resolve_item(conn: sqlite3.Connection, ref: str) -> sqlite3.Row | None:
    """A work item by numeric id or external id (``owner/repo#123``)."""
    if ref.isascii() and ref.isdigit():
        return conn.execute("SELECT * FROM work_items WHERE id = ?", (int(ref),)).fetchone()
    return conn.execute(
        "SELECT * FROM work_items WHERE external_id = ? ORDER BY last_seen_at DESC LIMIT 1",
        (ref,),
    ).fetchone()


def _add_template_steps(vault: Vault, rel: str) -> None:
    for lane, steps in accepted_template_steps(vault).items():
        for step in steps:
            add_note(vault, rel, lane, f"[] {step}")


def open_board(conn: sqlite3.Connection, vault: Vault, item: sqlite3.Row) -> tuple[str, bool]:
    """Create or refresh an item's board. A new board starts from the accepted template."""
    rel = work_board_rel(item)
    created = not vault.exists(rel)
    sync_item(conn, vault, item)
    if created:
        _add_template_steps(vault, rel)
    return rel, created


def open_task_board(vault: Vault, title: str) -> tuple[str, bool]:
    """A board for a task that has no PR yet. An existing one is left as it is."""
    rel = f"boards/work-task-{slugify(title)}.canvas"
    if vault.exists(rel):
        return rel, False
    write_board(vault, rel, build_task_board(rel, title))
    _add_template_steps(vault, rel)
    return rel, True


def board_for_ref(conn: sqlite3.Connection, vault: Vault, ref: str) -> str:
    """Board path for an item ref, or a board path given directly."""
    if ref.endswith(".canvas"):
        return ref if ref.startswith("boards/") else f"boards/{ref}"
    item = resolve_item(conn, ref)
    if item is None:
        raise VaultError(f"no work item {ref!r}")
    return work_board_rel(item)
