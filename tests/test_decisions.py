from __future__ import annotations

import copy
import json
import sqlite3

import pytest

from agent_os.decisions import service
from agent_os.decisions.brief import BriefError, json_schema, parse_brief

GOOD = {
    "title": "Drop the legacy sessions table",
    "bottom_line": "Approve dropping the unused table, or keep it one more cycle.",
    "situation": "No reads for 30 days.",
    "options": [
        {"key": "A", "label": "Drop it", "consequences": "Frees space; irreversible."},
        {"key": "B", "label": "Rename first", "consequences": "Reversible; one more cycle."},
        {"key": "C", "label": "Keep it", "consequences": "No change."},
    ],
    "recommendation": "B",
    "recommendation_why": "Flushes out hidden readers while staying reversible.",
    "risk_level": "medium",
    "reversibility": "reversible",
    "deadline": "2026-12-20T17:00:00+00:00",
    "default_option": "C",
    "work_item": "acme/api#88",
    "source": "test-agent",
    "dedupe_key": "acme/api#88:drop",
}


def brief(**over):
    data = copy.deepcopy(GOOD)
    data.update(over)
    return parse_brief(data)


def test_parse_valid_brief():
    b = brief()
    assert b.recommendation == "B" and b.option("B").label == "Rename first"
    assert b.deadline == "2026-12-20T17:00:00+00:00"
    md = b.to_markdown()
    assert md.index("Bottom line") < md.index("## Situation") < md.index("## Options")
    assert "if no answer: C. Keep it" in md


def test_parse_reports_every_problem():
    bad = copy.deepcopy(GOOD)
    bad.update(bottom_line="", recommendation="Z", risk_level="extreme", extra=1)
    bad["options"] = [{"key": "A", "label": "only one", "consequences": "x"}]
    with pytest.raises(BriefError) as exc:
        parse_brief(bad)
    msg = str(exc.value)
    for part in ("bottom_line", "options must be", "recommendation", "risk_level", "unknown"):
        assert part in msg


def test_deadline_needs_default_and_vice_versa():
    with pytest.raises(BriefError, match="needs a default_option"):
        brief(default_option=None)
    with pytest.raises(BriefError, match="needs a deadline"):
        brief(deadline=None)
    assert brief(deadline=None, default_option=None).deadline is None


def test_naive_deadline_is_local_time():
    b = parse_brief({**GOOD, "deadline": "2026-12-20T09:00"}, tz="America/Los_Angeles")
    assert b.deadline == "2026-12-20T17:00:00+00:00"


def test_option_keys_must_be_in_order():
    data = copy.deepcopy(GOOD)
    data["options"][1]["key"] = "C"
    with pytest.raises(BriefError, match="key 'B'"):
        parse_brief(data)


def test_schema_matches_parser_fields():
    from agent_os.decisions.brief import Brief

    assert set(json_schema()["properties"]) == set(Brief.__dataclass_fields__)


def test_file_is_deduplicated(conn):
    first = service.file_brief(conn, brief())
    again = service.file_brief(conn, brief(title="different title, same key"))
    assert first.created and not again.created and first.id == again.id
    assert conn.execute("SELECT COUNT(*) FROM briefs").fetchone()[0] == 1
    assert [e["entry"] for e in service.log_entries(conn)] == ["filed"]


def test_decide_approve_pick_modify(conn):
    a = service.file_brief(conn, brief(dedupe_key="k1"), now="2026-12-19T10:00:00+00:00").id
    p = service.decide(conn, a, "approve", now="2026-12-19T10:05:00+00:00")
    assert p["option"] == "B" and p["followed_recommendation"] is True
    assert p["seconds_to_decide"] == 300

    b = service.file_brief(conn, brief(dedupe_key="k2")).id
    p = service.decide(conn, b, "pick", option="C", note="not worth it")
    assert p["option"] == "C" and p["followed_recommendation"] is False

    c = service.file_brief(conn, brief(dedupe_key="k3")).id
    with pytest.raises(service.DecisionError, match="needs a note"):
        service.decide(conn, c, "modify", option="B")
    p = service.decide(conn, c, "modify", option="B", note="rename and alert on reads")
    assert p["followed_recommendation"] is False and p["note"].startswith("rename")
    with pytest.raises(service.DecisionError, match="already decided"):
        service.decide(conn, c, "approve")


def test_pick_rejects_unknown_option(conn):
    bid = service.file_brief(conn, brief()).id
    with pytest.raises(service.DecisionError, match="option must be one of"):
        service.decide(conn, bid, "pick", option="Q")


def test_log_is_append_only(conn):
    bid = service.file_brief(conn, brief()).id
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("UPDATE decision_log SET payload_json = '{}' WHERE brief_id = ?", (bid,))
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        conn.execute("DELETE FROM decision_log")


def test_log_holds_full_context_and_rebuilds_status(conn):
    bid = service.file_brief(conn, brief()).id
    service.decide(conn, bid, "pick", option="A", note="space matters more")
    service.record_outcome(conn, bid, "good", "freed 2 GB, no errors")
    entries = service.log_entries(conn, bid)
    filed, decided, outcome = entries
    assert filed["brief"]["options"][0]["label"] == "Drop it"
    assert filed["brief"]["recommendation"] == "B"
    assert decided["option"] == "A" and decided["note"] == "space matters more"
    assert outcome["result"] == "good"
    assert all(e["created_at"] for e in entries)
    assert service.status_from_log(conn, bid) == "decided" == service.get(conn, bid)["status"]


def test_outcome_requires_closed_brief(conn):
    bid = service.file_brief(conn, brief()).id
    with pytest.raises(service.DecisionError, match="still open"):
        service.record_outcome(conn, bid, "good")


def test_expire_applies_default(conn):
    bid = service.file_brief(conn, brief()).id
    assert service.expire_overdue(conn, now="2026-12-20T16:59:00+00:00") == []
    assert service.expire_overdue(conn, now="2026-12-20T17:00:00+00:00") == [bid]
    row = service.get(conn, bid)
    assert row["status"] == "defaulted" and row["decision_option"] == "C"
    assert service.log_entries(conn, bid)[-1]["entry"] == "defaulted"


def test_withdraw(conn):
    bid = service.file_brief(conn, brief()).id
    service.withdraw(conn, bid, "CI recovered")
    assert service.get(conn, bid)["status"] == "withdrawn"
    assert service.open_briefs(conn) == []


def test_brief_links_to_work_item(conn):
    from agent_os.collect import collect_source
    from agent_os.config import GitHubConfig
    from agent_os.demo import FakeGh
    from agent_os.sources.github import GitHubSource

    collect_source(conn, GitHubSource(GitHubConfig(), runner=FakeGh("base")))
    bid = service.file_brief(conn, brief(work_item="acme/api#60")).id
    row = service.get(conn, bid)
    item = conn.execute("SELECT id FROM work_items WHERE external_id='acme/api#60'").fetchone()
    assert row["work_item_id"] == item["id"]
    assert [r["id"] for r in service.briefs_for_item(conn, item["id"])] == [bid]


def test_skill_example_is_a_valid_brief():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "skills/decision-brief/SKILL.md").read_text()
    block = text.split("```json", 1)[1].split("```", 1)[0]
    parse_brief(json.loads(block))
