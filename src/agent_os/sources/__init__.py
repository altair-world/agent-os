"""Source adapters and their registry.

To add a source, implement ``SourceAdapter`` (see ``base.py``), add a factory
to ``FACTORIES`` and a config section that turns it on.
"""

from __future__ import annotations

from collections.abc import Callable

from agent_os.config import Config
from agent_os.sources.base import (
    CollectResult,
    EventDraft,
    SourceAdapter,
    SourceError,
    WorkItemSnapshot,
)
from agent_os.sources.github import GitHubSource

__all__ = [
    "CollectResult",
    "EventDraft",
    "SourceAdapter",
    "SourceError",
    "WorkItemSnapshot",
    "build_adapters",
]


def _github(cfg: Config) -> SourceAdapter | None:
    return GitHubSource(cfg.github) if cfg.github.enabled else None


FACTORIES: dict[str, Callable[[Config], SourceAdapter | None]] = {
    "github": _github,
}


def build_adapters(cfg: Config) -> list[SourceAdapter]:
    adapters = []
    for factory in FACTORIES.values():
        adapter = factory(cfg)
        if adapter is not None:
            adapters.append(adapter)
    return adapters
