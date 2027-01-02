"""Read bots and Items through the ``orca`` CLI, and start automations.

Starting an automation is the only thing agent-os does in Orca.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

Runner = Callable[[list[str]], dict[str, Any]]
PAGE = 100


class OrcaError(RuntimeError):
    """Orca did not answer or refused (app closed, CLI missing, item gone)."""


def cli_runner(command: str = "orca", timeout: int = 60) -> Runner:
    """Runs ``<command> <args> --json`` and returns the reply's ``result``."""
    base = shlex.split(command)

    def run(args: list[str]) -> dict[str, Any]:
        what = " ".join(["orca", *args[:3]])
        try:
            proc = subprocess.run(
                [*base, *args, "--json"], capture_output=True, text=True, timeout=timeout
            )
        except FileNotFoundError as exc:
            raise OrcaError(f"{base[0]} not found; set [orca] command in config.toml") from exc
        except subprocess.TimeoutExpired as exc:
            raise OrcaError(f"{what} timed out after {timeout}s") from exc
        try:
            reply = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            detail = (proc.stderr or proc.stdout).strip()[:300] or f"exit {proc.returncode}"
            raise OrcaError(f"{what}: {detail}") from exc
        if not reply.get("ok"):
            raise OrcaError(f"{what}: {(reply.get('error') or {}).get('message', 'failed')}")
        return reply["result"]

    return run


def bots(run: Runner) -> list[dict[str, Any]]:
    """The bots on this computer. Orca also lists those of paired servers, without their Items."""
    return [b for b in run(["bot", "list"])["bots"] if not b.get("server")]


def items(run: Runner, bot_id: str) -> Iterator[dict[str, Any]]:
    """Every Item of one bot, closed ones included."""
    args = ["bot", "item", "list", "--bot", bot_id, "--all", "--limit", str(PAGE)]
    cursor = None
    while True:
        page = run([*args, *(["--cursor", cursor] if cursor else [])])
        yield from page["items"]
        cursor = page.get("nextCursor")
        if not cursor:
            return


def show(run: Runner, number: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One Item and all of its activity, oldest first."""
    events: list[dict[str, Any]] = []
    cursor = None
    while True:
        page = run(["bot", "item", "show", str(number), *(["--after", cursor] if cursor else [])])
        events += page["events"]
        cursor = page.get("nextCursor")
        if not cursor:
            return page["item"], events


@dataclass(frozen=True)
class AutomationRun:
    started: datetime
    ended: bool
    chat: str | None  # the Orca session it runs in


def automation_runs(run: Runner, automation: str) -> list[AutomationRun]:
    """The latest runs, newest first, also those started by hand."""
    found = run(["automations", "runs", "--id", automation, "--limit", str(PAGE)])["runs"]
    return [
        AutomationRun(
            started=datetime.fromtimestamp(r["createdAt"] / 1000, UTC),
            ended=r["status"] in ("completed", "dispatch_failed")
            or r["status"].startswith("skipped"),
            chat=r.get("chatSessionId"),
        )
        for r in found
    ]


def is_blocked(run: Runner, session: str) -> bool:
    """Does this agent wait for the owner, for example to approve a command?"""
    try:
        places = run(["agent", "show", session])["places"]
    except OrcaError:  # Orca no longer knows it
        return False
    return any(p.get("state") == "blocked" for p in places)


def run_automation(run: Runner, automation: str) -> None:
    run(["automations", "run", automation])
