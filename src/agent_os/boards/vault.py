"""Writes into the Obsidian vault, confined to ``<vault>/agent-os/``.

agent-os may write only inside that folder, so every path goes through
``Vault.path``, which rejects absolute paths, ``..`` and symlinks that lead out.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

from agent_os.boards.canvas import read_canvas, write_json_atomic

FOLDER = "agent-os"


class VaultError(ValueError):
    pass


class Vault:
    def __init__(self, root: Path) -> None:
        root = root.expanduser()
        if not root.is_dir():
            raise VaultError(f"vault {root} does not exist; set [vault] path in config.toml")
        self.root = root.resolve()
        self.base = self.root / FOLDER

    @property
    def name(self) -> str:
        return self.root.name

    def path(self, rel: str) -> Path:
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts or not rel:
            raise VaultError(f"refusing path {rel!r}: must be relative, inside {FOLDER}/")
        target = self.base / rel_path
        resolved = target.resolve()
        base = self.base.resolve() if self.base.exists() else self.base
        if resolved != base and base not in resolved.parents:
            raise VaultError(f"refusing path {rel!r}: resolves outside {FOLDER}/")
        return target

    def vault_rel(self, rel: str) -> str:
        """Path from the vault root, as JSON Canvas file nodes and wikilinks expect."""
        self.path(rel)
        return f"{FOLDER}/{Path(rel).as_posix()}"

    def obsidian_url(self, rel: str) -> str:
        return (
            f"obsidian://open?vault={quote(self.name, safe='')}"
            f"&file={quote(self.vault_rel(rel), safe='')}"
        )

    def exists(self, rel: str) -> bool:
        return self.path(rel).exists()

    def read_text(self, rel: str) -> str | None:
        p = self.path(rel)
        return p.read_text(encoding="utf-8") if p.exists() else None

    def write_text(self, rel: str, text: str) -> Path:
        p = self.path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".tmp-", suffix=p.suffix)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return p

    def read_canvas(self, rel: str) -> dict[str, Any] | None:
        return read_canvas(self.path(rel))

    def write_canvas(self, rel: str, data: dict[str, Any]) -> Path:
        p = self.path(rel)
        write_json_atomic(p, data)
        return p

    def list(self, sub: str, pattern: str) -> list[str]:
        d = self.path(sub)
        if not d.is_dir():
            return []
        return sorted(f"{sub}/{p.name}" for p in d.glob(pattern) if p.is_file())
