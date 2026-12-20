from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agent_os.collect import collect_source
from agent_os.config import GitHubConfig
from agent_os.demo import FakeGh
from agent_os.sources.github import GitHubSource
from agent_os.web.app import ago, create_app


@pytest.fixture
def client(cfg, conn):
    collect_source(conn, GitHubSource(GitHubConfig(), runner=FakeGh("base")))
    return TestClient(create_app(cfg), base_url="http://127.0.0.1:8377")


def item_id(conn, ext):
    return conn.execute("SELECT id FROM work_items WHERE external_id=?", (ext,)).fetchone()[0]


def test_index_shows_counts_and_rows(client):
    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert 'class="count count-needs_you' in html
    assert "acme/widgets#101" in html and "Add retry to webhook sender" in html
    assert (
        'hx-trigger="every 15s [AgentOS.idle()], agentos-refresh[AgentOS.idle()] from:body"' in html
    )
    # Collapsed by default: no detail rows.
    assert 'class="detail"' not in html


def test_expand_and_collapse_in_place(client, conn):
    iid = item_id(conn, "acme/widgets#101")
    opened = client.get(f"/items/{iid}?open=1")
    assert opened.status_code == 200
    assert opened.text.lstrip().startswith(f'<tbody id="item-{iid}"')
    assert 'class="detail"' in opened.text and "unit-tests" in opened.text
    assert f'hx-get="/items/{iid}?open=0"' in opened.text
    closed = client.get(f"/items/{iid}?open=0")
    assert 'class="detail"' not in closed.text
    assert f'hx-get="/items/{iid}?open=1"' in closed.text


def test_refresh_keeps_open_rows_open(client, conn):
    iid = item_id(conn, "acme/api#57")
    r = client.get(f"/fragments/overview?expanded={iid},junk")
    assert r.status_code == 200
    assert r.text.count('class="detail"') == 1
    assert r.text.lstrip().startswith('<main id="overview"')


def test_poller_is_a_leaf_so_its_vals_do_not_reach_rows(client):
    """htmx collects hx-vals from every ancestor; only an empty leaf may carry them."""
    import re

    html = client.get("/").text
    assert html.count("hx-vals=") == 1
    poller = re.search(r'<div id="poller"[^>]*>(.*?)</div>', html, re.S)
    assert poller and poller.group(1).strip() == ""
    assert 'hx-vals="js:{expanded: AgentOS.openIds()}"' in poller.group(0)


def test_rows_have_ids_so_focus_survives_swaps(client, conn):
    iid = item_id(conn, "acme/widgets#101")
    assert f'<tr class="summary" id="row-{iid}"' in client.get("/").text


def test_security_headers(client):
    r = client.get("/")
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_htmx_asset_is_served(client):
    r = client.get("/static/htmx.min.js")
    assert r.status_code == 200 and "htmx" in r.text[:200]


def test_non_http_links_are_dropped(cfg, conn):
    import json as _json

    collect_source(conn, GitHubSource(GitHubConfig(), runner=FakeGh("base")))
    row = conn.execute(
        "SELECT id, snapshot_json FROM work_items WHERE external_id='acme/widgets#101'"
    ).fetchone()
    snap = _json.loads(row["snapshot_json"])
    snap["details"]["checks"][0]["url"] = "javascript:alert(1)"
    conn.execute(
        "UPDATE work_items SET snapshot_json = ?, url = 'javascript:alert(2)' WHERE id = ?",
        (_json.dumps(snap), row["id"]),
    )
    conn.commit()
    html = (
        TestClient(create_app(cfg), base_url="http://127.0.0.1:8377")
        .get(f"/items/{row['id']}?open=1")
        .text
    )
    assert "javascript:" not in html


def test_non_ascii_digits_in_expanded_are_ignored(client):
    assert client.get("/fragments/overview?expanded=%C2%B2,3").status_code == 200


def test_unknown_item_404(client):
    assert client.get("/items/99999").status_code == 404


def test_foreign_host_refused(cfg, conn):
    evil = TestClient(create_app(cfg), base_url="http://attacker.example")
    assert evil.get("/").status_code == 403


def test_cross_site_post_refused(client):
    r = client.post("/healthz")
    assert r.status_code == 403
    r = client.post("/healthz", headers={"HX-Request": "true", "Origin": "http://evil.example"})
    assert r.status_code == 403


def test_titles_are_escaped(cfg, conn):
    collect_source(conn, GitHubSource(GitHubConfig(), runner=FakeGh("base")))
    conn.execute("UPDATE work_items SET title = '<script>alert(1)</script>'")
    conn.commit()
    html = TestClient(create_app(cfg), base_url="http://127.0.0.1:8377").get("/").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_empty_dashboard(cfg):
    html = TestClient(create_app(cfg), base_url="http://127.0.0.1:8377").get("/").text
    assert "Nothing is being watched yet" in html


def test_ago():
    from datetime import UTC, datetime

    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    assert ago("2026-12-19T11:58:00Z", now) == "2m ago"
    assert ago("2026-12-19T09:00:00+00:00", now) == "3h ago"
    assert ago("2026-12-17T12:00:00Z", now) == "2d ago"
    assert ago(None, now) == ""
