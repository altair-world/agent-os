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
    from agent_os.collect import collect_source
    from agent_os.demo import FakeGh
    from agent_os.sources.github import GitHubSource

    with open_db(cfg.db_path) as conn:
        for name in args.scenarios:
            summary = collect_source(conn, GitHubSource(cfg.github, runner=FakeGh(name)))
            print(f"[{name}] {summary.line()}")
    print(f"demo data in {cfg.home}; view with: agent-os --home {cfg.home} serve")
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

    p = sub.add_parser("demo", help="seed a separate data directory with synthetic data")
    p.add_argument("--scenarios", nargs="+", default=["base"], choices=["base", "changed"])
    return parser


COMMANDS = {
    "init": cmd_init,
    "collect": cmd_collect,
    "serve": cmd_serve,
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
