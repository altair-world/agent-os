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


def test_deadline_and_default_are_required():
    with pytest.raises(BriefError, match="default_option is required"):
        brief(default_option=None)
    with pytest.raises(BriefError, match="deadline is required"):
        brief(deadline=None)
    with pytest.raises(BriefError, match="deadline is required"):
        brief(deadline=None, default_option=None)


def test_wrong_types_are_reported_not_raised():
    with pytest.raises(BriefError) as exc:
        brief(recommendation=["B"], default_option={"k": 1}, risk_level=["high"])
    msg = str(exc.value)
    assert "recommendation" in msg and "default_option" in msg and "risk_level" in msg


def test_option_key_is_required():
    data = copy.deepcopy(GOOD)
    del data["options"][0]["key"]
    with pytest.raises(BriefError, match="key 'A'"):
        parse_brief(data)


def test_blank_strings():
    with pytest.raises(BriefError, match="dedupe_key must not be empty"):
        brief(dedupe_key="  ")
    b = brief(work_item="  ", source="")
    assert b.work_item is None and b.source == "agent"


def test_links_must_be_http():
    assert brief(links=["https://github.com/acme/api/pull/88"]).links
    with pytest.raises(BriefError, match="must be an http"):
        brief(links=["javascript:alert(1)"])
    with pytest.raises(BriefError, match="must be an http"):
        brief(links=["data:text/html,x"])


def test_naive_deadline_is_local_time():
    b = parse_brief({**GOOD, "deadline": "2026-12-20T09:00"}, tz="America/Los_Angeles")
    assert b.deadline == "2026-12-20T17:00:00+00:00"


def test_option_keys_must_be_in_order():
    data = copy.deepcopy(GOOD)
    data["options"][1]["key"] = "C"
    with pytest.raises(BriefError, match="key 'B'"):
        parse_brief(data)


def test_schema_matches_parser():
    from agent_os.decisions.brief import OPTION_KEYS, REVERSIBILITY, RISK_LEVELS, Brief

    schema = json_schema()
    props = schema["properties"]
    assert set(props) == set(Brief.__dataclass_fields__)
    # Every field the schema requires, the parser requires (and the reverse).
    for field in schema["required"]:
        data = copy.deepcopy(GOOD)
        del data[field]
        with pytest.raises(BriefError, match=field):
            parse_brief(data)
    for field in set(props) - set(schema["required"]):
        data = copy.deepcopy(GOOD)
        data.pop(field, None)
        parse_brief(data)
    assert props["risk_level"]["enum"] == list(RISK_LEVELS)
    assert props["reversibility"]["enum"] == list(REVERSIBILITY)
    assert props["options"]["items"]["properties"]["key"]["enum"] == list(OPTION_KEYS)
    assert props["options"]["items"]["required"] == ["key", "label", "consequences"]
    assert "format" not in props["deadline"]  # naive local times are allowed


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


def test_concurrent_writer_loses_cleanly(conn, cfg, monkeypatch):
    """Two writers race on one brief: exactly one decision is recorded."""
    from agent_os.db import connect

    bid = service.file_brief(conn, brief()).id
    other = connect(cfg.db_path)
    real_get = service.get
    calls = {"n": 0}

    def racing_get(c, brief_id):
        row = real_get(c, brief_id)
        calls["n"] += 1
        if calls["n"] == 1:  # after our read, someone else decides
            service.decide(other, brief_id, "pick", option="C")
        return row

    monkeypatch.setattr(service, "get", racing_get)
    with pytest.raises(service.DecisionError, match="already decided"):
        service.decide(conn, bid, "approve")
    monkeypatch.setattr(service, "get", real_get)
    decided = [e for e in service.log_entries(conn, bid) if e["entry"] == "decided"]
    assert len(decided) == 1 and decided[0]["option"] == "C"
    other.close()


def test_decide_after_deadline_records_the_default(conn):
    bid = service.file_brief(conn, brief(), now="2026-12-19T10:00:00+00:00").id
    with pytest.raises(service.DecisionError, match="passed its deadline; default C"):
        service.decide(conn, bid, "approve", now="2026-12-21T00:00:00+00:00")
    assert service.status_from_log(conn, bid) == "defaulted"


def test_link_briefs_after_item_appears(conn):
    from agent_os.collect import collect_source
    from agent_os.config import GitHubConfig
    from agent_os.demo import FakeGh
    from agent_os.sources.github import GitHubSource

    bid = service.file_brief(conn, brief(work_item="acme/api#57")).id
    assert service.get(conn, bid)["work_item_id"] is None
    collect_source(conn, GitHubSource(GitHubConfig(), runner=FakeGh("base")))
    assert service.link_briefs(conn) == 1
    assert service.get(conn, bid)["work_item_id"] is not None
