"""Waking the locally installed ``claude`` CLI in headless mode, and recording it.

Every call goes through ``Claude.ask``, which runs::

    claude -p --output-format json --tools "" --strict-mcp-config --no-session-persistence

in an empty temporary directory: no built-in tools, no MCP servers, nothing to
execute. The prompt goes in on stdin. It uses the owner's own ``claude`` login,
so no API key is stored anywhere. Every wake is written to the ``wakes`` table
with its reason and token counts, so the savings of deterministic watching can
be measured.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from agent_os.config import AIConfig
from agent_os.db import utcnow


@dataclass
class AIResult:
    ok: bool
    text: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    cost_usd: float = 0.0
    duration_ms: int = 0
    error: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens
            + self.cache_creation_tokens
        )


Runner = Callable[..., subprocess.CompletedProcess]


class Claude:
    def __init__(self, cfg: AIConfig, run: Runner = subprocess.run) -> None:
        self.cfg = cfg
        self.run = run

    def command(self) -> list[str]:
        cmd = [
            self.cfg.command,
            "-p",
            "--output-format",
            "json",
            "--tools",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
        ]
        if self.cfg.model:
            cmd += ["--model", self.cfg.model]
        return cmd

    def ask(self, prompt: str) -> AIResult:
        start = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="agent-os-ai-") as cwd:
            try:
                proc = self.run(
                    self.command(),
                    input=prompt,
                    capture_output=True,
                    text=True,
                    timeout=self.cfg.timeout_sec,
                    cwd=cwd,
                    check=False,
                )
            except FileNotFoundError:
                return AIResult(False, error=f"{self.cfg.command} not found")
            except subprocess.TimeoutExpired:
                return AIResult(
                    False,
                    error=f"timed out after {self.cfg.timeout_sec}s",
                    duration_ms=int((time.monotonic() - start) * 1000),
                )
            except OSError as exc:
                return AIResult(False, error=str(exc))
        elapsed = int((time.monotonic() - start) * 1000)
        return parse_output(proc.stdout, proc.returncode, proc.stderr, elapsed)


def parse_output(stdout: str, returncode: int, stderr: str, elapsed_ms: int) -> AIResult:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return AIResult(
            False,
            error=(stderr or stdout or f"exit {returncode}").strip()[:500],
            duration_ms=elapsed_ms,
        )
    usage = data.get("usage") or {}
    models = list((data.get("modelUsage") or {}).keys())
    result = AIResult(
        ok=not data.get("is_error") and returncode == 0,
        text=str(data.get("result") or ""),
        model=models[0] if models else "",
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
        cache_creation_tokens=int(usage.get("cache_creation_input_tokens") or 0),
        cost_usd=float(data.get("total_cost_usd") or 0.0),
        duration_ms=int(data.get("duration_ms") or elapsed_ms),
        raw={k: data.get(k) for k in ("session_id", "num_turns", "subtype")},
    )
    if not result.ok and not result.error:
        result.error = (result.text or stderr or f"exit {returncode}")[:500]
    return result


def extract_json(text: str) -> Any:
    """The first JSON object in a model reply (tolerates code fences and prose)."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    candidate = fenced.group(1) if fenced else text
    start = candidate.find("{")
    if start < 0:
        raise ValueError("no JSON object in reply")
    obj, _ = json.JSONDecoder().raw_decode(candidate[start:])
    return obj


def record_wake(
    conn: sqlite3.Connection, purpose: str, reason: str, ref: str | None, result: AIResult
) -> int:
    with conn:
        cur = conn.execute(
            """
            INSERT INTO wakes (started_at, purpose, reason, ref, ok, model, input_tokens,
                output_tokens, cache_read_tokens, cache_creation_tokens, cost_usd, duration_ms,
                error)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utcnow(),
                purpose,
                reason,
                ref,
                1 if result.ok else 0,
                result.model,
                result.input_tokens,
                result.output_tokens,
                result.cache_read_tokens,
                result.cache_creation_tokens,
                result.cost_usd,
                result.duration_ms,
                result.error or None,
            ),
        )
    return int(cur.lastrowid)


class FakeClaude:
    """Test double: returns canned replies and counts calls."""

    def __init__(
        self, replies: list[str] | Callable[[str], str] | None = None, ok: bool = True
    ) -> None:
        self.replies = replies
        self.ok = ok
        self.prompts: list[str] = []

    def ask(self, prompt: str) -> AIResult:
        self.prompts.append(prompt)
        if callable(self.replies):
            text = self.replies(prompt)
        elif self.replies:
            text = self.replies[min(len(self.prompts), len(self.replies)) - 1]
        else:
            text = ""
        return AIResult(
            self.ok,
            text=text,
            model="fake",
            input_tokens=100,
            output_tokens=50,
            error="" if self.ok else "fake failure",
        )
