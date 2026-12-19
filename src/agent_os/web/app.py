"""The single-page dashboard.

One page shows every work item. Rows expand in place (HTMX swaps one
``<tbody>``) and the overview refreshes itself without navigation. The server
binds to 127.0.0.1 only; requests with a foreign Host header are refused (DNS
rebinding) and state-changing requests must carry the ``HX-Request`` header and
a same-origin ``Origin`` (CSRF from other sites).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from agent_os import boards, store
from agent_os.config import LOOPBACK_HOST, Config
from agent_os.db import connect
from agent_os.decisions import service as decisions
from agent_os.decisions.brief import brief_from_row
from agent_os.watch import savings

HERE = Path(__file__).parent
STATUS_LABELS = {
    "needs_you": "Needs you",
    "failed": "Failed",
    "running": "Running",
    "waiting": "Waiting",
}


def ago(value: str | None, now: datetime | None = None) -> str:
    if not value:
        return ""
    try:
        then = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    seconds = int(((now or datetime.now(UTC)) - then).total_seconds())
    if seconds < 0:
        future = -seconds
        if future < 3600:
            return f"in {max(future // 60, 1)}m"
        if future < 86400:
            return f"in {future // 3600}h"
        return f"in {future // 86400}d"
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def safe_url(value: str | None) -> str:
    """Only http(s) links reach an href; anything else (javascript:, data:) is dropped."""
    if isinstance(value, str) and value.lower().startswith(("https://", "http://")):
        return value
    return ""


SECURITY_HEADERS = {
    # htmx evaluates hx-vals/hx-trigger expressions with Function(): needs unsafe-eval.
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'self'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def local_time(value: str | None, tz: str = "") -> str:
    """A stored UTC time shown in the owner's zone, e.g. ``Sat 20 Dec 09:00 PST``."""
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    local = dt.astimezone(ZoneInfo(tz)) if tz else dt.astimezone()
    return local.strftime("%a %d %b %H:%M %Z")


def make_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(HERE / "templates"),
        autoescape=select_autoescape(["html"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["ago"] = ago
    env.filters["fromjson"] = json.loads
    env.filters["safe_url"] = safe_url
    env.globals["STATUS_LABELS"] = STATUS_LABELS
    return env


def parse_open_ids(raw: str | None, prefix: str = "") -> set[int]:
    """Ids of expanded rows: plain numbers for items, ``b12`` for briefs."""
    if not raw:
        return set()
    out = set()
    for part in raw.split(","):
        part = part.strip()
        if prefix:
            if not part.startswith(prefix):
                continue
            part = part[len(prefix) :]
        if part.isascii() and part.isdigit():
            out.add(int(part))
    return out


class Dashboard:
    """Builds template context from the database."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.vault = boards.get_vault(cfg)

    def board_link(self, rel: str) -> str | None:
        if self.vault is None or not self.vault.exists(rel):
            return None
        return self.vault.obsidian_url(rel)

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        conn = connect(self.cfg.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def item_view(self, conn: sqlite3.Connection, row: sqlite3.Row, open_: bool) -> dict[str, Any]:
        snap = json.loads(row["snapshot_json"])
        view = {
            "row": row,
            "snap": snap,
            "details": snap.get("details", {}),
            "roles": json.loads(row["roles"]),
            "open": open_,
        }
        briefs = decisions.briefs_for_item(conn, row["id"])
        view["open_briefs"] = [b for b in briefs if b["status"] == "open"]
        view["board_url"] = self.board_link(boards.work_board_rel(row))
        if open_:
            view["events"] = store.item_events(conn, row["id"])
            view["briefs"] = briefs
        return view

    def brief_view(
        self,
        row: sqlite3.Row,
        open_: bool,
        error: str = "",
        selected: str | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        brief = brief_from_row(row)
        return {
            "board_url": self.board_link(boards.decision_board_rel(row["id"])),
            "row": row,
            "brief": brief,
            "open": open_,
            "overdue": decisions.overdue(row),
            "error": error,
            # Keep what the owner entered when a decision is rejected.
            "selected": selected if brief.option(selected or "") else brief.recommendation,
            "note": note,
        }

    def counts(self, conn: sqlite3.Connection) -> dict[str, int]:
        """Item statuses, with open decisions folded into "needs you" (no double count)."""
        counts = store.status_counts(conn)
        # One per open item with open briefs that is not already "needs you", plus one
        # per open brief with no open item.
        extra = conn.execute(
            """
            SELECT
              (SELECT COUNT(DISTINCT b.work_item_id) FROM briefs b
                 JOIN work_items w ON w.id = b.work_item_id
                 WHERE b.status = 'open' AND w.state = 'open' AND w.status != 'needs_you')
            + (SELECT COUNT(*) FROM briefs b LEFT JOIN work_items w ON w.id = b.work_item_id
                 WHERE b.status = 'open' AND (w.id IS NULL OR w.state != 'open'))
            """
        ).fetchone()[0]
        counts["needs_you"] += extra
        counts["decisions"] = len(decisions.open_briefs(conn))
        return counts

    def overview(self, conn: sqlite3.Connection, expanded: str | None) -> dict[str, Any]:
        decisions.refresh(conn)  # apply defaults past their deadline, link new items
        item_ids = parse_open_ids(expanded)
        brief_ids = parse_open_ids(expanded, prefix="b")
        items = [self.item_view(conn, r, r["id"] in item_ids) for r in store.open_items(conn)]
        briefs = [self.brief_view(r, r["id"] in brief_ids) for r in decisions.open_briefs(conn)]
        day_ago = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
        return {
            "counts": self.counts(conn),
            "watch": savings(conn, since=day_ago),
            "items": items,
            "briefs": briefs,
            "sources": store.sources(conn),
            "refresh_seconds": self.cfg.refresh_seconds,
        }


def done_message(row: sqlite3.Row) -> str:
    if row["status"] == "decided":
        return (
            f"Decided {row['decision_option']} ({row['decision_action']}) "
            f"{ago(row['decided_at'])}. Logged."
        )
    if row["status"] == "defaulted":
        return f"Deadline passed; default {row['decision_option']} applied."
    return f"{row['status'].capitalize()}."


def allowed_hosts(port: int) -> set[str]:
    hosts = {LOOPBACK_HOST, "localhost"}
    return hosts | {f"{h}:{port}" for h in hosts}


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="agent-os", docs_url=None, redoc_url=None, openapi_url=None)
    env = make_env()
    env.filters["localtime"] = lambda v: local_time(v, cfg.timezone)
    dash = Dashboard(cfg)
    hosts = allowed_hosts(cfg.port)
    origins = {f"http://{h}" for h in hosts}
    app.state.cfg = cfg
    app.state.env = env
    app.state.dash = dash

    @app.middleware("http")
    async def local_only(request: Request, call_next):  # type: ignore[no-untyped-def]
        host = request.headers.get("host", "")
        if host not in hosts:
            return PlainTextResponse("agent-os serves 127.0.0.1 only", status_code=403)
        if request.method not in ("GET", "HEAD"):
            origin = request.headers.get("origin")
            if request.headers.get("hx-request") != "true" or (origin and origin not in origins):
                return PlainTextResponse("cross-site request refused", status_code=403)
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def render(name: str, **ctx: Any) -> HTMLResponse:
        return HTMLResponse(env.get_template(name).render(**ctx))

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        with dash.connection() as conn:
            return render("index.html", **dash.overview(conn, None))

    @app.get("/fragments/overview", response_class=HTMLResponse)
    def overview(expanded: str | None = None) -> HTMLResponse:
        with dash.connection() as conn:
            ctx = dash.overview(conn, expanded)
            return render("partials/overview.html", **ctx)

    @app.get("/items/{item_id}", response_class=HTMLResponse)
    def item(item_id: int, open: int = 1) -> Response:  # noqa: A002
        with dash.connection() as conn:
            row = store.item(conn, item_id)
            if row is None:
                return PlainTextResponse("not found", status_code=404)
            return render("partials/item.html", it=dash.item_view(conn, row, bool(open)))

    @app.get("/briefs/{brief_id}", response_class=HTMLResponse)
    def brief(brief_id: int, open: int = 1) -> Response:  # noqa: A002
        with dash.connection() as conn:
            decisions.expire_overdue(conn)
            row = decisions.get(conn, brief_id)
            if row is None:
                return PlainTextResponse("not found", status_code=404)
            if row["status"] != "open":
                return render("partials/brief_done.html", row=row, message=done_message(row))
            return render("partials/brief.html", b=dash.brief_view(row, bool(open)))

    @app.post("/briefs/{brief_id}/decide", response_class=HTMLResponse)
    def decide(
        brief_id: int,
        action: str = Form(...),
        option: str | None = Form(None),
        note: str = Form(""),
    ) -> Response:
        with dash.connection() as conn:
            try:
                decisions.decide(conn, brief_id, action, option=option, note=note)
            except decisions.DecisionError as exc:
                row = decisions.get(conn, brief_id)
                if row is None:
                    return PlainTextResponse("not found", status_code=404)
                if row["status"] != "open":
                    return render("partials/brief_done.html", row=row, message=str(exc))
                view = dash.brief_view(row, True, str(exc), selected=option, note=note)
                return render("partials/brief.html", b=view)
            boards.sync_brief_quietly(cfg, conn, brief_id)
            row = decisions.get(conn, brief_id)
            response = render("partials/brief_done.html", row=row, message=done_message(row))
            # Refresh counts and the rest of the page right away.
            response.headers["HX-Trigger"] = "agentos-refresh"
            return response

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
