"""Logging to ``<home>/logs/agent-os.log`` and stderr."""

from __future__ import annotations

import logging
import sys

from agent_os.config import Config

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def setup_logging(cfg: Config, verbose: bool = False) -> None:
    cfg.ensure_dirs()
    root = logging.getLogger("agent_os")
    if root.handlers:
        return
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    file_handler = logging.FileHandler(cfg.log_dir / "agent-os.log", encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(FORMAT))
    root.addHandler(file_handler)
    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    stream.setLevel(logging.WARNING if not verbose else logging.DEBUG)
    root.addHandler(stream)
