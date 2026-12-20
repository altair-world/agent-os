"""The source-adapter interface.

A source adapter turns one external system (GitHub today; Orca, Claude Code
sessions or Linear later) into work-item snapshots, and owns the meaning of a
change for that system. The collector is generic: it stores snapshots, asks the
adapter what changed, and records the resulting events.

Status vocabulary shared by every adapter (one per work item):

- ``failed``    something broke (for a PR: CI failing on the owner's PR)
- ``needs_you`` the owner must act (review requested, conflict, changes requested)
- ``running``   work in progress (for a PR: checks still running)
- ``waiting``   nothing for the owner to do right now
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

STATUSES = ("failed", "needs_you", "running", "waiting")


class SourceError(RuntimeError):
    """A source could not be read (network, auth, CLI missing)."""


@dataclass(frozen=True)
class WorkItemSnapshot:
    source_id: str
    external_id: str
    kind: str
    title: str
    status: str
    url: str = ""
    project: str = ""
    author: str = ""
    roles: tuple[str, ...] = ()
    state: str = "open"
    status_reason: str = ""
    ci_state: str | None = None
    external_updated_at: str | None = None
    # True when the item was first seen in a source's baseline collection.
    baseline: bool = False
    # Source-specific fields (checks, head commit, review state ...).
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"unknown status {self.status!r}")

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["roles"] = list(self.roles)
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> WorkItemSnapshot:
        data = dict(data)
        data["roles"] = tuple(data.get("roles", ()))
        return cls(**data)


@dataclass(frozen=True)
class EventDraft:
    """A change worth recording. ``dedupe_key`` makes an event happen once."""

    kind: str
    summary: str
    needs_judgment: bool = False
    dedupe_key: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class CollectResult:
    items: list[WorkItemSnapshot]
    # False when the listing was truncated or partly failed. The collector then
    # leaves items it did not see alone instead of marking them gone.
    complete: bool = True
    warnings: list[str] = field(default_factory=list)


class SourceAdapter(Protocol):
    id: str
    kind: str

    def collect(self) -> CollectResult:
        """Return the current snapshot of every watched item."""
        ...

    def diff(self, old: WorkItemSnapshot | None, new: WorkItemSnapshot) -> list[EventDraft]:
        """Events implied by moving from ``old`` (None if first seen) to ``new``."""
        ...

    def state_key(self, snap: WorkItemSnapshot) -> dict[str, Any]:
        """The fields whose change counts as a state change (no timestamps)."""
        ...


def reconcile(
    adapter: SourceAdapter, old: WorkItemSnapshot | None, new: WorkItemSnapshot
) -> WorkItemSnapshot:
    """Let an adapter fold stored state into a fresh snapshot (optional hook).

    An adapter may define ``reconcile(old, new)`` to carry facts the source
    reports only intermittently; the default keeps ``new`` as is.
    """
    hook = getattr(adapter, "reconcile", None)
    return hook(old, new) if hook else new
