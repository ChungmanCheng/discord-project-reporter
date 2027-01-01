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

from . import config, conversation, mirror, state


def parser():
    root = argparse.ArgumentParser(prog="discord-project-reporter", allow_abbrev=False)
    root.add_argument("--home", type=Path, default=Path.home() / ".discord-project-reporter")
    root.add_argument("--env-file", type=Path, help="read an owner-only, literal .env file")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="create a paused, empty private spool")
    commands.add_parser("status", help="inspect consent and last outcomes locally")
    commands.add_parser("prune", help="clean stale records and old spool PNGs without sending")
    configure = commands.add_parser("configure", help="replace approved routes from .env and pause delivery")
    configure.add_argument("--minutes", type=int, required=True)
    configure.add_argument("--confirm-private", action="store_true", required=True)
    configure.add_argument("--screenshots", action="store_true")
    start = commands.add_parser("start", allow_abbrev=False, help="authorize recurring posts for a project")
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
    relay = commands.add_parser("chat-mirror-enable", help="authorize one verified private outbound chat channel")
    relay.add_argument("--minutes", type=int, required=True)
    relay.add_argument("--confirm-private", action="store_true", required=True)
    commands.add_parser("chat-mirror-disable", help="stop only the chat relay")
    commands.add_parser("chat-mirror-status", help="inspect chat relay grant and receipt counts")
    commands.add_parser("chat-mirror-send", help="mirror a single authorized visible text reply from stdin")
    commands.add_parser("chat-mirror-prune", help="prune expired relay receipts without sending")
    chat = commands.add_parser("chat-owner-enable", help="authorize a verified private owner-only conversation")
    chat.add_argument("--minutes", type=int, required=True)
    chat.add_argument("--confirm-private", action="store_true", required=True)
    follow=commands.add_parser("chat-owner-followup", help="send one reviewed follow-up with optional screenshots")
    follow.add_argument("--confirm-private", action="store_true", required=True)
    follow.add_argument("--png", type=Path, action="append", default=[])
    notice=commands.add_parser("chat-owner-notice-enable", help="opt in to ordinary proactive notices in the existing private owner channel")
    notice.add_argument("--confirm-private",action="store_true",required=True)
    for verb in ("chat-owner-notice-status","chat-owner-notice-disable","chat-owner-notice","chat-owner-decision"):
        commands.add_parser(verb)
    for verb in ("chat-owner-status","chat-owner-disable","chat-owner-poll","chat-owner-reply","chat-owner-forward","chat-owner-answer-forwarded","chat-owner-prune"):
        commands.add_parser(verb)
    for verb in ("run-once", "loop"):
        cmd = commands.add_parser(verb)
        cmd.add_argument("--dry-run", action="store_true", help="offline summary without reserving windows")
    return root


def emit(data):
    print(json.dumps(data, sort_keys=True), flush=True)


def run(args):
    command = args.command
    values = config.read_env(args.env_file) if args.env_file else {}
    if args.env_file and command in ("loop", "run-once"):
        os.environ.pop("DISCORD_BOT_TOKEN", None)
        if values.get("DISCORD_BOT_TOKEN"):
            os.environ["DISCORD_BOT_TOKEN"] = values["DISCORD_BOT_TOKEN"]
    home = args.home.absolute()
    if command.startswith("chat-owner-"):
        if command == "chat-owner-notice-status":
            emit(conversation.notice_status(home)); return 0
        if command == "chat-owner-notice-disable":
            conversation.notice_disable(home);emit(conversation.notice_status(home));return 0
        if command == "chat-owner-status":
            emit(conversation.status(home)); return 0
        if command == "chat-owner-disable":
            conversation.disable(home); emit(conversation.status(home)); return 0
        if command == "chat-owner-prune":
            conversation.prune(home); return 0
        ids, token = conversation.settings(values)
        if command == "chat-owner-followup":
            result = conversation.followup(home, ids, token, sys.stdin.buffer.read(conversation.MAX_INPUT+1), args.png)
            emit(result)
            return int(result["status"] != "sent")
        if command == "chat-owner-notice-enable":
            conversation.notice_enable(home,ids,token);emit(conversation.notice_status(home));return 0
        if command == "chat-owner-decision":
            result = conversation.decision_notice(home, ids, token, sys.stdin.buffer.read(conversation.MAX_INPUT + 1))
            emit(result)
            return int(result["status"] != "sent")
        if command == "chat-owner-notice":
            result=conversation.notify(home,ids,token,sys.stdin.buffer.read(conversation.MAX_INPUT+1));emit(result)
            return int(result["status"]!="sent")
        if command == "chat-owner-enable":
            conversation.enable(home,ids,token,args.minutes); emit(conversation.status(home)); return 0
        if command == "chat-owner-poll":
            emit(conversation.poll(home,ids,token)); return 0
        if command in ("chat-owner-reply","chat-owner-forward","chat-owner-answer-forwarded"):
            fn={"chat-owner-reply":conversation.reply,"chat-owner-forward":conversation.forward,"chat-owner-answer-forwarded":conversation.answer_forwarded}[command]
            result=fn(home,ids,token,sys.stdin.buffer.read(conversation.MAX_INPUT+1));emit(result)
            return int(result["status"] not in ("sent","already handled"))
        raise ValueError("unknown conversation command")
    if command.startswith("chat-mirror-"):
        if command == "chat-mirror-status":
            emit(mirror.status(home))
            return 0
        if command == "chat-mirror-prune":
            mirror.prune_if_present(home)
            return 0
        if command == "chat-mirror-disable":
            mirror.disable(home)
            emit(mirror.status(home))
            return 0
        # The relay destination is never accepted from stdin or as a CLI override.
        channel = values.get(config.MIRROR_KEY)
        token = values.get("DISCORD_BOT_TOKEN") if args.env_file else None
        if not channel or not token:
            raise ValueError("explicit private relay configuration required")
        if command == "chat-mirror-enable":
            mirror.enable(home, channel, token, args.minutes)
            emit(mirror.status(home))
            return 0
        if command == "chat-mirror-send":
            result = mirror.send(home, channel, token, sys.stdin.buffer.read(mirror.MAX_INPUT + 1))
            emit(result)
            return int(result["status"] != "sent")
        raise ValueError("unknown relay command")
    with closing(state.connect(home, create=command == "init")) as db:
        if command == "configure":
            state.configure(db, config.routes(values), minutes=args.minutes, images=args.screenshots)
        elif args.env_file and command in ("loop", "run-once") and config.routes(values) != state.routes(db):
            raise ValueError("configuration changed; re-authorize routes before delivery")
        elif command == "start":
            state.control(db, command, args.project, channel=args.channel,
                          minutes=args.minutes, images=args.screenshots)
        elif command in ("pause", "resume", "stop"):
            state.control(db, command, args.project)
        elif command == "publish-status":
            emit(state.ingest(db, home, args.project, sys.stdin.buffer.read(8193)))
            return 0
        elif command == "prune":
            mirror.prune_if_present(home)
            conversation.prune(home)
            emit({"stale_pngs_removed": state.prune(
                db, home, interval_minutes=config.interval_minutes(values) if args.env_file else None)})
            return 0
        elif command in ("run-once", "loop"):
            if not args.dry_run and not os.environ.get("DISCORD_BOT_TOKEN"):
                print("Set DISCORD_BOT_TOKEN for delivery, or use --dry-run.", file=sys.stderr)
                return 2
            next_mirror_prune = 0
            while True:
                if db.execute("SELECT mode FROM control").fetchone()[0] == "stopped":
                    emit("stopped")
                    return 0
                if not args.dry_run:
                    now = int(time.time())
                    state.prune_source_images(home, now)
                    if now >= next_mirror_prune:
                        try:
                            mirror.prune_if_present(home)
                            conversation.prune(home)
                        except (OSError, ValueError, sqlite3.Error):
                            # A broken optional relay must not stop project reports.
                            print("Chat mirror retention check failed.", file=sys.stderr)
                        next_mirror_prune = now + 300
                if args.env_file and config.routes(values) != state.routes(db):
                    raise ValueError("configuration changed; stop and re-authorize")
                results = state.tick(db, args.dry_run, config.routes(values) if args.env_file else None, config.interval_minutes(values))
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
