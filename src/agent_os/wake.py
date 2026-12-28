"""Wake an Orca bot by calling its automation webhook, once per change.

Every change has a key, and a key is sent at most once. Changes found together
go out as one call. Each call is a row in ``outbox`` that is written before
anything is sent, so a failed delivery is on record and the next run repeats
the same call with the same id:

- ``queued``     not tried yet
- ``sending``    being sent; a row still in this state after a crash becomes ``unconfirmed``
- ``delivered``  the webhook answered 2xx
- ``failed``     not accepted; the next run tries again
- ``unconfirmed``  sent, but no answer came. The bot may be awake, so this is not repeated
  unless asked (``agent-os wake retry``) or the receiver recognises repeats

Webhook URLs carry their own key, so they live in ``<home>/webhooks.json``
(mode 600) and never appear in output.
"""

from __future__ import annotations

import fcntl
import http.client
import json
import os
import sqlite3
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent_os.db import utcnow

HOOKS = ("github", "shadow")
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
Sender = Callable[[str, dict[str, Any]], tuple[str, str]]


def _file(home: Path) -> Path:
    return home / "webhooks.json"


def urls(home: Path) -> dict[str, str]:
    path = _file(home)
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def set_url(home: Path, hook: str, url: str | None) -> None:
    """Store a webhook URL, or remove it with ``None``."""
    if url is not None:
        parts = urlsplit(url)
        local = parts.scheme == "http" and parts.hostname in LOOPBACK
        if not parts.hostname or not (parts.scheme == "https" or local):
            raise ValueError("a webhook URL must start with https:// (http:// only for localhost)")
    stored = {k: v for k, v in urls(home).items() if k != hook}
    if url is not None:
        stored[hook] = url
    tmp = _file(home).with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(stored, f)
    os.replace(tmp, _file(home))


@contextmanager
def exclusive(home: Path, name: str = "wake") -> Iterator[None]:
    """One run at a time (of sending, by default); a second one waits for the first."""
    with open(home / f"{name}.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any) -> None:
        return None  # a redirected POST arrives as a GET; report the 3xx instead


def post(url: str, body: dict[str, Any], timeout: int = 20) -> tuple[str, str]:
    """Send one call. Returns the new status and an error text without the URL."""
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "User-Agent": "agent-os",
            "Idempotency-Key": body["id"],
        },
        method="POST",
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout):
            return "delivered", ""
    except urllib.error.HTTPError as exc:
        exc.close()
        return "failed", f"HTTP {exc.code}"
    except urllib.error.URLError as exc:  # the request never got through
        return "failed", f"{type(exc.reason).__name__}: could not reach the webhook"
    except (OSError, http.client.HTTPException) as exc:  # sent, then no usable answer
        return "unconfirmed", f"{type(exc).__name__}: no answer from the webhook"


def unsent(conn: sqlite3.Connection, keys: list[str]) -> list[str]:
    known = {r["key"] for r in conn.execute("SELECT key FROM outbox_keys")}
    return [k for k in dict.fromkeys(keys) if k not in known]


def forget(conn: sqlite3.Connection, keys: list[str]) -> None:
    """Mark changes as handled without waking anybody."""
    with conn:
        conn.executemany(
            "INSERT INTO outbox_keys (key) VALUES (?) ON CONFLICT DO NOTHING", [(k,) for k in keys]
        )


def enqueue(
    conn: sqlite3.Connection, hook: str, changes: list[dict[str, Any]], **extra: Any
) -> str | None:
    """Queue one call for the changes whose ``key`` was never queued before."""
    new = set(unsent(conn, [c["key"] for c in changes]))
    changes = [c for c in changes if c["key"] in new]
    if not changes:
        return None
    call = uuid.uuid4().hex
    body = {"source": "agent-os", "hook": hook, "id": call, **extra, "changes": changes}
    now = utcnow()
    with conn:
        conn.execute(
            """INSERT INTO outbox (id, hook, body_json, status, created_at, updated_at)
               VALUES (?, ?, ?, 'queued', ?, ?)""",
            (call, hook, json.dumps(body), now, now),
        )
        conn.executemany(
            "INSERT INTO outbox_keys (key, outbox_id) VALUES (?, ?)",
            [(c["key"], call) for c in changes],
        )
    return call


def _mark(conn: sqlite3.Connection, call: str, status: str, error: str = "") -> None:
    with conn:
        conn.execute(
            """UPDATE outbox SET status = ?, error = ?, updated_at = ?,
               attempts = attempts + (? = 'sending') WHERE id = ?""",
            (status, error or None, utcnow(), status, call),
        )


def deliver(
    conn: sqlite3.Connection,
    home: Path,
    hook: str,
    send: Sender = post,
    resend_unconfirmed: bool = False,
) -> tuple[int, list[str]]:
    """Send every waiting call of a hook. Returns how many arrived, and the errors.

    ``resend_unconfirmed`` is for receivers that recognise a repeated call.
    Call it inside ``exclusive``: a row that is ``sending`` then belongs to a dead run.
    """
    with conn:
        conn.execute(
            """UPDATE outbox SET status = 'unconfirmed', error = 'interrupted while sending'
               WHERE hook = ? AND status = 'sending'""",
            (hook,),
        )
    rows = conn.execute(
        """SELECT id, body_json FROM outbox
           WHERE hook = ? AND (status IN ('queued', 'failed') OR (? AND status = 'unconfirmed'))
           ORDER BY created_at, id""",
        (hook, resend_unconfirmed),
    ).fetchall()
    url = urls(home).get(hook)
    delivered, errors = 0, []
    for row in rows:
        if url is None:
            error = f"no webhook set; run `agent-os wake set {hook}`"
            status = "failed"
        else:
            _mark(conn, row["id"], "sending")
            status, error = send(url, json.loads(row["body_json"]))
        _mark(conn, row["id"], status, error)
        if status == "delivered":
            delivered += 1
        else:
            errors.append(f"wake {row['id'][:8]} {status}: {error}")
    return delivered, errors


def retry(conn: sqlite3.Connection, call: str) -> str | None:
    """Queue an undelivered call again; returns its hook. Accepts the short id."""
    row = conn.execute(
        "SELECT id, hook FROM outbox WHERE substr(id, 1, ?) = ? AND status != 'delivered'",
        (len(call), call),
    ).fetchone()
    if row is None:
        return None
    _mark(conn, row["id"], "queued")
    return row["hook"]
