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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

from agent_os import store
from agent_os.config import LOOPBACK_HOST, Config
from agent_os.db import connect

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


def parse_open_ids(raw: str | None) -> set[int]:
    if not raw:
        return set()
    out = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isascii() and part.isdigit():
            out.add(int(part))
    return out


class Dashboard:
    """Builds template context from the database."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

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
        if open_:
            view["events"] = store.item_events(conn, row["id"])
        return view

    def overview(self, conn: sqlite3.Connection, open_ids: set[int]) -> dict[str, Any]:
        items = [self.item_view(conn, r, r["id"] in open_ids) for r in store.open_items(conn)]
        return {
            "counts": store.status_counts(conn),
            "items": items,
            "sources": store.sources(conn),
            "refresh_seconds": self.cfg.refresh_seconds,
        }


def allowed_hosts(port: int) -> set[str]:
    hosts = {LOOPBACK_HOST, "localhost"}
    return hosts | {f"{h}:{port}" for h in hosts}


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="agent-os", docs_url=None, redoc_url=None, openapi_url=None)
    env = make_env()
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
            return render("index.html", **dash.overview(conn, set()))

    @app.get("/fragments/overview", response_class=HTMLResponse)
    def overview(expanded: str | None = None) -> HTMLResponse:
        with dash.connection() as conn:
            ctx = dash.overview(conn, parse_open_ids(expanded))
            return render("partials/overview.html", **ctx)

    @app.get("/items/{item_id}", response_class=HTMLResponse)
    def item(item_id: int, open: int = 1) -> Response:  # noqa: A002
        with dash.connection() as conn:
            row = store.item(conn, item_id)
            if row is None:
                return PlainTextResponse("not found", status_code=404)
            return render("partials/item.html", it=dash.item_view(conn, row, bool(open)))

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
