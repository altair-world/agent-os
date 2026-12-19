"""Configuration loading.

Runtime data and config live outside the repository, in ``$AGENT_OS_HOME``
(default ``~/.agent-os``). The repository ships only ``config.example.toml``.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 8377


class ConfigError(ValueError):
    """Raised when the config file is malformed."""


def default_home() -> Path:
    return Path(os.environ.get("AGENT_OS_HOME", "~/.agent-os")).expanduser()


@dataclass
class GitHubConfig:
    enabled: bool = True
    include_authored: bool = True
    include_review_requested: bool = True
    # Empty lists mean "every repository the signed-in account can see".
    repos: list[str] = field(default_factory=list)
    orgs: list[str] = field(default_factory=list)
    max_items: int = 200
    gh_command: str = "gh"


@dataclass
class AIConfig:
    """Headless ``claude -p`` calls, using the owner's own claude login (no API keys)."""

    enabled: bool = True
    command: str = "claude"
    model: str = ""  # empty = claude's default
    timeout_sec: int = 180
    # At most this many wakes per watcher run; further briefs use the template.
    max_wakes_per_run: int = 5


@dataclass
class Config:
    home: Path
    port: int = DEFAULT_PORT
    refresh_seconds: int = 15
    timezone: str = ""
    # Obsidian vault root. agent-os writes only inside <vault>/agent-os/.
    vault: Path | None = None
    github: GitHubConfig = field(default_factory=GitHubConfig)
    ai: AIConfig = field(default_factory=AIConfig)

    @property
    def db_path(self) -> Path:
        return self.home / "agent-os.db"

    @property
    def log_dir(self) -> Path:
        return self.home / "logs"

    @property
    def config_path(self) -> Path:
        return self.home / "config.toml"

    def ensure_dirs(self) -> None:
        for path in (self.home, self.log_dir):
            path.mkdir(parents=True, exist_ok=True)
            # Decision logs and GitHub responses are private: owner-only access.
            os.chmod(path, 0o700)


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] must be a table")
    return value


def _typed(section: dict[str, Any], key: str, kind: type, default: Any, where: str) -> Any:
    if key not in section:
        return default
    value = section[key]
    if kind is list:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{where}.{key} must be a list of strings")
        return list(value)
    if kind is int and isinstance(value, bool):
        raise ConfigError(f"{where}.{key} must be an integer")
    if not isinstance(value, kind):
        raise ConfigError(f"{where}.{key} must be {kind.__name__}")
    return value


def load_config(home: Path | None = None) -> Config:
    """Load ``<home>/config.toml``; a missing file yields the defaults."""
    home = (home or default_home()).expanduser()
    cfg = Config(home=home)
    path = cfg.config_path
    if not path.exists():
        return cfg
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    apply_config(cfg, data)
    return cfg


def apply_config(cfg: Config, data: dict[str, Any]) -> Config:
    dash = _section(data, "dashboard")
    cfg.port = _typed(dash, "port", int, cfg.port, "dashboard")
    cfg.refresh_seconds = _typed(dash, "refresh_seconds", int, cfg.refresh_seconds, "dashboard")
    if "host" in dash and dash["host"] != LOOPBACK_HOST:
        raise ConfigError("dashboard.host is fixed to 127.0.0.1; remote exposure is not supported")

    general = _section(data, "general")
    cfg.timezone = _typed(general, "timezone", str, cfg.timezone, "general")
    if cfg.timezone:
        try:
            ZoneInfo(cfg.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ConfigError(f"general.timezone {cfg.timezone!r} is not an IANA zone") from exc

    vault = _section(data, "vault")
    vault_path = _typed(vault, "path", str, "", "vault")
    cfg.vault = Path(vault_path).expanduser() if vault_path else None

    gh = _section(data, "github")
    g = cfg.github
    g.enabled = _typed(gh, "enabled", bool, g.enabled, "github")
    g.include_authored = _typed(gh, "include_authored", bool, g.include_authored, "github")
    g.include_review_requested = _typed(
        gh, "include_review_requested", bool, g.include_review_requested, "github"
    )
    g.repos = _typed(gh, "repos", list, g.repos, "github")
    g.orgs = _typed(gh, "orgs", list, g.orgs, "github")
    g.max_items = _typed(gh, "max_items", int, g.max_items, "github")
    g.gh_command = _typed(gh, "gh_command", str, g.gh_command, "github")
    for repo in g.repos:
        if repo.count("/") != 1:
            raise ConfigError(f"github.repos entry {repo!r} must look like owner/name")
    ai = _section(data, "ai")
    a = cfg.ai
    a.enabled = _typed(ai, "enabled", bool, a.enabled, "ai")
    a.command = _typed(ai, "command", str, a.command, "ai")
    a.model = _typed(ai, "model", str, a.model, "ai")
    a.timeout_sec = _typed(ai, "timeout_sec", int, a.timeout_sec, "ai")
    a.max_wakes_per_run = _typed(ai, "max_wakes_per_run", int, a.max_wakes_per_run, "ai")
    if a.timeout_sec < 10 or a.max_wakes_per_run < 0:
        raise ConfigError("ai.timeout_sec must be >= 10 and ai.max_wakes_per_run >= 0")

    if not 1 <= cfg.port <= 65535:
        raise ConfigError("dashboard.port must be between 1 and 65535")
    if cfg.refresh_seconds < 2:
        raise ConfigError("dashboard.refresh_seconds must be 2 or more")
    if g.max_items < 1:
        raise ConfigError("github.max_items must be 1 or more")
    return cfg
