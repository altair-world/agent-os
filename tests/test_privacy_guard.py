from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_os import privacy_guard as pg

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "path",
    [
        "agent-os.db",
        "data/agent-os.sqlite3",
        ".agent-os/config.toml",
        "config.toml",
        "webhooks.json",
        "logs/watch.log",
        "boards/work-acme.canvas",
        "decisions.jsonl",
        "evidence/dashboard.png",
        ".env",
    ],
)
def test_forbidden_paths(path):
    assert pg.check_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/agent_os/config.example.toml",
        "src/agent_os/logs.py",
        "tests/fixtures/board.canvas",
        "tests/fixtures/decisions.jsonl",
        "README.md",
        ".env.example",
    ],
)
def test_allowed_paths(path):
    assert pg.check_path(path) == []


def test_content_checks():
    home = "/" + "Users/alice/projects"
    assert pg.check_content("x.md", f"vault at {home}/notes")
    assert pg.check_content("x.md", "path /" + "Users/you/notes is a placeholder") == []
    token = "gh" + "p_" + "a" * 36
    assert pg.check_content("x.py", f"TOKEN = '{token}'")
    assert pg.check_content("x.md", "use ~/.agent-os") == []


def test_windows_and_bare_home_paths():
    assert pg.check_content("x.md", "set AGENT_OS_HOME=/" + "Users/alice")
    assert pg.check_content("x.md", 'home = "/' + 'home/alice"')
    assert pg.check_content("x.md", "C:" + "\\Users\\alice\\vault")
    assert pg.check_content("x.md", "see https://example.com/home/page") == []


def test_renamed_sqlite_database_is_refused(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "snapshot.bak").write_bytes(b"SQLite format 3\0" + b"\0" * 100)
    subprocess.run(["git", "add", "snapshot.bak"], cwd=repo, check=True)
    monkeypatch.chdir(repo)
    assert pg.main(["--staged"]) == 1


def test_repository_is_clean():
    """Every tracked and staged file in this repo passes the guard."""
    tracked = pg.tracked_files()
    assert tracked, "run from a git checkout"
    violations = pg.scan(tracked, staged=False) + pg.scan(pg.staged_files(), staged=True)
    assert violations == []


def test_staged_db_is_refused(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)  # noqa: E731
    run("init", "-q")
    (repo / "agent-os.db").write_bytes(b"SQLite format 3\0")
    (repo / "notes.md").write_text("fine\n")
    run("add", "-f", "agent-os.db", "notes.md")
    monkeypatch.chdir(repo)
    assert pg.main(["--staged"]) == 1
    run("rm", "-q", "--cached", "agent-os.db")
    assert pg.main(["--staged"]) == 0


def test_gitignore_covers_runtime_data():
    ignored = subprocess.run(
        [
            "git",
            "check-ignore",
            "--no-index",
            "agent-os.db",
            ".agent-os/x",
            "config.toml",
            "logs/a.log",
        ],
        cwd=REPO,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert len(ignored) == 4


def test_install_hooks_never_writes_through_global_hooks_path(tmp_path):
    """A global core.hooksPath full of symlinks to one dispatcher must stay untouched."""
    repo = tmp_path / "repo"
    repo.mkdir()
    global_hooks = tmp_path / "global-hooks"
    global_hooks.mkdir()
    dispatch = global_hooks / "dispatch"
    dispatch.write_text("#!/bin/sh\necho dispatcher\n")
    (global_hooks / "pre-commit").symlink_to("dispatch")

    def git(*a):
        return subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True, text=True)

    git("init", "-q")
    git("config", "core.hooksPath", str(global_hooks))
    (repo / "scripts").mkdir()
    for name in ("install-hooks.sh", "pre-commit"):
        (repo / "scripts" / name).write_bytes((REPO / "scripts" / name).read_bytes())
        (repo / "scripts" / name).chmod(0o755)
    subprocess.run(
        [str(repo / "scripts" / "install-hooks.sh")], cwd=repo, check=True, capture_output=True
    )
    assert dispatch.read_text() == "#!/bin/sh\necho dispatcher\n"
    installed = repo / ".git" / "hooks" / "pre-commit"
    assert "agent_os.privacy_guard" in installed.read_text()


def test_cards_and_reviews_from_the_vault_are_refused():
    from agent_os.boards.generate import card_text

    review = "---\nsource: agent-os shadow review\ncaptured: 2026-12-19\ntags: [agent-os, review]\n"
    for text in (review, card_text("T", "body", [], [], "x")):
        assert [v.reason for v in pg.check_content("notes/x.md", text)] == [
            "card or review from the vault"
        ]
