"""The ``agent-os`` command line."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
from importlib import resources
from pathlib import Path

from agent_os.collect import collect_all
from agent_os.config import LOOPBACK_HOST, Config, ConfigError, load_config
from agent_os.db import open_db
from agent_os.logs import setup_logging
from agent_os.sources import build_adapters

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
    from agent_os.decisions import service

    with open_db(cfg.db_path) as conn:
        summaries = collect_all(conn, build_adapters(cfg))
        service.link_briefs(conn)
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


def cmd_serve(cfg: Config, args: argparse.Namespace) -> int:
    import uvicorn

    from agent_os.web.app import create_app

    if args.port:
        cfg.port = args.port
    with open_db(cfg.db_path):
        pass
    print(f"agent-os dashboard: http://{LOOPBACK_HOST}:{cfg.port}/")
    uvicorn.run(create_app(cfg), host=LOOPBACK_HOST, port=cfg.port, log_level="warning")
    return 0


def cmd_demo(cfg: Config, args: argparse.Namespace) -> int:
    """Seed a separate home with synthetic data, for screenshots and trying things out."""
    from datetime import UTC, datetime

    from agent_os.collect import collect_source
    from agent_os.decisions import importer, service
    from agent_os.decisions.brief import parse_brief
    from agent_os.demo import FakeGh, agent_brief
    from agent_os.sources.github import GitHubSource

    with open_db(cfg.db_path) as conn:
        for name in args.scenarios:
            summary = collect_source(conn, GitHubSource(cfg.github, runner=FakeGh(name)))
            print(f"[{name}] {summary.line()}")
        filed = importer.import_current(conn, [GitHubSource(cfg.github, runner=FakeGh())])
        filed.append(service.file_brief(conn, parse_brief(agent_brief(datetime.now(UTC)))))
        print(f"briefs: {sum(f.created for f in filed)} filed")
    print(f"demo data in {cfg.home}; view with: agent-os --home {cfg.home} serve")
    return 0


def _read_json_arg(value: str) -> object:
    text = sys.stdin.read() if value == "-" else Path(value).read_text(encoding="utf-8")
    return json.loads(text)


def _brief_json(conn, row) -> dict:  # type: ignore[no-untyped-def]
    from agent_os.decisions import service
    from agent_os.decisions.brief import brief_from_row

    entries = service.log_entries(conn, row["id"])
    decided = next((e for e in reversed(entries) if e["entry"] in ("decided", "defaulted")), None)
    decision = None
    if decided:
        decision = {
            "action": decided.get("action", "default"),
            "option": decided.get("option"),
            "note": decided.get("note", ""),
            "decided_at": decided["created_at"],
        }
    return {
        "id": row["id"],
        "status": row["status"],
        "created_at": row["created_at"],
        "work_item_id": row["work_item_id"],
        "brief": brief_from_row(row).to_json(),
        "decision": decision,
        "outcome": row["outcome"],
        "log": entries,
    }


def cmd_brief(cfg: Config, args: argparse.Namespace) -> int:
    from agent_os.decisions import importer, service
    from agent_os.decisions.brief import BriefError, brief_from_row, json_schema, parse_brief

    if args.brief_command == "schema":
        print(json.dumps(json_schema(), indent=2))
        return 0
    with open_db(cfg.db_path) as conn:
        service.refresh(conn)
        try:
            if args.brief_command == "file":
                brief = parse_brief(_read_json_arg(args.json), tz=cfg.timezone)
                filed = service.file_brief(conn, brief)
                print(f"{filed.id}" + ("" if filed.created else " (existing)"))
                log.info("brief %s filed by %s (created=%s)", filed.id, brief.source, filed.created)
            elif args.brief_command == "list":
                rows = service.list_briefs(conn, status=args.status)
                if args.json:
                    print(json.dumps([_brief_json(conn, r) for r in rows], indent=2))
                for r in rows if not args.json else []:
                    print(f"#{r['id']:<4} {r['status']:<9} {r['risk_level']:<6} {r['title']}")
            elif args.brief_command == "show":
                row = service.get(conn, args.id)
                if row is None:
                    print(f"no brief {args.id}", file=sys.stderr)
                    return 1
                if args.json:
                    print(json.dumps(_brief_json(conn, row), indent=2))
                else:
                    print(brief_from_row(row).to_markdown())
                    print(f"Status: {row['status']}")
            elif args.brief_command == "decide":
                action = "approve" if args.approve else ("modify" if args.modify else "pick")
                option = args.modify or args.pick
                payload = service.decide(conn, args.id, action, option=option, note=args.note or "")
                print(f"decided {payload['option']} ({action})")
                from agent_os.boards import sync_brief_quietly

                sync_brief_quietly(cfg, conn, args.id)
            elif args.brief_command == "outcome":
                service.record_outcome(conn, args.id, args.result, args.note or "")
                print(f"outcome recorded for #{args.id}")
            elif args.brief_command == "withdraw":
                service.withdraw(conn, args.id, args.reason)
                print(f"withdrew #{args.id}")
            elif args.brief_command == "import":
                if args.event:
                    result = importer.import_event(conn, args.event, adapters=build_adapters(cfg))
                    if result is None:
                        print(
                            f"event {args.event} does not call for a brief (or no longer applies)"
                        )
                    filed = [result] if result else []
                else:
                    filed = importer.import_current(conn, build_adapters(cfg))
                for f in filed:
                    row = service.get(conn, f.id)
                    tag = "new" if f.created else "existing"
                    print(f"#{f.id} ({tag}) {row['title']}")
                if not filed:
                    print("nothing needs a brief")
            elif args.brief_command == "expire":
                for bid in service.expire_overdue(conn):
                    print(f"#{bid} defaulted")
        except (BriefError, service.DecisionError, ValueError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    return 0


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
                item_ids = brief_ids = None
                if args.item or args.brief:
                    item_ids, brief_ids = [], []
                    for ref in args.item or []:
                        row = boards.resolve_item(conn, ref)
                        if row is None:
                            raise boards.VaultError(f"no work item {ref!r}")
                        item_ids.append(row["id"])
                    brief_ids = list(args.brief or [])
                written = boards.sync_all(conn, vault, item_ids, brief_ids)
                print(f"synced {len(written)} boards into {vault.base}")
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


def cmd_watch(cfg: Config, args: argparse.Namespace) -> int:
    """One deterministic watcher run (Dagu runs this every 10 minutes)."""
    from agent_os.ai import Claude
    from agent_os.watch import run_watch

    adapters = [a for a in build_adapters(cfg) if a.id == args.source]
    if not adapters:
        print(f"error: source {args.source!r} is not enabled", file=sys.stderr)
        return 2
    asker = Claude(cfg.ai) if cfg.ai.enabled and not args.no_ai else None
    with open_db(cfg.db_path) as conn:
        summary = run_watch(conn, cfg, adapters, asker, watcher=args.source)
    print(summary.line())
    return 0 if summary.ok else 1


def cmd_log(cfg: Config, args: argparse.Namespace) -> int:
    """Export the append-only decision log as JSON Lines."""
    from agent_os.decisions import service
    from agent_os.decisions.brief import normalize_deadline

    since = None
    if args.since:
        try:
            since = normalize_deadline(args.since, cfg.timezone)
        except (ValueError, KeyError):
            print(f"error: --since {args.since!r} is not an ISO 8601 time", file=sys.stderr)
            return 1
    with open_db(cfg.db_path) as conn:
        for entry in service.log_entries(conn, brief_id=args.brief, since=since):
            print(json.dumps(entry, sort_keys=True))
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

    p = sub.add_parser("serve", help="run the dashboard on 127.0.0.1")
    p.add_argument("--port", type=int)

    brief = sub.add_parser("brief", help="decision briefs: file, list, show, decide ...")
    bsub = brief.add_subparsers(dest="brief_command", required=True)
    b = bsub.add_parser("file", help="file a brief from JSON (see skills/decision-brief)")
    b.add_argument("--json", required=True, help="path to the brief JSON, or - for stdin")
    b = bsub.add_parser("list", help="list briefs")
    b.add_argument("--status", choices=["open", "decided", "defaulted", "withdrawn"])
    b.add_argument("--json", action="store_true")
    b = bsub.add_parser("show", help="show one brief")
    b.add_argument("id", type=int)
    b.add_argument("--json", action="store_true")
    b = bsub.add_parser("decide", help="decide an open brief")
    b.add_argument("id", type=int)
    how = b.add_mutually_exclusive_group(required=True)
    how.add_argument("--approve", action="store_true", help="take the recommendation")
    how.add_argument("--pick", metavar="OPTION", help="take another option")
    how.add_argument("--modify", metavar="OPTION", help="take OPTION changed as --note says")
    b.add_argument("--note", help="reason, or the modification (required with --modify)")
    b = bsub.add_parser("outcome", help="record what happened after a decision")
    b.add_argument("id", type=int)
    b.add_argument("--result", required=True, choices=["good", "mixed", "bad", "unknown"])
    b.add_argument("--note")
    b = bsub.add_parser("withdraw", help="withdraw a brief that no longer applies")
    b.add_argument("id", type=int)
    b.add_argument("--reason", required=True)
    b = bsub.add_parser("import", help="open briefs from CI failures and review requests")
    b.add_argument("--event", type=int, help="one event id (default: everything current)")
    bsub.add_parser("expire", help="apply defaults to briefs past their deadline")
    bsub.add_parser("schema", help="print the brief JSON Schema")

    board = sub.add_parser("board", help="whiteboards (JSON Canvas) in the Obsidian vault")
    bdsub = board.add_subparsers(dest="board_command", required=True)
    b = bdsub.add_parser("sync", help="regenerate boards (all open items and briefs by default)")
    b.add_argument("--item", action="append", help="work item id or owner/repo#123")
    b.add_argument("--brief", action="append", type=int, help="brief id")
    b = bdsub.add_parser("open", help="create or refresh a work item's board; print its path")
    b.add_argument("ref", help="work item id or owner/repo#123")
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

    p = sub.add_parser("watch", help="one watcher run: diff, file briefs for new judgment events")
    p.add_argument("source", nargs="?", default="github", choices=["github"])
    p.add_argument("--no-ai", action="store_true", help="use templates only; never wake claude")

    p = sub.add_parser("log", help="export the decision log as JSON Lines")
    p.add_argument("--brief", type=int)
    p.add_argument("--since", help="ISO 8601 time; without an offset it is local time")

    p = sub.add_parser("demo", help="seed a separate data directory with synthetic data")
    p.add_argument("--scenarios", nargs="+", default=["base"], choices=["base", "changed"])
    return parser


COMMANDS = {
    "init": cmd_init,
    "collect": cmd_collect,
    "serve": cmd_serve,
    "brief": cmd_brief,
    "board": cmd_board,
    "card": cmd_card,
    "watch": cmd_watch,
    "log": cmd_log,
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
