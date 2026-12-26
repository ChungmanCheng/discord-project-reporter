"""Private spool and control plane. All writers serialize through SQLite."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from . import discord, png

WINDOW = 300
INTERVAL_MINUTES = (5, 10, 15, 30, 60)
RETENTION = 7 * 86400
SLUG = re.compile(r"[a-z][a-z0-9-]{0,39}")
SCHEMA = """
CREATE TABLE control (mode TEXT, cooldown INTEGER DEFAULT 0);
INSERT INTO control(mode) VALUES ('paused');
CREATE TABLE grants (
    project TEXT PRIMARY KEY, channel TEXT, expires INTEGER,
    paused INTEGER, images INTEGER, since INTEGER
);
CREATE TABLE samples (
    project TEXT PRIMARY KEY REFERENCES grants ON DELETE CASCADE,
    observed INTEGER, summary TEXT, captured INTEGER, image BLOB
);
CREATE TABLE deliveries (
    project TEXT, channel TEXT, slot INTEGER, state TEXT,
    attempts INTEGER, receipt TEXT, observed INTEGER,
    PRIMARY KEY(project, channel, slot)
);
"""


def connect(home: Path, create=False):
    if ".." in home.parts or home.absolute() != home.resolve():
        raise ValueError("use a direct path")
    if create:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    png.check_private(home.lstat(), directory=True)
    database = home / "reporter.sqlite3"
    if create:
        os.close(os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    png.check_private(database.lstat())
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            png.check_private((home / (database.name + suffix)).lstat())
        except FileNotFoundError:
            pass
    db = sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA secure_delete=ON")
    db.execute("PRAGMA synchronous=FULL")
    if create:
        db.executescript("BEGIN IMMEDIATE;" + SCHEMA + "COMMIT;")
    return db


@contextmanager
def transaction(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        yield


def grant(db, project):
    if not SLUG.fullmatch(project):
        raise ValueError("invalid project")
    row = db.execute("SELECT * FROM grants WHERE project=?", (project,)).fetchone()
    if row is None:
        raise ValueError("unknown project")
    return row


def control(db, command, project=None, *, channel=None, minutes=0, images=False):
    with transaction(db):
        now = int(time.time())
        if command == "start":
            if (not project or not SLUG.fullmatch(project) or not discord.CHANNEL.fullmatch(channel)
                    or not 5 <= minutes <= 10080):
                raise ValueError("invalid grant")
            db.execute("DELETE FROM grants WHERE project=?", (project,))
            db.execute("INSERT INTO grants VALUES (?,?,?,0,?,?)",
                       (project, channel, now + minutes * 60, images, now))
            db.execute("UPDATE control SET mode='paused' WHERE mode='stopped'")
        elif project:
            row = grant(db, project)
            if command == "stop":
                db.execute("DELETE FROM grants WHERE project=?", (project,))
            elif command == "pause" or row["expires"] > now:
                db.execute("UPDATE grants SET paused=? WHERE project=?", (command == "pause", project))
            else:
                raise ValueError("expired")
        elif command == "stop":
            db.execute("DELETE FROM grants")
            db.execute("UPDATE control SET mode='stopped'")
        elif command in ("pause", "resume"):
            db.execute("UPDATE control SET mode=? WHERE mode!='stopped'",
                       ("active" if command == "resume" else "paused",))


def routes(db):
    return {row["project"]: row["channel"] for row in db.execute("SELECT project,channel FROM grants")}


def configure(db, destinations, *, minutes, images=False):
    """Explicitly replace the complete route set, atomically, while paused."""
    if not destinations or not 5 <= minutes <= 10080 or any(
            not SLUG.fullmatch(project) or not discord.CHANNEL.fullmatch(channel)
            for project, channel in destinations.items()):
        raise ValueError("invalid routes")
    now = int(time.time())
    with transaction(db):
        db.execute("UPDATE control SET mode='paused'")
        db.execute("DELETE FROM grants")
        db.executemany("INSERT INTO grants VALUES (?,?,?,0,?,?)", (
            (project, channel, now + 60 * minutes, images, now)
            for project, channel in destinations.items()))


def timestamp(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("use UTC")
    return int(datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())


def utc(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def distinct_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate status field")
    return fields


def ingest(db, home, project, raw):
    if len(raw) > 8192:
        raise ValueError("status too large")
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=distinct_fields)
    if type(data) is not dict or set(data) not in (
            {"observed_at", "summary"}, {"observed_at", "summary", "captured_at"},
            {"observed_at", "summary", "historical_capture_at"}):
        raise ValueError("invalid fields")
    summary = data["summary"]
    if (not isinstance(summary, str) or not summary.strip() or len(summary) > 850
            or any(not c.isprintable() for c in summary)
            or os.environ.get("DISCORD_BOT_TOKEN") and os.environ["DISCORD_BOT_TOKEN"] in summary):
        raise ValueError("unsafe summary")
    observed = timestamp(data["observed_at"])
    historical = "historical_capture_at" in data
    captured = timestamp(data["historical_capture_at"] if historical else data["captured_at"]) if historical or "captured_at" in data else None
    image = None
    with transaction(db):
        now = int(time.time())
        row = grant(db, project)
        previous = db.execute("SELECT observed FROM samples WHERE project=?", (project,)).fetchone()
        if (now >= row["expires"] or observed < row["since"] or not 0 <= now - observed < WINDOW
                or previous and observed <= previous[0]):
            raise ValueError("expired, stale or out of order")
        if captured is not None:
            if not row["images"] or captured > observed:
                raise ValueError("image not authorized or future")
            if historical:
                if not WINDOW <= observed - captured or not 0 <= now - captured < RETENTION:
                    raise ValueError("historical evidence must be five minutes to seven days old")
                image = png.screenshot(home, project, now - RETENTION + 1, now)
            elif captured >= row["since"] and now - captured < WINDOW:
                earliest = max(row["since"], now - WINDOW + 1)
                image = png.screenshot(home, project, earliest, now)
        db.execute("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?)",
                   (project, observed, summary, captured, image))
    return "accepted with image" if image else "accepted text"


def cadence_seconds(interval_minutes):
    if interval_minutes not in INTERVAL_MINUTES:
        raise ValueError("unsupported interval")
    return interval_minutes * 60


def cleanup(db, now, interval_minutes=5):
    cadence = cadence_seconds(interval_minutes)
    # Intake freshness is always five minutes. An accepted, undelivered sample
    # can wait for its configured posting boundary without becoming a new
    # observation. Keep terminally consumed samples at most the original window;
    # a pending reservation may still receive a definite rate-limit response.
    db.execute(
        """DELETE FROM samples WHERE observed<=? OR project IN
           (SELECT project FROM grants WHERE expires<=?)
           OR (observed<=? AND EXISTS (
               SELECT 1 FROM deliveries d JOIN grants g
                   ON g.project=d.project AND g.channel=d.channel
               WHERE d.project=samples.project AND d.observed=samples.observed
                   AND d.state IN ('sent','uncertain')
           ))""", (now - cadence, now, now - WINDOW))
    # A screenshot accepted while fresh can cross the five-minute boundary
    # before the reporting slot. Keep its original timestamp, label historical.
    db.execute("UPDATE samples SET image=NULL WHERE image IS NOT NULL AND captured<=?",
               (now - RETENTION,))
    db.execute("DELETE FROM deliveries WHERE slot<=?", ((now - RETENTION) // WINDOW,))


def prune_source_images(home: Path, now: int):
    """Only stale regular project PNGs in the dedicated reporter spool."""
    png.check_private(home.lstat(), directory=True)
    removed = 0
    for path in home.iterdir():
        if path.suffix != ".png" or not SLUG.fullmatch(path.stem):
            continue
        try:
            info = path.lstat()
            png.check_private(info)
            if info.st_mtime > now - RETENTION:
                continue
            # Do not delete an atomically replaced or modified file observed earlier.
            current = path.lstat()
            if (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size) != (
                    current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size):
                continue
            png.check_private(current)
            path.unlink()
            removed += 1
        except (FileNotFoundError, ValueError):
            continue
    return removed


def prune(db, home: Path, now: int | None = None, interval_minutes=None):
    """Offline retention maintenance, no token, network or post reservation."""
    if now is None:
        now = int(time.time())
    # Without the schedule configuration, do not delete a queued longer-slot
    # sample prematurely; still always enforce the maximum bounded cadence.
    with transaction(db):
        cleanup(db, now, max(INTERVAL_MINUTES) if interval_minutes is None else interval_minutes)
    return prune_source_images(home, now)


def reserve(db, project, now, dry, expected_routes=None, interval_minutes=5):
    """Commit a durable reservation before making any network call."""
    cadence = cadence_seconds(interval_minutes)
    with transaction(db):
        mode, cooldown = db.execute("SELECT * FROM control").fetchone()
        row = db.execute("SELECT * FROM grants WHERE project=?", (project,)).fetchone()
        if mode != "active" or not row or row["paused"] or row["expires"] <= now:
            return "disabled"
        channel = row["channel"]
        if expected_routes is not None and expected_routes.get(project) != channel:
            return "blocked"
        # Slot remains expressed in five-minute UTC units for existing ledger retention.
        key = (project, channel, (now // cadence) * (cadence // WINDOW))
        prior = db.execute("SELECT state, attempts FROM deliveries WHERE project=? AND channel=? AND slot=?",
                           key).fetchone()
        if prior and (prior["state"] != "limited" or prior["attempts"] >= 2):
            return "already reserved"
        if now < cooldown:
            return "cooldown"
        sample = db.execute("SELECT * FROM samples WHERE project=?", (project,)).fetchone()
        image = observed = None
        if sample and 0 <= now - sample["observed"] < cadence:
            observed = sample["observed"]
            seen = db.execute("SELECT 1 FROM deliveries WHERE project=? AND channel=? AND observed=? "
                              "AND state IN ('sent','pending','uncertain')", (project, channel, observed)).fetchone()
            if not seen:
                content = f"{project} · {utc(observed)}\n{sample['summary']}"
                if row["images"] and sample["image"]:
                    historical = now - sample["captured"] >= WINDOW
                    if 0 <= now - sample["captured"] < RETENTION:
                        image = sample["image"]
                        label = "Historical QA screenshot" if historical else "Screenshot"
                        content += f"\n{label} · {utc(sample['captured'])}"
            else:
                observed = None
        if observed is None:
            content = f"{project} · {utc(now)}\nNo new status in this window."
        if dry:
            return "preview with PNG" if image else "preview text"
        attempts = 1 if prior is None else prior["attempts"] + 1
        db.execute("INSERT OR REPLACE INTO deliveries VALUES (?,?,?,'pending',?,NULL,?)",
                   (*key, attempts, observed))
        nonce = hashlib.sha256(f"{project}:{channel}:{key[2]}".encode()).hexdigest()[:24]
        return key, content, nonce, image


def tick(db, dry=False, expected_routes=None, interval_minutes=5):
    token = os.environ.get("DISCORD_BOT_TOKEN")
    if not dry and not token:
        raise ValueError("token required")
    if not dry:
        with transaction(db):
            cleanup(db, int(time.time()), interval_minutes)
    results = {}
    for project, in db.execute("SELECT project FROM grants ORDER BY project").fetchall():
        item = reserve(db, project, int(time.time()), dry, expected_routes, interval_minutes)
        if isinstance(item, str):
            results[project] = item
            continue
        key, content, nonce, image = item
        try:
            state, detail = discord.send(key[1], content, nonce, image, token)
        except Exception:
            # Exceptions can contain request headers and bodies. Never print them.
            state, detail = "uncertain", None
        with transaction(db):
            if state == "limited":
                db.execute("UPDATE control SET cooldown=max(cooldown,?)", (int(time.time()) + detail + 1,))
            db.execute("UPDATE deliveries SET state=?, receipt=? WHERE project=? AND channel=? AND slot=?",
                       (state, detail if state == "sent" else None, *key))
        results[project] = state
    return results


def status(db):
    mode, cooldown = db.execute("SELECT * FROM control").fetchone()
    projects = []
    for row in db.execute("SELECT * FROM grants ORDER BY project"):
        recent = db.execute("SELECT state,slot,receipt FROM deliveries WHERE project=? AND channel=? "
                            "ORDER BY slot DESC LIMIT 1", (row["project"], row["channel"])).fetchone()
        projects.append({"project": row["project"], "channel": row["channel"],
                         "expires": utc(row["expires"]), "paused": bool(row["paused"]),
                         "screenshots": bool(row["images"]), "expired": row["expires"] <= time.time(),
                         "last": dict(recent) if recent else None})
    return {"mode": mode, "cooldown_until": utc(cooldown) if cooldown > time.time() else None,
            "projects": projects}
