from __future__ import annotations

import copy
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from agent_os.collect import collect_source
from agent_os.config import GitHubConfig
from agent_os.decisions import importer, service
from agent_os.decisions.brief import parse_brief
from agent_os.demo import FakeGh, agent_brief
from agent_os.sources.github import GitHubSource
from agent_os.web.app import create_app

HX = {"HX-Request": "true", "Origin": "http://127.0.0.1:8377"}


@pytest.fixture
def seeded(cfg, conn):
    collect_source(conn, GitHubSource(GitHubConfig(), runner=FakeGh("base")))
    importer.import_current(
        conn,
        [GitHubSource(GitHubConfig(), runner=FakeGh())],
        now=datetime(2026, 12, 19, 12, tzinfo=UTC),
    )
    bid = service.file_brief(conn, parse_brief(agent_brief(datetime.now(UTC)))).id
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1:8377")
    return client, bid


def test_inbox_lists_open_briefs_on_the_same_page(seeded):
    client, bid = seeded
    html = client.get("/").text
    assert "Decision inbox" in html and "(4)" in html
    assert f'id="brief-{bid}"' in html
    assert "Drop the legacy sessions table" in html
    # High risk sorts first.
    assert html.index("Drop the legacy sessions table") < html.index("CI failing on")


def test_needs_you_counts_decisions_without_double_counting(seeded, conn):
    client, _ = seeded
    html = client.get("/").text
    # 3 needs_you items (#57, #60, #12); #57 and #60 have briefs, so they count once.
    # The CI brief sits on a failed item (+1); the agent brief sits on #60 (already counted).
    assert '<span class="n">4</span>\n      <span class="label">Needs you' in html
    assert "(4 decisions)" in html


def test_expand_brief_shows_full_format_and_form(seeded):
    client, bid = seeded
    html = client.get(f"/briefs/{bid}?open=1").text
    for part in (
        "Bottom line:",
        "Situation",
        "Options",
        "Recommendation: B",
        "Risk: high",
        "if no answer:",
        'hx-post="/briefs/',
        'value="approve"',
        'value="pick"',
        'value="modify"',
        'name="note"',
    ):
        assert part in html, part


def test_approve_from_dashboard_logs_and_triggers_refresh(seeded, conn):
    client, bid = seeded
    r = client.post(f"/briefs/{bid}/decide", data={"action": "approve", "option": "A"}, headers=HX)
    assert r.status_code == 200
    assert r.headers["hx-trigger"] == "agentos-refresh"
    assert "Decided B (approve)" in r.text  # approve ignores the selected radio
    assert service.get(conn, bid)["status"] == "decided"
    assert service.log_entries(conn, bid)[-1]["entry"] == "decided"
    assert f'id="brief-{bid}"' not in client.get("/").text.split("Work items")[0]


def test_pick_and_modify_from_dashboard(seeded, conn):
    client, _ = seeded
    ids = [r["id"] for r in service.open_briefs(conn)]
    r = client.post(
        f"/briefs/{ids[1]}/decide",
        data={"action": "pick", "option": "C", "note": "not now"},
        headers=HX,
    )
    assert "Decided C (pick)" in r.text
    bad = client.post(
        f"/briefs/{ids[2]}/decide", data={"action": "modify", "option": "A"}, headers=HX
    )
    assert "modify needs a note" in bad.text and 'class="decide"' in bad.text
    ok = client.post(
        f"/briefs/{ids[2]}/decide",
        data={"action": "modify", "option": "A", "note": "but only on main"},
        headers=HX,
    )
    assert "(modify)" in ok.text
    assert service.log_entries(conn, ids[2])[-1]["note"] == "but only on main"


def test_decide_requires_htmx_header_and_same_origin(seeded, conn):
    client, bid = seeded
    assert client.post(f"/briefs/{bid}/decide", data={"action": "approve"}).status_code == 403
    evil = {"HX-Request": "true", "Origin": "http://evil.example"}
    assert (
        client.post(f"/briefs/{bid}/decide", data={"action": "approve"}, headers=evil).status_code
        == 403
    )
    assert service.get(conn, bid)["status"] == "open"


def test_deciding_twice_shows_done(seeded):
    client, bid = seeded
    client.post(f"/briefs/{bid}/decide", data={"action": "approve"}, headers=HX)
    again = client.post(f"/briefs/{bid}/decide", data={"action": "approve"}, headers=HX)
    assert "already decided" in again.text


def test_refresh_keeps_open_brief_open(seeded):
    client, bid = seeded
    html = client.get(f"/fragments/overview?expanded=b{bid}").text
    assert html.count('class="decide"') == 1


def test_item_row_shows_pending_decision(seeded, conn):
    client, _ = seeded
    iid = conn.execute("SELECT id FROM work_items WHERE external_id='acme/api#57'").fetchone()[0]
    html = client.get(f"/items/{iid}?open=1").text
    assert "decision pending" in html and "Review requested: acme/api#57" in html


def test_brief_text_is_escaped(cfg, conn):
    data = copy.deepcopy(agent_brief(datetime.now(UTC)))
    data["situation"] = "<img src=x onerror=alert(1)>"
    bid = service.file_brief(conn, parse_brief(data)).id
    client = TestClient(create_app(cfg), base_url="http://127.0.0.1:8377")
    html = client.get(f"/briefs/{bid}?open=1").text
    assert "<img src=x" not in html and "&lt;img" in html


def test_rejected_decision_keeps_what_was_entered(seeded, conn):
    client, bid = seeded
    r = client.post(
        f"/briefs/{bid}/decide", data={"action": "modify", "option": "C", "note": ""}, headers=HX
    )
    assert "modify needs a note" in r.text
    assert 'value="C" checked' in r.text and 'value="B" checked' not in r.text


def test_note_survives_rejection(seeded):
    client, bid = seeded
    r = client.post(
        f"/briefs/{bid}/decide",
        data={"action": "pick", "option": "Q", "note": "keep me"},
        headers=HX,
    )
    assert ">keep me</textarea>" in r.text


def test_overdue_brief_shows_default_applied(seeded, conn):
    client, bid = seeded
    conn.execute("UPDATE briefs SET deadline = '2000-01-01T00:00:00+00:00' WHERE id = ?", (bid,))
    conn.commit()
    html = client.get("/").text
    assert f'id="brief-{bid}"' not in html  # defaulted, out of the inbox
    assert service.get(conn, bid)["status"] == "defaulted"
    r = client.post(f"/briefs/{bid}/decide", data={"action": "approve"}, headers=HX)
    assert "default" in r.text.lower()


def test_several_briefs_on_one_failed_item_count_once(seeded, conn):
    client, _ = seeded
    before = client.get("/").text
    data = agent_brief(datetime.now(UTC))
    for i in range(3):
        data.update(work_item="acme/widgets#101", dedupe_key=f"extra-{i}")
        service.file_brief(conn, parse_brief(data))
    after = client.get("/").text

    def needs_you(html):
        import re

        return int(
            re.search(r'<span class="n">(\d+)</span>\s*<span class="label">Needs you', html).group(
                1
            )
        )

    assert needs_you(after) == needs_you(before)  # #101 already counted via its CI brief


def test_deadline_shown_in_local_time(cfg, conn):
    from agent_os.web.app import local_time

    assert local_time("2026-12-20T17:00:00+00:00", "America/Los_Angeles") == "Sun 20 Dec 09:00 PST"
    data = agent_brief(datetime.now(UTC))
    bid = service.file_brief(conn, parse_brief(data)).id
    cfg.timezone = "America/Los_Angeles"
    html = (
        TestClient(create_app(cfg), base_url="http://127.0.0.1:8377")
        .get(f"/briefs/{bid}?open=1")
        .text
    )
    assert "PST)" in html and "+00:00)" not in html


def test_future_deadline_renders_as_in(seeded):
    client, _ = seeded
    html = client.get("/").text.split("Work items")[0]
    assert ">in 23h<" in html or ">in 1d<" in html
