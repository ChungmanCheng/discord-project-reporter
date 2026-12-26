from contextlib import closing, redirect_stdout, redirect_stderr
import io
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from reporter import config, state
from reporter.__main__ import main


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve() / 'spool'
        self.env = self.home.parent / '.env'
        self.env.write_text('DISCORD_BOT_TOKEN=synthetic.secret\nDISCORD_CHANNEL_ALPHA_GAME=111111111111111111\nDISCORD_CHANNEL_BETA=222222222222222222\nDISCORD_CHANNEL_UNUSED=\nDISCORD_REPORT_INTERVAL_MINUTES=15\n')
        self.env.chmod(0o600)
    def cli(self, *args):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return main(['--home',str(self.home),*args])
    def test_end_to_end_routes_no_delivery(self):
        with patch('http.client.HTTPSConnection') as http:
            self.assertEqual(config.interval_minutes(config.read_env(self.env)),15)
            self.assertEqual(self.cli('init'),0)
            self.assertEqual(self.cli('--env-file',str(self.env),'configure','--minutes','60','--confirm-private'),0)
            with closing(state.connect(self.home)) as db:
                self.assertEqual(state.routes(db),{'alpha-game':'1'*18,'beta':'2'*18})
                self.assertEqual(state.status(db)['mode'],'paused')
                state.control(db,'resume')
            self.assertEqual(self.cli('--env-file',str(self.env),'run-once','--dry-run'),0)
            self.env.write_text('DISCORD_CHANNEL_ALPHA_GAME=333333333333333333\n')
            self.assertEqual(self.cli('--env-file',str(self.env),'run-once','--dry-run'),2)
            with closing(state.connect(self.home)) as db:
                self.assertEqual(state.reserve(db,'alpha-game',int(__import__('time').time()),True,{'alpha-game':'3'*18}),'blocked')
            http.assert_not_called()
    def test_prune_uses_explicit_schedule_without_delivery(self):
        with patch('http.client.HTTPSConnection') as http, patch('time.time', return_value=1800000000):
            self.assertEqual(self.cli('init'),0)
            self.assertEqual(self.cli('--env-file',str(self.env),'configure','--minutes','60','--confirm-private'),0)
            with closing(state.connect(self.home)) as db:
                state.ingest(db,self.home,'alpha-game',
                    b'{"observed_at":"2027-01-15T08:00:00Z","summary":"Synthetic sample"}')
            with patch('time.time',return_value=1800000301):
                self.assertEqual(self.cli('--env-file',str(self.env),'prune'),0)
                with closing(state.connect(self.home)) as db:
                    self.assertIsNotNone(db.execute("SELECT * FROM samples").fetchone())
                self.env.write_text(self.env.read_text().replace('MINUTES=15','MINUTES=5'))
                self.assertEqual(self.cli('--env-file',str(self.env),'prune'),0)
                with closing(state.connect(self.home)) as db:
                    self.assertIsNone(db.execute("SELECT * FROM samples").fetchone())
            http.assert_not_called()

    def test_literal_and_private(self):
        for raw in ('DISCORD_BOT_TOKEN=$(whoami)','DISCORD_CHANNEL_X=123;echo hi','DISCORD_CHANNEL_X=111111111111111111\nDISCORD_CHANNEL_X=222222222222222222','OTHER=123'):
            self.env.write_text(raw)
            with self.assertRaises(ValueError): config.read_env(self.env)
        self.env.write_text('DISCORD_BOT_TOKEN=synthetic.secret')
        self.env.chmod(0o644)
        with self.assertRaises(ValueError): config.read_env(self.env)
    def test_config_replacement_pauses(self):
        self.assertEqual(self.cli('init'),0)
        self.assertEqual(self.cli('--env-file',str(self.env),'configure','--minutes','60','--confirm-private'),0)
        self.assertEqual(self.cli('resume'),0)
        self.env.write_text('DISCORD_CHANNEL_GAMMA=333333333333333333\n')
        self.assertEqual(self.cli('--env-file',str(self.env),'configure','--minutes','60','--confirm-private'),0)
        with closing(state.connect(self.home)) as db:
            self.assertEqual(state.routes(db),{'gamma':'3'*18})
            self.assertEqual(state.status(db)['mode'],'paused')
