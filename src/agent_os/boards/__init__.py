"""Whiteboards (JSON Canvas) and cards in the Obsidian vault.

Entry points used by the CLI, the dashboard and the watcher.
"""

from __future__ import annotations

import logging
import sqlite3

from agent_os.boards.distill import accepted_template_steps
from agent_os.boards.generate import (
    add_note,
    decision_board_rel,
    sync_all,
    sync_brief,
    sync_item,
    work_board_rel,
)
from agent_os.boards.vault import Vault, VaultError
from agent_os.config import Config

log = logging.getLogger("agent_os.boards")

__all__ = [
    "Vault",
    "VaultError",
    "board_for_ref",
    "decision_board_rel",
    "get_vault",
    "open_board",
    "resolve_item",
    "sync_all",
    "sync_brief_quietly",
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


def open_board(conn: sqlite3.Connection, vault: Vault, item: sqlite3.Row) -> tuple[str, bool]:
    """Create or refresh an item's board. A new board starts from the accepted template."""
    rel = work_board_rel(item)
    created = not vault.exists(rel)
    sync_item(conn, vault, item)
    if created:
        for lane, steps in accepted_template_steps(vault).items():
            for step in steps:
                add_note(vault, rel, lane, f"[] {step}")
    return rel, created


def board_for_ref(conn: sqlite3.Connection, vault: Vault, ref: str) -> str:
    """Board path for an item ref, or a board path given directly."""
    if ref.endswith(".canvas"):
        return ref if ref.startswith("boards/") else f"boards/{ref}"
    item = resolve_item(conn, ref)
    if item is None:
        raise VaultError(f"no work item {ref!r}")
    return work_board_rel(item)


def sync_brief_quietly(cfg: Config, conn: sqlite3.Connection, brief_id: int) -> None:
    """Refresh a decision board after a decision; never fails the caller."""
    vault = get_vault(cfg)
    if vault is None:
        return
    try:
        row = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
        if row is not None:
            sync_brief(conn, vault, row)
            if row["work_item_id"]:
                item = conn.execute(
                    "SELECT * FROM work_items WHERE id = ?", (row["work_item_id"],)
                ).fetchone()
                if item is not None:
                    sync_item(conn, vault, item)
    except Exception:  # boards are a view; a vault problem must not block a decision
        log.exception("could not refresh boards for brief %s", brief_id)
