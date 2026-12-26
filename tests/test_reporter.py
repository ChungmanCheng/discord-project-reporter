"""All delivery tests replace HTTPSConnection. No network or real tokens."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zlib

from examples.synthetic import chunk, make_png
from reporter import discord, png, state
from reporter.__main__ import main

CHANNEL = "1" * 18
RECEIPT = "2" * 18
TOKEN = "synthetic-test-value"


class ReporterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve() / "spool"
        self.image = self.home / "demo.png"
        self.now = 300 * 6000000
        patches = [patch.dict(os.environ, DISCORD_BOT_TOKEN=TOKEN),
                   patch("time.time", side_effect=lambda: self.now),
                   patch("http.client.HTTPSConnection")]
        for item in patches:
            self.http = item.start()
            self.addCleanup(item.stop)
        self.conn = self.http.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = json.dumps({"id": RECEIPT, "channel_id": CHANNEL}).encode()
        self.response.getheader.return_value = None
        self.db = state.connect(self.home, create=True)
        self.addCleanup(lambda: self.db.close())
        self.start()
        state.control(self.db, "resume")

    def start(self, project="demo", images=True, minutes=60):
        state.control(self.db, "start", project, channel=CHANNEL, images=images, minutes=minutes)

    def ingest(self, **extra):
        data = {"observed_at": state.utc(self.now), "summary": "Synthetic completed step", **extra}
        return state.ingest(self.db, self.home, "demo", json.dumps(data).encode())

    def write(self, data):
        self.image.write_bytes(data)
        self.image.chmod(0o600)
        os.utime(self.image, (self.now, self.now))

    def tick(self, dry=False):
        return state.tick(self.db, dry)["demo"]

    def test_fifteen_minute_cadence_preserves_five_minute_ledger_units(self):
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.now += 300
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "already reserved")
        self.now += 300
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "already reserved")
        self.now += 300
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        slots = [r[0] for r in self.db.execute("SELECT slot FROM deliveries ORDER BY slot")]
        self.assertEqual(slots, [6000000,6000003])
        self.assertEqual(self.http.call_count, 2)

    def test_accepted_status_survives_until_fifteen_minute_boundary(self):
        self.now = state.timestamp("2026-12-26T13:00:00Z")
        self.start()
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.now = state.timestamp("2026-12-26T13:09:42Z")
        self.write(make_png())
        original = state.utc(self.now)
        self.assertEqual(self.ingest(captured_at=original), "accepted with image")
        self.now += 300
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "already reserved")
        self.now = state.timestamp("2026-12-26T13:15:00Z")
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        body = self.conn.request.call_args.args[2]
        self.assertIn(b"Synthetic completed step", body)
        self.assertIn(original.encode(), body)
        self.assertIn(b"Historical QA screenshot", body)
        self.assertNotIn(b"No new status", body)

    def test_exact_delivery_cadence_cutoff_and_intake_unchanged(self):
        self.now = state.timestamp("2026-12-26T13:00:00Z")
        self.start()
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.ingest()
        self.now += 300
        with self.assertRaises(ValueError):
            self.ingest(observed_at=state.utc(self.now - 300))
        self.now += 599
        self.assertEqual(state.reserve(self.db, "demo", self.now, True, interval_minutes=15),
                         "already reserved")
        # A sample aged exactly 900 seconds is stale at the next slot.
        self.now += 1
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.assertIn(b"No new status", self.conn.request.call_args.args[2])

    def test_fifteen_minute_near_cutoff_and_five_minute_default(self):
        self.now = state.timestamp("2026-12-26T13:00:00Z")
        self.start()
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.now += 1
        self.ingest()
        self.now += 899
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.assertIn(b"Synthetic completed step", self.conn.request.call_args.args[2])
        self.now += 900
        self.start()
        self.assertEqual(self.tick(), "sent")
        self.ingest()
        self.now += 300
        self.assertEqual(self.tick(), "sent")
        self.assertIn(b"No new status", self.conn.request.call_args.args[2])

    def test_same_accepted_status_never_resent_across_long_slots(self):
        self.now = state.timestamp("2026-12-26T13:14:59Z")
        self.start()
        self.ingest()
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.now += 1
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.assertIn(b"No new status", self.conn.request.call_args.args[2])
        self.assertNotIn(b"Synthetic completed step", self.conn.request.call_args.args[2])
        self.now += 300
        with state.transaction(self.db):
            state.cleanup(self.db, self.now, 15)
        self.assertIsNone(self.db.execute("SELECT observed FROM samples").fetchone())

    def test_uncertain_and_pending_long_slot_are_never_resent(self):
        self.now = state.timestamp("2026-12-26T13:14:58Z")
        self.start()
        self.ingest()
        self.conn.request.side_effect = TimeoutError("synthetic")
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "uncertain")
        self.conn.request.side_effect = None
        self.now += 2
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.assertIn(b"No new status", self.conn.request.call_args.args[2])
        self.now = state.timestamp("2026-12-26T13:44:59Z")
        self.start()
        self.ingest()
        self.assertIsInstance(state.reserve(self.db, "demo", self.now, False, interval_minutes=15), tuple)
        self.now += 1
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.assertIn(b"No new status", self.conn.request.call_args.args[2])

    def test_limited_retry_same_slot_can_use_accepted_long_cadence(self):
        self.now = state.timestamp("2026-12-26T13:00:00Z")
        self.start()
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.now = state.timestamp("2026-12-26T13:09:59Z")
        self.ingest()
        self.now = state.timestamp("2026-12-26T13:15:00Z")
        self.response.status = 429
        self.response.getheader.return_value = "2"
        self.response.read.return_value = b'{"retry_after": 3}'
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "limited")
        before = json.loads(self.conn.request.call_args.args[2])
        self.now += 5
        self.response.status = 200
        self.response.read.return_value = json.dumps({"id": RECEIPT, "channel_id": CHANNEL}).encode()
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        after = json.loads(self.conn.request.call_args.args[2])
        self.assertEqual(before["nonce"], after["nonce"])
        self.assertIn("Synthetic completed step", after["content"])
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "already reserved")

    def test_long_cadence_preserves_capture_retention_and_prune_config(self):
        self.now = state.timestamp("2026-12-26T13:09:42Z")
        self.start()
        self.write(make_png())
        self.ingest(historical_capture_at=state.utc(self.now - state.RETENTION + 100))
        self.now += 318
        state.prune(self.db, self.home, self.now, 15)
        row = self.db.execute("SELECT * FROM samples").fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(row["image"])
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.assertIn(b"Synthetic completed step", self.conn.request.call_args.args[2])
        self.assertNotIn(b"Historical QA screenshot", self.conn.request.call_args.args[2])
        self.start()
        self.ingest()
        self.now += 300
        state.prune(self.db, self.home, self.now)  # unknown config: bounded max
        self.assertIsNotNone(self.db.execute("SELECT * FROM samples").fetchone())
        state.prune(self.db, self.home, self.now, 5)
        self.assertIsNone(self.db.execute("SELECT * FROM samples").fetchone())

    def test_long_wait_does_not_bypass_pause_expiry_route_or_image_consent(self):
        self.now = state.timestamp("2026-12-26T13:09:42Z")
        self.start(minutes=5)
        self.ingest()
        self.now += 318
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "disabled")
        self.assertIsNone(self.db.execute("SELECT * FROM samples").fetchone())
        self.start()
        self.write(make_png())
        self.ingest(captured_at=state.utc(self.now))
        self.now += 301
        state.control(self.db, "pause", "demo")
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "disabled")
        state.control(self.db, "resume", "demo")
        self.assertEqual(state.tick(self.db, expected_routes={"demo": "3"*18},
                                    interval_minutes=15)["demo"], "blocked")
        self.http.assert_not_called()
        # Reauthorization clears the sample; no old image can follow a changed grant.
        self.start(images=False)
        self.assertIsNone(self.db.execute("SELECT * FROM samples").fetchone())
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.assertNotIn(png.MAGIC,self.conn.request.call_args.args[2])
        self.assertIn(b"No new status",self.conn.request.call_args.args[2])

    def test_offline_prune_before_fifteen_minute_slot_preserves_actual_times(self):
        self.now = state.timestamp("2026-12-26T13:00:00Z")
        self.start()
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.now = state.timestamp("2026-12-26T13:09:40Z")
        self.write(make_png())
        captured = state.utc(self.now)
        observed = "2026-12-26T13:09:42Z"
        self.now = state.timestamp("2026-12-26T13:10:00Z")
        self.assertEqual(self.ingest(captured_at=captured, observed_at=observed), "accepted with image")
        self.now = state.timestamp("2026-12-26T13:14:59Z")
        env_file = Path(self.tmp.name) / "schedule.env"
        env_file.write_text("DISCORD_REPORT_INTERVAL_MINUTES=15\n")
        env_file.chmod(0o600)
        with patch.dict(os.environ, {}, clear=True), patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(main(["--home", str(self.home), "prune"]), 0)
            self.assertEqual(main(["--home", str(self.home), "--env-file", str(env_file), "prune"]), 0)
        self.conn.request.assert_called_once()
        self.assertIsNotNone(self.db.execute("SELECT observed FROM samples").fetchone())
        self.now += 1
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        body = self.conn.request.call_args.args[2]
        self.assertIn(observed.encode(), body)
        self.assertIn(b"Historical QA screenshot", body)
        self.assertIn(captured.encode(), body)
        self.assertIn(b"Synthetic completed step", body)
        self.assertIn(png.MAGIC, body)
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "already reserved")
        self.now += 900
        self.assertEqual(state.tick(self.db, interval_minutes=15)["demo"], "sent")
        self.assertIn(b"No new status", self.conn.request.call_args.args[2])
        self.assertNotIn(observed.encode(), self.conn.request.call_args.args[2])

    def test_explicit_historical_evidence_is_labeled_and_bounded(self):
        self.write(make_png())
        original = state.utc(self.now - 600)
        self.assertEqual(self.ingest(historical_capture_at=original), "accepted with image")
        self.assertEqual(self.tick(), "sent")
        body = self.conn.request.call_args.args[2]
        self.assertIn(b"Historical QA screenshot", body)
        self.assertIn(original.encode(), body)
        self.now += 1
        for age in (100, state.RETENTION, state.RETENTION + 1):
            with self.assertRaises(ValueError):
                self.ingest(historical_capture_at=state.utc(self.now-age))
        self.assertEqual(self.ingest(captured_at=state.utc(self.now-600)), "accepted text")

    def test_default_paused_expiry_and_stopped(self):
        another = state.connect(self.home / "second", create=True)
        try:
            self.assertEqual(state.status(another)["mode"], "paused")
            self.assertEqual(state.status(another)["projects"], [])
            with self.assertRaises(FileExistsError):
                state.connect(self.home / "second", create=True)
        finally:
            another.close()
        for project in ("demo", None):
            state.control(self.db, "pause", project)
            self.assertEqual(self.tick(), "disabled")
            state.control(self.db, "resume", project)
        self.now += 3600
        self.assertEqual(self.tick(), "disabled")
        with self.assertRaises(ValueError):
            state.control(self.db, "resume", "demo")
        state.control(self.db, "stop")
        self.assertEqual(state.status(self.db)["mode"], "stopped")
        self.start()
        self.assertEqual(self.tick(), "disabled")
        self.http.assert_not_called()

    def test_overrides_unknown_project_and_consent(self):
        for extra in ({"channel": CHANNEL}, {"channel_id": CHANNEL}, {"path": "/tmp/x"},
                      {"project": "other"}, {"summary": TOKEN}, {"observed_at": state.utc(self.now+1)}):
            with self.assertRaises(ValueError):
                self.ingest(**extra)
        for bad in ("../other", "X", "demo.png"):
            with self.assertRaises(ValueError):
                self.start(bad)
        self.start(images=False)
        with self.assertRaises(ValueError):
            self.ingest(captured_at=state.utc(self.now))
        with self.assertRaises(ValueError):
            state.ingest(self.db, self.home, "missing", b'{"summary":"hi","observed_at":"2026-01-01T00:00:00Z"}')
        self.http.assert_not_called()

    def test_dry_then_multipart_receipt_idempotency_and_restart(self):
        self.write(make_png())
        self.ingest(captured_at=state.utc(self.now))
        self.assertEqual(self.tick(dry=True), "preview with PNG")
        self.http.assert_not_called()
        self.assertEqual(self.tick(), "sent")
        self.http.assert_called_once_with("discord.com", timeout=10)
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", f"/api/v10/channels/{CHANNEL}/messages"))
        self.assertEqual(headers["Authorization"], "Bot " + TOKEN)
        self.assertIn(b'name="files[0]"', body)
        self.assertIn(make_png(), body)
        self.assertNotIn(TOKEN.encode(), body)
        payload = json.loads(body.split(b"\r\n\r\n")[1].split(b"\r\n")[0])
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        self.assertTrue(payload["enforce_nonce"])
        self.assertEqual(len(payload["nonce"]), 24)
        self.db.close()
        self.db = state.connect(self.home)
        self.assertEqual(self.tick(), "already reserved")
        self.conn.request.assert_called_once()
        self.assertEqual(state.status(self.db)["projects"][0]["last"]["receipt"], RECEIPT)
        self.now += 300
        self.assertEqual(self.tick(), "sent")
        self.assertIn(b"No new status", self.conn.request.call_args.args[2])
        self.assertNotIn(b"Synthetic completed", self.conn.request.call_args.args[2])

    def test_pre_send_crash(self):
        state.reserve(self.db, "demo", self.now, False)
        self.db.close()
        self.db = state.connect(self.home)
        self.assertEqual(self.tick(), "already reserved")
        self.http.assert_not_called()

    def test_timeout_redaction_and_no_retry(self):
        self.ingest()
        self.conn.request.side_effect = TimeoutError(TOKEN)
        with patch("sys.stdout", new_callable=io.StringIO) as out, patch("sys.stderr", new_callable=io.StringIO) as err:
            self.assertEqual(main(["--home", str(self.home), "run-once"]), 1)
            self.assertIn("uncertain", out.getvalue())
            self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        self.assertEqual(self.tick(), "already reserved")
        self.conn.request.assert_called_once()
        self.assertNotIn(TOKEN.encode(), (self.home / "reporter.sqlite3").read_bytes())

    def test_wrong_receipt_redirect_and_server_error(self):
        for code in (200, 302, 503):
            self.response.status = code
            self.response.read.return_value = b'{"channel_id":"wrong"}'
            self.assertEqual(self.tick(), "uncertain")
            self.assertEqual(self.tick(), "already reserved")
            self.now += 300
        self.assertEqual(self.conn.request.call_count, 3)

    def test_rate_limit_global_cooldown_and_bounded_retry(self):
        self.start("other")
        self.response.status = 429
        self.response.getheader.return_value = "2"
        self.response.read.return_value = b'{"retry_after": 4.1}'
        self.assertEqual(state.tick(self.db), {"demo": "limited", "other": "cooldown"})
        original = json.loads(self.conn.request.call_args.args[2])["nonce"]
        self.now += 5
        self.assertEqual(self.tick(), "cooldown")
        self.now += 1
        self.assertEqual(self.tick(), "limited")
        self.assertEqual(original, json.loads(self.conn.request.call_args.args[2])["nonce"])
        self.now += 6
        self.assertEqual(self.tick(), "already reserved")
        self.assertEqual(discord.retry_delay(None, b"bad"), 60)

    def test_stale_status_and_image(self):
        self.write(make_png())
        first = state.utc(self.now)
        self.now += 301
        with self.assertRaises(ValueError):
            self.ingest(observed_at=first)
        self.assertEqual(self.ingest(captured_at=first), "accepted text")
        self.assertEqual(self.tick(), "sent")
        self.assertNotIn(png.MAGIC, self.conn.request.call_args.args[2])
        with self.assertRaises(ValueError):
            self.ingest()

    def test_accepted_fresh_image_crossing_boundary_is_historical_at_delivery(self):
        self.write(make_png())
        first = state.utc(self.now)
        self.now += 200
        self.assertEqual(self.ingest(captured_at=first), "accepted with image")
        self.now += 110
        self.assertEqual(self.tick(), "sent")
        body = self.conn.request.call_args.args[2]
        self.assertIn(b"Synthetic completed", body)
        self.assertIn(png.MAGIC, body)
        self.assertIn(b"Historical QA screenshot", body)
        self.assertIn(first.encode(), body)

    def test_symlink_permissions_oversize_and_corruption(self):
        self.image.symlink_to(self.home / "reporter.sqlite3")
        with self.assertRaises(OSError):
            self.ingest(captured_at=state.utc(self.now))
        self.image.unlink()
        for value in (b"X" * (png.LIMIT+1), b"not a png", make_png()[:-1], make_png()+b"tail"):
            self.write(value)
            with self.assertRaises(ValueError):
                self.ingest(captured_at=state.utc(self.now))
        self.write(make_png())
        self.image.chmod(0o644)
        with self.assertRaises(ValueError):
            self.ingest(captured_at=state.utc(self.now))
        self.http.assert_not_called()

    def test_png_metadata_and_expansion(self):
        image = make_png()
        private = image[:33] + chunk(b"tEXt", b"note\0private") + image[33:]
        self.assertEqual(png.clean_png(private), image)
        bad = image[:33] + chunk(b"IDAT", zlib.compress(b"x"*500000)) + image[-12:]
        with self.assertRaises(ValueError):
            png.clean_png(bad)

    def test_spool_protection(self):
        link = self.home.parent / "alias"
        link.symlink_to(self.home)
        with self.assertRaises(ValueError):
            state.connect(link)
        self.home.chmod(0o755)
        with self.assertRaises(ValueError):
            state.connect(self.home)

    def test_missing_token_and_offline_loop(self):
        del os.environ["DISCORD_BOT_TOKEN"]
        self.assertEqual(self.tick(True), "preview text")
        with self.assertRaises(ValueError):
            self.tick()
        with patch("time.sleep", side_effect=lambda _: state.control(self.db, "stop")), \
                patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(main(["--home", str(self.home), "loop", "--dry-run"]), 0)
        self.http.assert_not_called()

    def test_old_file_with_new_claim_and_duplicate_field(self):
        self.write(make_png())
        self.now += 301
        self.assertEqual(self.ingest(captured_at=state.utc(self.now)), "accepted text")
        with self.assertRaises(ValueError):
            state.ingest(self.db, self.home, "demo", b'{"summary":"one","summary":"two"}')

    def test_separate_channels_and_revoke(self):
        state.control(self.db, "start", "second", channel="3"*18, minutes=20)
        self.ingest()
        self.assertEqual(state.tick(self.db, True), {"demo": "preview text", "second": "preview text"})
        state.control(self.db, "stop", "demo")
        self.assertEqual(self.db.execute("SELECT count(*) FROM samples").fetchone()[0], 0)
        self.assertEqual(state.tick(self.db, True), {"second": "preview text"})
        self.http.assert_not_called()

    def test_repeated_sample_never_reposted_and_no_backfill(self):
        self.now += 295
        self.ingest()
        self.assertEqual(self.tick(), "sent")
        self.now += 5
        self.assertEqual(self.tick(), "sent")
        self.assertNotIn(b"Synthetic completed", self.conn.request.call_args.args[2])
        self.now += 1200
        self.assertEqual(self.tick(), "sent")
        self.assertEqual(self.conn.request.call_count, 3)

    def test_success_after_rate_limit(self):
        self.response.status = 429
        self.response.read.return_value = b'{"retry_after":1}'
        self.assertEqual(self.tick(), "limited")
        self.response.status = 200
        self.response.read.return_value = json.dumps({"id": RECEIPT, "channel_id": CHANNEL}).encode()
        self.now += 3
        self.assertEqual(self.tick(), "sent")
        self.assertEqual(self.tick(), "already reserved")
        self.assertEqual(self.conn.request.call_count, 2)

    def test_explicit_rejection_skips_window(self):
        self.response.status = 403
        self.assertEqual(self.tick(), "rejected")
        self.assertEqual(self.tick(), "already reserved")
        self.conn.request.assert_called_once()

    def test_delivery_records_pruned_at_seven_days(self):
        now_slot = self.now // state.WINDOW
        cutoff = now_slot - 7 * 86400 // state.WINDOW
        for slot in (cutoff - 1, cutoff, cutoff + 1):
            self.db.execute("INSERT INTO deliveries VALUES (?,?,?,'sent',1,?,NULL)",
                            ("demo", CHANNEL, slot, RECEIPT))
        with state.transaction(self.db):
            state.cleanup(self.db, self.now)
        rows = self.db.execute("SELECT slot FROM deliveries ORDER BY slot").fetchall()
        self.assertEqual([r[0] for r in rows], [cutoff + 1])
        self.http.assert_not_called()

    def test_offline_prune_only_removes_stale_private_spool_pngs(self):
        old = self.home / "old-project.png"
        old.write_bytes(make_png()); old.chmod(0o600)
        os.utime(old, (self.now - state.RETENTION, self.now - state.RETENTION))
        self.write(make_png())
        other = self.home / "notes.txt"
        other.write_text("unrelated")
        os.utime(other, (self.now - state.RETENTION, self.now - state.RETENTION))
        outside = Path(self.tmp.name) / "outside.png"
        outside.write_bytes(make_png()); outside.chmod(0o600)
        os.utime(outside, (self.now - state.RETENTION, self.now - state.RETENTION))
        link = self.home / "linked.png"; link.symlink_to(outside)
        cutoff = (self.now - state.RETENTION) // state.WINDOW
        self.db.execute("INSERT INTO deliveries VALUES (?,?,?,'sent',1,?,NULL)",
                        ("demo", CHANNEL, cutoff, RECEIPT))
        self.assertEqual(state.prune(self.db, self.home, self.now), 1)
        self.assertFalse(old.exists())
        self.assertTrue(self.image.exists())
        self.assertTrue(other.exists())
        self.assertTrue(link.is_symlink())
        self.assertTrue(outside.exists())
        self.assertEqual(self.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)
        self.http.assert_not_called()

    def test_concurrent_workers_reserve_only_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        gate = Barrier(2)

        def worker():
            db = state.connect(self.home)
            try:
                gate.wait(timeout=5)
                return state.tick(db)["demo"]
            finally:
                db.close()

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: worker(), range(2)))
        self.assertCountEqual(results, ["already reserved", "sent"])
        self.conn.request.assert_called_once()
