"""The ``agent-os`` command line."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
from dataclasses import asdict
from datetime import UTC, date, datetime
from getpass import getpass
from importlib import resources
from pathlib import Path
from zoneinfo import ZoneInfo

from agent_os.collect import collect_all
from agent_os.config import Config, ConfigError, load_config
from agent_os.db import open_db
from agent_os.logs import setup_logging
from agent_os.sources import build_adapters
from agent_os.wake import HOOKS

log = logging.getLogger("agent_os.cli")


def example_config_text() -> str:
    return resources.files("agent_os").joinpath("config.example.toml").read_text("utf-8")


def cmd_init(cfg: Config, args: argparse.Namespace) -> int:
    cfg.ensure_dirs()
    if cfg.config_path.exists():
        print(f"config exists: {cfg.config_path}")
    else:
        cfg.config_path.write_text(example_config_text(), encoding="utf-8")
        cfg.config_path.chmod(0o600)
        print(f"wrote {cfg.config_path}")
    with open_db(cfg.db_path):
        pass
    print(f"database ready: {cfg.db_path}")
    return 0


def cmd_collect(cfg: Config, args: argparse.Namespace) -> int:
    with open_db(cfg.db_path) as conn:
        summaries = collect_all(conn, build_adapters(cfg))
    if args.json:
        print(
            json.dumps(
                [
                    {
                        "source": s.source_id,
                        "ok": s.ok,
                        "baseline": s.baseline,
                        "items": s.items_seen,
                        "new": s.items_new,
                        "changed": s.items_changed,
                        "gone": s.items_gone,
                        "events": len(s.events),
                        "judgment": len(s.judgment_events),
                        "error": s.error,
                        "warnings": s.warnings,
                    }
                    for s in summaries
                ],
                indent=2,
            )
        )
    else:
        for s in summaries:
            print(s.line())
            for w in s.warnings:
                print(f"  warning: {w}")
    for s in summaries:
        log.info("collect %s", s.line())
    return 0 if all(s.ok for s in summaries) else 1


def cmd_demo(cfg: Config, args: argparse.Namespace) -> int:
    """Seed a separate home with synthetic data, for trying things out."""
    from agent_os import decisions
    from agent_os.collect import collect_source
    from agent_os.demo import FakeGh, fake_orca
    from agent_os.sources.github import GitHubSource

    with open_db(cfg.db_path) as conn:
        for name in args.scenarios:
            summary = collect_source(conn, GitHubSource(cfg.github, runner=FakeGh(name)))
            print(f"[{name}] {summary.line()}")
        found = decisions.export(conn, fake_orca)
        print(f"decisions: {len(found)} from synthetic Orca Items")
    print(f"demo data in {cfg.home}")
    return 0


def _utc(value: str, tz: str = "") -> str:
    """ISO 8601 in, UTC ISO out. A time without an offset is local time."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz)) if tz else dt.astimezone()
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def cmd_decisions(cfg: Config, args: argparse.Namespace) -> int:
    """Read decisions from Orca Items, record them, print them as JSON Lines."""
    from agent_os import decisions, orca

    try:
        since = _utc(args.since, cfg.timezone) if args.since else None
    except ValueError:
        print(f"error: --since {args.since!r} is not an ISO 8601 time", file=sys.stderr)
        return 1
    with open_db(cfg.db_path) as conn:
        try:
            found = decisions.export(
                conn, orca.cli_runner(cfg.orca_command), since=since, bots=args.bot or []
            )
        except orca.OrcaError as exc:
            log.info("decision export failed: %s", exc)
            print(f"error: {exc}", file=sys.stderr)
            return 1
    for d in found:
        print(json.dumps(asdict(d), sort_keys=True, ensure_ascii=False))
    answered = sum(d.status == "answered" for d in found)
    print(f"exported {len(found)} decisions, {answered} answered", file=sys.stderr)
    return 0


def cmd_watch(cfg: Config, args: argparse.Namespace) -> int:
    """One check of a source (a Dagu job runs this)."""
    from agent_os import wake
    from agent_os.watch import check

    adapter = next((a for a in build_adapters(cfg) if a.id == args.source), None)
    if adapter is None:
        print(f"error: source {args.source!r} is not enabled in config.toml", file=sys.stderr)
        return 2
    with wake.exclusive(cfg.home), open_db(cfg.db_path) as conn:
        ok, line = check(conn, cfg, adapter)
    print(line, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def cmd_wake(cfg: Config, args: argparse.Namespace) -> int:
    """Webhook addresses and the record of calls to them."""
    from agent_os import wake

    if args.wake_command in ("set", "unset"):
        url = None
        if args.wake_command == "set":
            tty = sys.stdin.isatty()
            url = (getpass("Webhook URL (hidden): ") if tty else sys.stdin.read()).strip()
        try:
            wake.set_url(cfg.home, args.hook, url)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"webhook {args.hook}: {'removed' if url is None else 'saved'}")
        return 0
    with wake.exclusive(cfg.home), open_db(cfg.db_path) as conn:
        if args.wake_command == "retry":
            hook = wake.retry(conn, args.id)
            if hook is None:
                print(f"error: no undelivered wake {args.id!r}", file=sys.stderr)
                return 1
            _, errors = wake.deliver(conn, cfg.home, hook)
            print("; ".join(errors) or "delivered")
            return 1 if errors else 0
        for r in conn.execute("SELECT * FROM outbox ORDER BY created_at DESC, id LIMIT 50"):
            changes = len(json.loads(r["body_json"])["changes"])
            print(
                f"{r['id'][:8]}  {r['hook']:<7} {r['status']:<11} {r['created_at']}  "
                f"{changes} change(s), {r['attempts']} attempt(s)  {r['error'] or ''}".rstrip()
            )
    return 0


def cmd_review(cfg: Config, args: argparse.Namespace) -> int:
    """The shadow review (a Dagu job runs it), and the misses for the bot."""
    from agent_os import boards, orca, review, wake

    try:
        day = date.fromisoformat(args.date) if args.date else None
    except ValueError:
        print(f"error: {args.date!r} is not a date like 2026-12-19", file=sys.stderr)
        return 2
    if args.review_command == "mismatches":
        with open_db(cfg.db_path) as conn:
            found = review.mismatches(conn, day.isoformat())
        print(json.dumps(found, indent=2, ensure_ascii=False))
        return 0
    vault = boards.get_vault(cfg)
    if vault is None:
        print(
            "error: set [vault] path in config.toml to an existing Obsidian vault", file=sys.stderr
        )
        return 2
    with wake.exclusive(cfg.home, "review"), open_db(cfg.db_path) as conn:
        ok, line = review.run(
            conn,
            cfg,
            vault,
            orca.cli_runner(cfg.orca_command),
            review.claude(cfg.claude_command, cfg.claude_model),
            day=day,
        )
    print(line, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def cmd_board(cfg: Config, args: argparse.Namespace) -> int:
    from agent_os import boards
    from agent_os.boards import generate
    from agent_os.boards.canvas import validate
    from agent_os.boards.distill import distill

    if args.board_command == "validate":
        data = json.loads(Path(args.path).read_text(encoding="utf-8"))
        errors = validate(data)
        for e in errors:
            print(f"invalid: {e}")
        if not errors:
            n, m = len(data.get("nodes", [])), len(data.get("edges", []))
            print(f"valid JSON Canvas 1.0: {n} nodes, {m} edges")
        return 1 if errors else 0

    vault = boards.get_vault(cfg)
    if vault is None:
        print(
            "error: set [vault] path in config.toml to an existing Obsidian vault", file=sys.stderr
        )
        return 2
    with open_db(cfg.db_path) as conn:
        try:
            if args.board_command == "sync":
                item_ids = [] if args.item else None
                for ref in args.item or []:
                    row = boards.resolve_item(conn, ref)
                    if row is None:
                        raise boards.VaultError(f"no work item {ref!r}")
                    item_ids.append(row["id"])
                written = boards.sync_all(conn, vault, item_ids)
                print(f"synced {len(written)} boards into {vault.base}")
            elif args.board_command == "open" and args.task:
                rel, created = boards.open_task_board(vault, args.ref)
                print(f"{'created' if created else 'exists'} {vault.path(rel)}")
                print(f"add notes with: agent-os board note {rel} --lane plan --text ...")
                print(vault.obsidian_url(rel))
            elif args.board_command == "open":
                item = boards.resolve_item(conn, args.ref)
                if item is None:
                    raise boards.VaultError(f"no work item {args.ref!r}")
                rel, created = boards.open_board(conn, vault, item)
                print(f"{'created' if created else 'updated'} {vault.path(rel)}")
                print(vault.obsidian_url(rel))
            elif args.board_command == "note":
                rel = boards.board_for_ref(conn, vault, args.ref)
                if not vault.exists(rel):
                    item = boards.resolve_item(conn, args.ref)
                    if item is None:
                        raise boards.VaultError(f"no board {rel}")
                    boards.open_board(conn, vault, item)
                text = sys.stdin.read() if args.text == "-" else args.text
                node = generate.add_note(vault, rel, args.lane, text.strip())
                print(f"added {args.lane} note {node} to {rel}")
            elif args.board_command == "distill":
                result = distill(vault, min_support=args.min_support)
                print(f"{result['patterns']} recurring steps across {result['boards']} boards")
                for f in result["files"]:
                    print(f"proposal: {vault.path(f)}")
                if result["files"]:
                    print(
                        "not applied; move the canvas to agent-os/templates/work.canvas to adopt it"
                    )
        except (boards.VaultError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    return 0


def cmd_card(cfg: Config, args: argparse.Namespace) -> int:
    from agent_os import boards
    from agent_os.boards import generate

    vault = boards.get_vault(cfg)
    if vault is None:
        print(
            "error: set [vault] path in config.toml to an existing Obsidian vault", file=sys.stderr
        )
        return 2
    body = sys.stdin.read() if args.body == "-" else args.body
    with open_db(cfg.db_path) as conn:
        try:
            board_rels = [boards.board_for_ref(conn, vault, ref) for ref in args.board or []]
            rel = generate.write_card(
                vault, args.title, body, board_rels, tags=args.tag or [], source=args.source
            )
            for board_rel in board_rels:  # show the card on its boards right away
                item = None
                if board_rel.startswith("boards/work-"):
                    item = next(
                        (
                            r
                            for r in conn.execute("SELECT * FROM work_items WHERE state = 'open'")
                            if generate.work_board_rel(r) == board_rel
                        ),
                        None,
                    )
                if item is not None:
                    generate.sync_item(conn, vault, item)
        except (boards.VaultError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    print(f"wrote {vault.path(rel)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agent-os", description=__doc__)
    parser.add_argument(
        "--home", type=Path, help="data directory (default $AGENT_OS_HOME or ~/.agent-os)"
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the data directory, config and database")

    p = sub.add_parser("collect", help="snapshot every source and record changes")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("decisions", help="the owner's decisions, from Orca Items")
    dsub = p.add_subparsers(dest="decisions_command", required=True)
    d = dsub.add_parser("export", help="read Items, record decisions, print JSON Lines")
    d.add_argument("--since", help="only Items active since this ISO 8601 time (local by default)")
    d.add_argument("--bot", action="append", help="only this bot's Items (repeatable)")

    p = sub.add_parser("watch", help="one check: record changes, wake a bot if one needs you")
    p.add_argument("source", choices=["github"])

    p = sub.add_parser("wake", help="Orca webhook addresses and the calls made to them")
    wsub = p.add_subparsers(dest="wake_command", required=True)
    w = wsub.add_parser("set", help="save a webhook URL, read from stdin or a hidden prompt")
    w.add_argument("hook", choices=HOOKS)
    w = wsub.add_parser("unset", help="remove a webhook URL")
    w.add_argument("hook", choices=HOOKS)
    wsub.add_parser("list", help="the last 50 calls and how they went")
    w = wsub.add_parser("retry", help="send an undelivered call again")
    w.add_argument("id")

    p = sub.add_parser("review", help="shadow review: predict the owner's decisions, report misses")
    rsub = p.add_subparsers(dest="review_command", required=True)
    r = rsub.add_parser("run", help="review every closed day that is still due")
    r.add_argument("--date", help="only this day, also if it was reviewed before")
    r = rsub.add_parser("mismatches", help="a day's misses as JSON, for the bot that adds Items")
    r.add_argument("date")

    board = sub.add_parser("board", help="whiteboards (JSON Canvas) in the Obsidian vault")
    bdsub = board.add_subparsers(dest="board_command", required=True)
    b = bdsub.add_parser("sync", help="regenerate boards (all open items and decisions by default)")
    b.add_argument("--item", action="append", help="work item id or owner/repo#123")
    b = bdsub.add_parser("open", help="create or refresh a board; print its path")
    b.add_argument("ref", help="work item id or owner/repo#123, or a title with --task")
    b.add_argument("--task", action="store_true", help="a board for work that has no PR yet")
    b = bdsub.add_parser("note", help="append a plan/reasoning/progress note to a board")
    b.add_argument("ref", help="work item id, owner/repo#123, or a boards/*.canvas path")
    b.add_argument("--lane", required=True, choices=["plan", "reasoning", "progress"])
    b.add_argument("--text", required=True, help="Markdown text, or - for stdin")
    b = bdsub.add_parser("validate", help="check a file against JSON Canvas 1.0")
    b.add_argument("path")
    b = bdsub.add_parser("distill", help="propose templates from recurring board patterns")
    b.add_argument("--min-support", type=int, default=3)

    c = sub.add_parser("card", help="write a reusable knowledge card into the vault")
    c.add_argument("--title", required=True)
    c.add_argument("--body", required=True, help="Markdown body, or - for stdin")
    c.add_argument("--board", action="append", help="link from this item's board (repeatable)")
    c.add_argument("--tag", action="append")
    c.add_argument("--source", default="agent-os card")

    p = sub.add_parser("demo", help="seed a separate data directory with synthetic data")
    p.add_argument("--scenarios", nargs="+", default=["base"], choices=["base", "changed"])
    return parser


COMMANDS = {
    "init": cmd_init,
    "collect": cmd_collect,
    "decisions": cmd_decisions,
    "watch": cmd_watch,
    "wake": cmd_wake,
    "review": cmd_review,
    "board": cmd_board,
    "card": cmd_card,
    "demo": cmd_demo,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    home = args.home
    if args.command == "demo" and home is None:
        home = Path(tempfile.gettempdir()) / "agent-os-demo"
    try:
        cfg = load_config(home)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    setup_logging(cfg, verbose=args.verbose)
    return COMMANDS[args.command](cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
