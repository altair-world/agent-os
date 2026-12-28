"""Refuse to commit runtime data. The repository is public.

Runs as a pre-commit hook (``scripts/pre-commit``) and in the test suite:

    python -m agent_os.privacy_guard --staged    # files in the index
    python -m agent_os.privacy_guard --tracked   # every tracked file

It flags data directories, databases, logs, real config files, canvases and
JSONL logs outside the synthetic fixtures, cards and reviews from the
vault, plus file contents that carry home directory paths or tokens.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import PurePosixPath

FORBIDDEN_DIRS = {".agent-os", "agent-os-data", "logs", "evidence"}
FORBIDDEN_NAMES = [
    "*.db",
    "*.db-journal",
    "*.db-wal",
    "*.db-shm",
    "*.sqlite",
    "*.sqlite3",
    "*.log",
    "config.toml",
    "webhooks.json",
    ".env",
    ".env.*",
]
ALLOWED_NAMES = [".env.example", "*.example.toml"]
FIXTURE_ONLY = ["*.canvas", "*.jsonl"]
FIXTURE_DIRS = ("tests/fixtures/",)

PLACEHOLDER_USERS = {"you", "me", "user", "username", "example", "runner", "name", "shared"}
HOME_PATH = re.compile(
    r"(?:(?<![\w.:-])/(?:Users|home)/|[A-Za-z]:\\\\?Users\\\\?)"  # /Users/<name>, C:\Users\<name>
    r"([A-Za-z0-9._-]+)"  # the user name
    r"(?=$|[/\\\\\s\"'`),;:])",
    re.MULTILINE,
)
SQLITE_MAGIC = b"SQLite format 3\0"
SECRETS = [
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("GitHub token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("Anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
]
# Frontmatter of the cards and reviews agent-os writes into the vault.
VAULT_NOTE = re.compile(r"\A---\nsource: .*\ncaptured: .*\ntags: \[agent-os\b")
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2", ".pdf"}


@dataclass(frozen=True)
class Violation:
    path: str
    reason: str

    def __str__(self) -> str:
        return f"{self.path}: {self.reason}"


def check_path(path: str) -> list[Violation]:
    p = PurePosixPath(path)
    out: list[Violation] = []
    bad_dirs = FORBIDDEN_DIRS.intersection(p.parts[:-1])
    if bad_dirs:
        out.append(Violation(path, f"runtime data directory {sorted(bad_dirs)[0]}/"))
    name = p.name
    allowed = any(fnmatch.fnmatch(name, pat) for pat in ALLOWED_NAMES)
    if not allowed and any(fnmatch.fnmatch(name, pat) for pat in FORBIDDEN_NAMES):
        out.append(Violation(path, "database, log or real config file"))
    if any(fnmatch.fnmatch(name, pat) for pat in FIXTURE_ONLY) and not path.startswith(
        FIXTURE_DIRS
    ):
        out.append(Violation(path, "canvas/JSONL outside tests/fixtures (personal boards or logs)"))
    return out


def check_content(path: str, text: str) -> list[Violation]:
    out: list[Violation] = []
    for match in HOME_PATH.finditer(text):
        if match.group(1).lower() not in PLACEHOLDER_USERS:
            out.append(Violation(path, f"home directory path {match.group(0)!r}; use ~ instead"))
            break
    if VAULT_NOTE.match(text):
        out.append(Violation(path, "card or review from the vault"))
    for label, pattern in SECRETS:
        if pattern.search(text):
            out.append(Violation(path, f"looks like a {label}"))
    return out


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def _read_bytes(path: str, staged: bool) -> bytes | None:
    try:
        if staged:
            return subprocess.run(
                ["git", "show", f":{path}"], capture_output=True, check=True
            ).stdout
        with open(path, "rb") as fh:
            return fh.read()
    except (OSError, subprocess.CalledProcessError):
        return None


def scan(paths: list[str], staged: bool) -> list[Violation]:
    out: list[Violation] = []
    for path in paths:
        out.extend(check_path(path))
        data = _read_bytes(path, staged)
        if data is None:
            continue
        if data.startswith(SQLITE_MAGIC):
            out.append(Violation(path, "SQLite database (whatever its name)"))
            continue
        if PurePosixPath(path).suffix.lower() in BINARY_SUFFIXES or b"\0" in data[:4096]:
            continue
        out.extend(check_content(path, data.decode("utf-8", errors="replace")))
    return out


def staged_files() -> list[str]:
    raw = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
    return [p for p in raw.split("\0") if p]


def tracked_files() -> list[str]:
    raw = _git("ls-files", "-z")
    return [p for p in raw.split("\0") if p]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--staged", action="store_true", help="check the index")
    parser.add_argument("--tracked", action="store_true", help="check every tracked file")
    args = parser.parse_args(argv)
    if not args.staged and not args.tracked:
        args.staged = args.tracked = True
    violations: list[Violation] = []
    if args.staged:
        violations += scan(staged_files(), staged=True)
    if args.tracked:
        violations += scan(tracked_files(), staged=False)
    unique = sorted(set(violations), key=str)
    for v in unique:
        print(f"privacy-guard: {v}", file=sys.stderr)
    if unique:
        print(
            "privacy-guard: refusing; runtime data stays in ~/.agent-os, outside git.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
