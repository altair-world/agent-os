from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agent_os import boards, decisions
from agent_os.boards import generate
from agent_os.boards.canvas import GEN_PREFIX, Canvas, is_generated, merge_generated, validate
from agent_os.boards.distill import ACCEPTED_TEMPLATE, distill, normalize_step
from agent_os.boards.vault import Vault, VaultError
from agent_os.collect import collect_source
from agent_os.config import GitHubConfig
from agent_os.demo import FakeGh, fake_orca
from agent_os.sources.github import GitHubSource

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def vault(tmp_path, cfg):
    root = tmp_path / "vault"
    root.mkdir()
    (root / "notes.md").write_text("owner's note\n")
    cfg.vault = root
    return Vault(root)


@pytest.fixture
def seeded(conn):
    collect_source(conn, GitHubSource(GitHubConfig(), runner=FakeGh("base")))
    decisions.export(conn, fake_orca)
    return conn


def item(conn, ext):
    return conn.execute("SELECT * FROM work_items WHERE external_id = ?", (ext,)).fetchone()


def snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


# --- JSON Canvas validation ------------------------------------------------


def test_fixture_board_is_valid():
    data = json.loads((FIXTURES / "board.canvas").read_text())
    assert validate(data) == []


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d["nodes"][0].pop("id"), "id must be"),
        (lambda d: d["nodes"][0].update(type="image"), "type must be"),
        (lambda d: d["nodes"][0].update(x=1.5), "x must be an integer"),
        (lambda d: d["nodes"][0].update(color="7"), "color"),
        (lambda d: d["nodes"].append(dict(d["nodes"][1])), "not unique"),
        (lambda d: d["edges"][0].update(toNode="missing"), "toNode must reference"),
        (lambda d: d["edges"][0].update(fromSide="middle"), "fromSide"),
        (lambda d: d["edges"][0].update(toEnd="dot"), "toEnd"),
        (lambda d: d["nodes"][1].pop("text"), "text is required"),
        (
            lambda d: d["nodes"].append(
                {
                    "id": "f1",
                    "type": "file",
                    "x": 0,
                    "y": 0,
                    "width": 1,
                    "height": 1,
                    "file": "a.md",
                    "subpath": "h",
                }
            ),
            "subpath must start with #",
        ),
        (lambda d: d["nodes"][0].update(backgroundStyle="tile"), "backgroundStyle"),
    ],
)
def test_validator_catches_spec_violations(mutate, message):
    data = json.loads((FIXTURES / "board.canvas").read_text())
    mutate(data)
    assert any(message in e for e in validate(data)), validate(data)


def test_groups_come_first_for_z_order():
    c = Canvas()
    c.text("t1", 0, 0, 10, 10, "x")
    c.group("g1", 0, 0, 100, 100, "lane")
    assert [n["id"] for n in c.to_json()["nodes"]] == ["g1", "t1"]


# --- vault confinement -----------------------------------------------------


@pytest.mark.parametrize("rel", ["../notes.md", "/etc/passwd", "boards/../../notes.md", ""])
def test_vault_refuses_paths_outside_agent_os(vault, rel):
    with pytest.raises(VaultError):
        vault.path(rel)


def test_vault_refuses_symlink_escape(vault, tmp_path):
    (vault.root / "agent-os").mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    os.symlink(outside, vault.root / "agent-os" / "boards")
    with pytest.raises(VaultError, match="outside"):
        vault.write_text("boards/x.canvas", "{}")
    assert list(outside.iterdir()) == []


def test_missing_vault_is_an_error(tmp_path):
    with pytest.raises(VaultError, match="does not exist"):
        Vault(tmp_path / "nope")


def test_obsidian_url(vault):
    url = vault.obsidian_url("boards/work-github-acme-api-57.canvas")
    assert url == (
        "obsidian://open?vault=vault&file=agent-os%2Fboards%2Fwork-github-acme-api-57.canvas"
    )


# --- generation ------------------------------------------------------------


def test_sync_writes_valid_boards_only_inside_agent_os(seeded, vault):
    before = snapshot(vault.root)
    written = generate.sync_all(seeded, vault)
    after = snapshot(vault.root)
    changed = {k for k in after if before.get(k) != after[k]}
    assert changed and all(k.startswith("agent-os/") for k in changed)
    assert after["notes.md"] == before["notes.md"]
    assert len([w for w in written if "/work-" in w]) == 7
    assert len([w for w in written if "/decision-" in w]) == 4
    for rel in written:
        assert validate(vault.read_canvas(rel)) == [], rel


def test_work_board_content(seeded, vault):
    rel = generate.sync_item(seeded, vault, item(seeded, "acme/widgets#101"))
    data = vault.read_canvas(rel)
    texts = [n.get("text", "") for n in data["nodes"]]
    labels = [n.get("label") for n in data["nodes"] if n["type"] == "group"]
    assert labels == generate.WORK_LANES
    assert any(t.startswith("# acme/widgets#101: Add retry") for t in texts)
    assert any("unit-tests: failure" in t for t in texts)
    assert any(n["type"] == "link" for n in data["nodes"])


def test_decision_board_marks_recommendation_and_choice(seeded, vault):
    generate.sync_all(seeded, vault)
    data = vault.read_canvas("boards/decision-item-21-e2102.canvas")
    assert validate(data) == []
    by_text = {n.get("text", "").split("\n")[0]: n for n in data["nodes"]}
    assert by_text["### Rename it first"]["color"] == "5"  # recommended
    assert by_text["### Keep it"]["color"] == "4"  # chosen
    assert "Keep it" in by_text["## Owner's answer"]["text"]
    card = vault.read_text("cards/decision-item-21-e2102.md")
    assert "- answer: Keep it" in card and "- recommended: Rename it first" in card
    assert "[[decision-item-21-e2102.canvas]]" in card
    links = next(n for n in data["nodes"] if n.get("text", "").startswith("**Links:**"))
    assert "[[work-github-acme-api-60.canvas|work board acme/api#60]]" in links["text"]
    assert "[[decision-item-21-e2102]]" in links["text"]


def test_open_question_has_a_board_but_no_card(seeded, vault):
    generate.sync_all(seeded, vault)
    texts = [
        n.get("text", "")
        for n in vault.read_canvas("boards/decision-item-23-e2302.canvas")["nodes"]
    ]
    assert any("Status: **open**" in t for t in texts)
    assert len(vault.list("cards", "decision-*.md")) == 3
    # Linked by URL rather than by PR reference, and still on the PR's board.
    work = vault.read_canvas("boards/work-github-acme-widgets-99.canvas")
    assert any("[[decision-item-23-e2302.canvas" in n.get("text", "") for n in work["nodes"])


def test_regeneration_keeps_hand_made_nodes(seeded, vault):
    rel = generate.sync_item(seeded, vault, item(seeded, "acme/api#57"))
    node = generate.add_note(vault, rel, "plan", "Read the diff\nfocus on rate limits")
    data = vault.read_canvas(rel)
    data["nodes"].append(
        {
            "id": "deadbeefdeadbeef",
            "type": "text",
            "x": 5000,
            "y": 0,
            "width": 200,
            "height": 80,
            "text": "owner's sticky",
        }
    )
    vault.write_canvas(rel, data)
    generate.sync_item(seeded, vault, item(seeded, "acme/api#57"))
    after = vault.read_canvas(rel)
    ids = {n["id"] for n in after["nodes"]}
    assert {node, "deadbeefdeadbeef"} <= ids
    assert validate(after) == []
    # The note sits inside the Plan lane's group.
    plan = next(n for n in after["nodes"] if n.get("label") == "Plan")
    note = next(n for n in after["nodes"] if n["id"] == node)
    assert plan["y"] <= note["y"] and note["y"] + note["height"] <= plan["y"] + plan["height"]


def test_notes_chain_within_a_lane(seeded, vault):
    rel = generate.sync_item(seeded, vault, item(seeded, "acme/api#57"))
    a = generate.add_note(vault, rel, "progress", "Started")
    b = generate.add_note(vault, rel, "progress", "Halfway")
    data = vault.read_canvas(rel)
    assert any(e["fromNode"] == a and e["toNode"] == b for e in data["edges"])
    assert not is_generated(a) and not a.startswith(GEN_PREFIX)
    with pytest.raises(ValueError, match="lane must be"):
        generate.add_note(vault, rel, "timeline", "nope")


def test_merge_drops_edges_to_removed_nodes():
    existing = {
        "nodes": [
            {"id": "hand1", "type": "text", "x": 0, "y": 0, "width": 1, "height": 1, "text": "x"}
        ],
        "edges": [{"id": "e-hand", "fromNode": "hand1", "toNode": GEN_PREFIX + "gone"}],
    }
    merged = merge_generated(existing, Canvas())
    assert merged["edges"] == [] and validate(merged) == []


def test_card_links_from_board(seeded, vault):
    rel = generate.work_board_rel(item(seeded, "acme/widgets#101"))
    generate.write_card(
        vault, "unit-tests flake: webhook timeout", "Re-run once first.", [rel], tags=["ci"]
    )
    generate.sync_item(seeded, vault, item(seeded, "acme/widgets#101"))
    data = vault.read_canvas(rel)
    files = [n["file"] for n in data["nodes"] if n["type"] == "file"]
    assert files == ["agent-os/cards/unit-tests-flake-webhook-timeout.md"]
    text = vault.read_text("cards/unit-tests-flake-webhook-timeout.md")
    assert "tags: [agent-os, card, ci]" in text
    assert "[[work-github-acme-widgets-101.canvas]]" in text


# --- distillation ----------------------------------------------------------


def test_normalize_step():
    assert (
        normalize_step("Reproduce the failure in #101 (sha 1a2b3c4d)\nmore")
        == "reproduce the failure in sha"
    )
    assert normalize_step("**Read** the `CI` log") == "read the log"


def _boards_with_common_steps(conn, vault):
    rels = []
    for ext in ("acme/widgets#101", "acme/widgets#102", "acme/api#60", "acme/docs#12"):
        rel = generate.sync_item(conn, vault, item(conn, ext))
        generate.add_note(vault, rel, "plan", f"Reproduce the failure #{ext.split('#')[1]}")
        generate.add_note(vault, rel, "plan", "Read the CI log")
        generate.add_note(vault, rel, "plan", f"One-off step for {ext} only")
        rels.append(rel)
    return rels


def test_distill_proposes_but_never_applies(seeded, vault):
    _boards_with_common_steps(seeded, vault)
    before = {r: vault.read_canvas(r) for r in vault.list("boards", "*.canvas")}
    result = distill(vault, min_support=3, today="2026-12-19")
    assert result["files"] == [
        "templates/proposals/2026-12-19-work.canvas",
        "templates/proposals/2026-12-19-work.md",
    ]
    proposal = vault.read_canvas(result["files"][0])
    assert validate(proposal) == []
    steps = [n["text"].split("\n")[0] for n in proposal["nodes"] if n["type"] == "text"]
    assert "reproduce the failure" in steps and "read the ci log" in steps
    assert "item new" not in steps
    assert not any("one-off" in s for s in steps)
    note = vault.read_text(result["files"][1])
    assert "It is not applied" in note and "seen on 4 boards" in note
    # Nothing else changed, and no template is active.
    assert {r: vault.read_canvas(r) for r in vault.list("boards", "*.canvas")} == before
    assert not vault.exists(ACCEPTED_TEMPLATE)


def test_new_board_uses_template_only_after_owner_adopts_it(seeded, vault):
    _boards_with_common_steps(seeded, vault)
    files = distill(vault, min_support=3, today="2026-12-19")["files"]
    rel, created = boards.open_board(seeded, vault, item(seeded, "acme/api#57"))
    assert created
    texts = [n.get("text", "") for n in vault.read_canvas(rel)["nodes"]]
    assert not any(t.startswith("[] ") for t in texts)
    # The owner adopts the proposal by moving it into place.
    vault.write_canvas(ACCEPTED_TEMPLATE, vault.read_canvas(files[0]))
    vault.path(rel).unlink()
    rel, created = boards.open_board(seeded, vault, item(seeded, "acme/api#57"))
    texts = [n.get("text", "") for n in vault.read_canvas(rel)["nodes"]]
    assert "[] read the ci log" in texts
    assert validate(vault.read_canvas(rel)) == []


def test_task_board_before_there_is_a_pr(vault):
    rel, created = boards.open_task_board(vault, "Retry webhook deliveries")
    assert created and rel == "boards/work-task-retry-webhook-deliveries.canvas"
    note = generate.add_note(vault, rel, "plan", "Read the sender")
    assert boards.open_task_board(vault, "Retry webhook deliveries") == (rel, False)
    data = vault.read_canvas(rel)
    assert validate(data) == [] and note in {n["id"] for n in data["nodes"]}
    lanes = [n["label"] for n in data["nodes"] if n["type"] == "group"]
    assert lanes == ["Plan", "Reasoning", "Progress"]


def test_distill_with_too_few_boards_writes_nothing(seeded, vault):
    generate.sync_item(seeded, vault, item(seeded, "acme/api#57"))
    assert distill(vault, min_support=3)["files"] == []
    assert not vault.path("templates").exists()


# --- CLI -----------------------------------------------------


def test_cli_board_commands(tmp_path, capsys, monkeypatch):
    from agent_os import cli

    home = tmp_path / "home"
    root = tmp_path / "vault"
    root.mkdir()
    home.mkdir()
    (home / "config.toml").write_text(f'[vault]\npath = "{root}"\n')
    assert cli.main(["--home", str(home), "demo"]) == 0
    capsys.readouterr()
    assert cli.main(["--home", str(home), "board", "open", "acme/api#57"]) == 0
    out = capsys.readouterr().out
    assert "created" in out and "obsidian://open?vault=vault&file=agent-os%2Fboards" in out
    assert (
        cli.main(
            [
                "--home",
                str(home),
                "board",
                "note",
                "acme/api#57",
                "--lane",
                "plan",
                "--text",
                "Read the diff",
            ]
        )
        == 0
    )
    assert (
        cli.main(
            [
                "--home",
                str(home),
                "card",
                "--title",
                "Rate limits live in nginx",
                "--body",
                "Not in the app.",
                "--board",
                "acme/api#57",
            ]
        )
        == 0
    )
    assert cli.main(["--home", str(home), "board", "sync"]) == 0
    capsys.readouterr()
    board = root / "agent-os/boards/work-github-acme-api-57.canvas"
    assert cli.main(["--home", str(home), "board", "validate", str(board)]) == 0
    assert "valid JSON Canvas 1.0" in capsys.readouterr().out
    assert sorted(p.name for p in root.iterdir()) == ["agent-os"]


def test_cli_board_without_vault(tmp_path, capsys):
    from agent_os import cli

    assert cli.main(["--home", str(tmp_path / "h"), "board", "sync"]) == 2
    assert "set [vault] path" in capsys.readouterr().err


def test_tests_run_with_a_fake_home():
    """conftest points HOME at a temp dir, so no default path can reach the real vault."""
    assert "fake-user-home" in str(Path.home())
