from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

import pytest

from agent_os.ai import AIResult, Claude, FakeClaude, extract_json, parse_output
from agent_os.config import AIConfig, GitHubConfig
from agent_os.decisions import service
from agent_os.demo import FakeGh, scenario
from agent_os.sources.github import GitHubSource
from agent_os.watch import key_kind, run_watch, savings

REPO = Path(__file__).resolve().parents[1]


class Scripted(GitHubSource):
    """GitHub source whose authored/reviewer nodes change between runs."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.current = None
        super().__init__(GitHubConfig(), runner=self._run)

    def collect(self):
        self.current = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        return super().collect()

    def _run(self, args):
        q = next(a for a in args if a.startswith("q="))
        authored, reviewer = self.current
        nodes = reviewer if "review-requested" in q else authored
        return json.dumps(
            {
                "data": {
                    "search": {
                        "issueCount": len(nodes),
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": nodes,
                    }
                }
            }
        )


def node(i=0, **over):
    n = json.loads(json.dumps(scenario("base")["author"][i]))
    n.update(over)
    return n


def failing(sha="aaa"):
    n = node(0)
    n["commits"]["nodes"][0]["commit"]["oid"] = sha
    return n


def passing(sha="aaa"):
    n = failing(sha)
    rollup = n["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
    rollup["state"] = "SUCCESS"
    for c in rollup["contexts"]["nodes"]:
        c["conclusion"] = "SUCCESS"
    return n


def good_draft(prompt):
    return json.dumps(
        {
            "title": "CI failing on acme/widgets#101: unit-tests",
            "bottom_line": "unit-tests broke on the retry change; pick who fixes it today.",
            "situation": "Only unit-tests fails; lint passes.",
            "options": [
                {"key": "A", "label": "Agent fixes it", "consequences": "Fast; agent time."},
                {"key": "B", "label": "Re-run", "consequences": "Cheap if flaky."},
                {"key": "C", "label": "I fix it", "consequences": "Your time."},
                {"key": "D", "label": "Leave it", "consequences": "Stays red."},
            ],
            "recommendation": "A",
            "recommendation_why": "A fresh failure is usually real.",
            "risk_level": "low",
            "reversibility": "reversible",
            "risk_notes": "A new commit can be reverted.",
            # Fields the AI must not control:
            "deadline": "2000-01-01T00:00:00+00:00",
            "dedupe_key": "hijacked",
        }
    )


def test_unchanged_state_costs_zero_ai_calls(conn, cfg, caplog):
    src = GitHubSource(GitHubConfig(), runner=FakeGh("base"))
    ai = FakeClaude(good_draft)
    run_watch(conn, cfg, [src], ai)  # baseline: nothing needs judgment
    caplog.set_level(logging.INFO, logger="agent_os.watch")
    s = run_watch(conn, cfg, [src], ai)
    assert s.ok and s.changed == 0 and s.ai_calls == 0 and ai.prompts == []
    assert s.line() == "watch github: no state change; ai_calls=0"
    assert "watch github: no state change; ai_calls=0" in caplog.text
    last = conn.execute(
        "SELECT ai_calls, status, summary FROM watch_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert tuple(last) == (0, "ok", s.line())
    assert conn.execute("SELECT COUNT(*) FROM wakes").fetchone()[0] == 0


def test_change_files_briefs_and_wakes_ai_once_per_event(conn, cfg):
    ai = FakeClaude(good_draft)
    run_watch(conn, cfg, [GitHubSource(GitHubConfig(), runner=FakeGh("base"))], ai)
    s = run_watch(conn, cfg, [GitHubSource(GitHubConfig(), runner=FakeGh("changed"))], ai)
    assert s.judgment_events == 2 and len(s.briefs_filed) == 2
    assert s.ai_calls == 2 and len(ai.prompts) == 2 and s.tokens == 300
    wakes = conn.execute("SELECT purpose, reason, ok, input_tokens FROM wakes").fetchall()
    assert [w["purpose"] for w in wakes] == ["draft_brief", "draft_brief"]
    assert all(w["input_tokens"] == 100 for w in wakes)
    reasons = " ".join(w["reason"] for w in wakes)
    assert "ci_failed" in reasons and "review_requested" in reasons


def test_ai_cannot_change_dedupe_deadline_or_default(conn, cfg):
    src = Scripted([([], []), ([failing()], [])])
    run_watch(conn, cfg, [src], FakeClaude(good_draft))
    s = run_watch(conn, cfg, [src], FakeClaude(good_draft))
    row = service.get(conn, s.briefs_filed[0])
    assert row["bottom_line"].startswith("unit-tests broke")  # AI wording kept
    assert row["dedupe_key"].startswith("github:acme/widgets#101:ci_failed:")
    assert row["deadline"] > "2026-01-01" and row["default_option"] == "D"
    assert row["source"] == "watcher" and row["status"] == "open"


def test_bad_ai_reply_falls_back_to_template(conn, cfg):
    src = Scripted([([], []), ([failing()], [])])
    run_watch(conn, cfg, [src], None)
    s = run_watch(conn, cfg, [src], FakeClaude(["I think you should fix it."]))
    row = service.get(conn, s.briefs_filed[0])
    assert row["title"] == "CI failing on acme/widgets#101"  # template
    wake = conn.execute("SELECT ok, error FROM wakes").fetchone()
    assert wake["ok"] == 1 and "used template" in wake["error"]


def test_ai_off_uses_templates_and_records_no_wakes(conn, cfg):
    src = Scripted([([], []), ([failing()], [])])
    run_watch(conn, cfg, [src], None)
    s = run_watch(conn, cfg, [src], None)
    assert len(s.briefs_filed) == 1 and s.ai_calls == 0
    assert conn.execute("SELECT COUNT(*) FROM wakes").fetchone()[0] == 0


def test_wake_budget_per_run(conn, cfg):
    cfg.ai.max_wakes_per_run = 1
    ai = FakeClaude(good_draft)
    run_watch(conn, cfg, [GitHubSource(GitHubConfig(), runner=FakeGh("base"))], ai)
    s = run_watch(conn, cfg, [GitHubSource(GitHubConfig(), runner=FakeGh("changed"))], ai)
    assert len(s.briefs_filed) == 2 and s.ai_calls == 1


def test_same_event_never_creates_two_briefs(conn, cfg):
    ai = FakeClaude(good_draft)
    base = GitHubSource(GitHubConfig(), runner=FakeGh("base"))
    changed = GitHubSource(GitHubConfig(), runner=FakeGh("changed"))
    run_watch(conn, cfg, [base], ai)
    first = run_watch(conn, cfg, [changed], ai)
    run_watch(conn, cfg, [base], ai)  # flips back
    again = run_watch(conn, cfg, [changed], ai)
    assert first.briefs_filed and again.briefs_filed == []
    keys = [r[0] for r in conn.execute("SELECT dedupe_key FROM briefs")]
    assert len(keys) == len(set(keys))
    assert len(ai.prompts) == len(first.briefs_filed)  # no AI for the repeat


def test_cleared_condition_withdraws_brief(conn, cfg):
    src = Scripted([([], []), ([failing()], []), ([passing()], [])])
    run_watch(conn, cfg, [src], None)
    s1 = run_watch(conn, cfg, [src], None)
    s2 = run_watch(conn, cfg, [src], None)
    assert s2.briefs_withdrawn == s1.briefs_filed
    entry = service.log_entries(conn, s1.briefs_filed[0])[-1]
    assert entry["entry"] == "withdrawn" and "cleared" in entry["reason"]


def test_new_failing_commit_supersedes_old_brief(conn, cfg):
    src = Scripted([([], []), ([failing("aaa")], []), ([failing("bbb")], [])])
    run_watch(conn, cfg, [src], None)
    s1 = run_watch(conn, cfg, [src], None)
    s2 = run_watch(conn, cfg, [src], None)
    assert len(s2.briefs_filed) == 1 and s2.briefs_withdrawn == s1.briefs_filed
    assert len(service.open_briefs(conn)) == 1


def test_conflict_surviving_a_push_keeps_its_brief(conn, cfg):
    c1 = node(5, mergeable="CONFLICTING")
    c2 = node(5, mergeable="UNKNOWN")
    c2["commits"]["nodes"][0]["commit"]["oid"] = "newhead"
    src = Scripted([([], []), ([c1], []), ([c2], [])])
    run_watch(conn, cfg, [src], None)
    s1 = run_watch(conn, cfg, [src], None)
    s2 = run_watch(conn, cfg, [src], None)
    assert s1.briefs_filed and s2.briefs_withdrawn == []
    assert service.get(conn, s1.briefs_filed[0])["status"] == "open"


def test_merged_pr_withdraws_its_briefs(conn, cfg):
    src = Scripted([([], []), ([failing()], []), ([], [])])
    run_watch(conn, cfg, [src], None)
    s1 = run_watch(conn, cfg, [src], None)
    s2 = run_watch(conn, cfg, [src], None)
    assert s2.briefs_withdrawn == s1.briefs_filed


def test_agent_briefs_are_never_auto_withdrawn(conn, cfg):
    from datetime import UTC, datetime

    from agent_os.decisions.brief import parse_brief
    from agent_os.demo import agent_brief

    src = Scripted([([node(2, mergeable="CONFLICTING")], []), ([node(2)], [])])
    run_watch(conn, cfg, [src], None)
    bid = service.file_brief(conn, parse_brief(agent_brief(datetime.now(UTC)))).id
    run_watch(conn, cfg, [src], None)
    assert service.get(conn, bid)["status"] == "open"


def test_source_error_is_recorded_as_failed_run(conn, cfg):
    def broken(args):
        from agent_os.sources.base import SourceError

        raise SourceError("gh: not signed in")

    s = run_watch(conn, cfg, [GitHubSource(GitHubConfig(), runner=broken)], None)
    assert not s.ok and "not signed in" in s.line()
    assert conn.execute("SELECT status FROM watch_runs").fetchone()[0] == "error"


def test_savings_summary(conn, cfg):
    src = GitHubSource(GitHubConfig(), runner=FakeGh("base"))
    for _ in range(3):
        run_watch(conn, cfg, [src], None)
    s = savings(conn)
    assert s["runs"] == 3 and s["zero_ai"] == 3 and s["wakes"] == 0


def test_key_kind():
    assert (
        key_kind("github:acme/api#57:review_requested:2026-12-19T09:00:00Z") == "review_requested"
    )
    assert key_kind("agent-chosen-key") == ""


# --- the claude CLI wrapper ---------------------------------------------------

SAMPLE = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": '{"ok": true}',
    "duration_ms": 1440,
    "total_cost_usd": 0.025,
    "session_id": "s",
    "usage": {
        "input_tokens": 2,
        "cache_creation_input_tokens": 4999,
        "cache_read_input_tokens": 0,
        "output_tokens": 9,
    },
    "modelUsage": {"claude-model-x": {"inputTokens": 2}},
}


def test_claude_runs_headless_without_tools_in_a_temp_dir():
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(SAMPLE), "")

    result = Claude(AIConfig(model="sonnet"), run=fake_run).ask("draft this")
    assert seen["cmd"][:2] == ["claude", "-p"]
    assert seen["cmd"][seen["cmd"].index("--tools") + 1] == ""
    assert "--strict-mcp-config" in seen["cmd"] and "--no-session-persistence" in seen["cmd"]
    assert seen["cmd"][-2:] == ["--model", "sonnet"]
    assert "bypassPermissions" not in " ".join(seen["cmd"])
    assert seen["input"] == "draft this"
    assert seen["cwd"].rstrip("/").split("/")[-1].startswith("agent-os-ai-")
    assert not os.path.exists(seen["cwd"])  # temp dir removed
    assert result.ok and result.text == '{"ok": true}'
    assert result.tokens == 2 + 4999 + 9 and result.cost_usd == 0.025
    assert result.model == "claude-model-x"


def test_claude_failures_are_results_not_exceptions():
    def missing(cmd, **kw):
        raise FileNotFoundError

    assert Claude(AIConfig(), run=missing).ask("x").error == "claude not found"

    def timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    assert "timed out" in Claude(AIConfig(), run=timeout).ask("x").error
    r = parse_output("not json", 1, "auth error", 5)
    assert not r.ok and r.error == "auth error"
    r = parse_output(json.dumps({**SAMPLE, "is_error": True, "result": "limit"}), 0, "", 5)
    assert not r.ok and r.error == "limit"


def test_extract_json():
    assert extract_json('Sure:\n```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('{"a": {"b": 2}} trailing') == {"a": {"b": 2}}
    with pytest.raises(ValueError):
        extract_json("no json here")


def test_ai_result_tokens():
    assert (
        AIResult(
            True, input_tokens=1, output_tokens=2, cache_read_tokens=3, cache_creation_tokens=4
        ).tokens
        == 10
    )


# --- Dagu -------------------------------------------------------------------


def test_dag_files_are_templates_without_machine_paths():
    for dag in (REPO / "dags").glob("*.yaml"):
        text = dag.read_text()
        assert "__AGENT_OS_REPO__" in text and "__PATH__" in text
    watch = (REPO / "dags/agent-os-github-watch.yaml").read_text()
    assert 'schedule: "*/10 * * * *"' in watch
    assert "agent-os watch github" in watch and "overlap_policy: skip" in watch


def test_install_script_renders_and_validates(tmp_path):
    dags_dir = tmp_path / "dags"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "dagu.log"
    fake = bin_dir / "dagu"
    fake.write_text(f"""#!/bin/sh
echo "$@" >> "{log}"
if [ "$1" = "config" ]; then echo "DAGs directory:           {dags_dir}"; fi
exit 0
""")
    fake.chmod(0o755)
    for tool in ("uv", "gh", "claude"):
        (bin_dir / tool).write_text("#!/bin/sh\n")
        (bin_dir / tool).chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "AGENT_OS_HOME": str(tmp_path / "data"),
    }
    out = subprocess.run(
        [str(REPO / "scripts/install-dagu.sh")], env=env, check=True, capture_output=True, text=True
    ).stdout
    assert "registered agent-os-github-watch" in out and "brew services start dagu" in out
    rendered = (dags_dir / "agent-os-github-watch.yaml").read_text()
    for placeholder in ("__AGENT_OS_REPO__", "__AGENT_OS_HOME__", "__PATH__"):
        assert placeholder not in rendered
    assert f'AGENT_OS_REPO: "{REPO}"' in rendered
    assert f'AGENT_OS_HOME: "{tmp_path / "data"}"' in rendered
    assert str(bin_dir) in rendered
    assert "validate" in log.read_text()
    subprocess.run(
        [str(REPO / "scripts/install-dagu.sh"), "--uninstall"],
        env=env,
        check=True,
        capture_output=True,
    )
    assert not (dags_dir / "agent-os-github-watch.yaml").exists()
