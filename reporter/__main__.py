"""Command line entry point for discord-project-reporter."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import zlib

from . import state


def parser():
    root = argparse.ArgumentParser(prog="discord-project-reporter", allow_abbrev=False)
    root.add_argument("--home", type=Path, default=Path.home() / ".discord-project-reporter")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create a paused, empty private spool")
    commands.add_parser("status", help="inspect consent and last outcomes locally")
    commands.add_parser("prune", help="clean stale records and old spool PNGs without sending")
    start = commands.add_parser("start", allow_abbrev=False, help="authorize five-minute posts for a project")
    start.add_argument("project")
    start.add_argument("--channel", required=True)
    start.add_argument("--minutes", type=int, required=True, help="5 to 10080 minutes")
    start.add_argument("--confirm-private", action="store_true", required=True,
                       help="confirm the channel audience and consent to recurring posts")
    start.add_argument("--screenshots", action="store_true", help="also consent to project PNGs")
    for verb in ("pause", "resume", "stop"):
        cmd = commands.add_parser(verb, help="apply to one project or globally if omitted")
        cmd.add_argument("project", nargs="?")
    publish = commands.add_parser("publish-status", help="ingest a JSON object from stdin")
    publish.add_argument("project")
    for verb in ("run-once", "loop"):
        cmd = commands.add_parser(verb)
        cmd.add_argument("--dry-run", action="store_true", help="offline summary without reserving windows")
    return root


def emit(data):
    print(json.dumps(data, sort_keys=True), flush=True)


def run(args):
    command = args.command
    home = args.home.absolute()
    with closing(state.connect(home, create=command == "init")) as db:
        if command == "start":
            state.control(db, command, args.project, channel=args.channel,
                          minutes=args.minutes, images=args.screenshots)
        elif command in ("pause", "resume", "stop"):
            state.control(db, command, args.project)
        elif command == "publish-status":
            emit(state.ingest(db, home, args.project, sys.stdin.buffer.read(8193)))
            return 0
        elif command == "prune":
            emit({"stale_pngs_removed": state.prune(db, home)})
            return 0
        elif command in ("run-once", "loop"):
            if not args.dry_run and not os.environ.get("DISCORD_BOT_TOKEN"):
                print("Set DISCORD_BOT_TOKEN for delivery, or use --dry-run.", file=sys.stderr)
                return 2
            while True:
                if db.execute("SELECT mode FROM control").fetchone()[0] == "stopped":
                    emit("stopped")
                    return 0
                if not args.dry_run:
                    state.prune_source_images(home, int(time.time()))
                results = state.tick(db, args.dry_run)
                if command == "run-once":
                    emit(results)
                    return int(bool({"uncertain", "blocked", "rejected", "limited", "cooldown"}
                                    .intersection(results.values())))
                changed = {k: v for k, v in results.items() if v not in
                           ("disabled", "already reserved", "cooldown")}
                if changed:
                    emit(changed)
                time.sleep(5)
        emit(state.status(db))
    return 0


def main(argv=None):
    os.umask(0o077)
    args = parser().parse_args(argv)
    try:
        return run(args)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, sqlite3.Error, zlib.error, OverflowError, RecursionError, RuntimeError):
        print("Operation failed. Check private file modes, project grant, times, input and spool.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
