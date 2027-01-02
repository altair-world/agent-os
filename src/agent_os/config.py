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
class Config:
    home: Path
    timezone: str = ""
    # Obsidian vault root. agent-os writes only inside <vault>/agent-os/.
    vault: Path | None = None
    github: GitHubConfig = field(default_factory=GitHubConfig)
    orca_command: str = "orca"
    # Queue name -> id of the Orca automation that handles it.
    automations: dict[str, str] = field(default_factory=dict)
    claude_command: str = "claude"
    claude_model: str = ""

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
    if g.max_items < 1:
        raise ConfigError("github.max_items must be 1 or more")

    orca = _section(data, "orca")
    cfg.orca_command = _typed(orca, "command", str, cfg.orca_command, "orca")

    automations = _section(orca, "automations")
    for queue in automations:
        if automation := _typed(automations, queue, str, "", "orca.automations"):
            cfg.automations[queue] = automation

    review = _section(data, "review")
    cfg.claude_command = _typed(review, "claude_command", str, cfg.claude_command, "review")
    cfg.claude_model = _typed(review, "model", str, cfg.claude_model, "review")
    return cfg
