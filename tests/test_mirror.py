"""Mirror tests use only generated text, fake IDs, and mocked Discord transport."""
import json
import io
import contextlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from contextlib import closing

from reporter import mirror, state, discord, config
from reporter.__main__ import main

CHANNEL='1'*18
OTHER='2'*18
GUILD='3'*18
RECEIPT='4'*18
TOKEN='synthetic-test-token'


class ChatMirrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name).resolve()/'spool'
        self.now=1800000000
        self.db=state.connect(self.home,create=True)
        self.addCleanup(self.db.close)
        self.time=patch('time.time',side_effect=lambda:self.now);self.time.start();self.addCleanup(self.time.stop)
        self.check=patch('reporter.mirror.private_channel',return_value=True);self.private=self.check.start();self.addCleanup(self.check.stop)
        self.transport=patch('reporter.discord.send',return_value=('sent',RECEIPT));self.send_api=self.transport.start();self.addCleanup(self.transport.stop)
        mirror.enable(self.home,CHANNEL,TOKEN,60)

    def data(self,source='synthetic-1',text='Synthetic reply\nUnicode 測試',when=None):
        return json.dumps({'source_id':source,'text':text,'created_at':state.utc(self.now if when is None else when)},ensure_ascii=False).encode()

    def send(self,raw=None,channel=CHANNEL,token=TOKEN):
        return mirror.send(self.home,channel,token,raw if raw is not None else self.data())

    def test_mirror_deduplicates_without_saving_reply(self):
        r=self.send();self.assertEqual(r,{'status':'sent','sent':1})
        self.assertEqual(self.send(),r);self.assertEqual(self.send_api.call_count,1)
        channel,content,nonce,image,token=self.send_api.call_args.args
        self.assertEqual(channel,CHANNEL);self.assertIn('Synthetic reply\nUnicode 測試',content)
        self.assertEqual(len(nonce),24);self.assertIsNone(image)
        self.assertNotIn(b'Synthetic reply',(self.home/'chat-mirror.sqlite3').read_bytes())
        self.assertEqual(self.send(self.data(text='different')).get('status'),'conflict')
        self.assertEqual(self.send_api.call_count,1)

    def test_channel_private_and_explicit_grant_barriers(self):
        self.assertEqual(self.send(channel=OTHER)['status'],'disabled')
        self.private.return_value=False
        self.assertEqual(self.send()['status'],'blocked')
        self.send_api.assert_not_called()
        self.private.return_value=True
        mirror.disable(self.home)
        self.assertEqual(self.send()['status'],'disabled')
        self.now+=10;mirror.enable(self.home,CHANNEL,TOKEN,5)
        self.assertEqual(self.send(self.data(when=self.now-10))['status'],'disabled')
        self.now+=301
        self.assertEqual(self.send()['status'],'disabled')
        self.send_api.assert_not_called()

    def test_separate_project_routes_and_consent(self):
        state.control(self.db,'start','sample',channel=OTHER,minutes=60)
        state.control(self.db,'resume')
        before=state.status(self.db)
        self.send();mirror.disable(self.home)
        self.assertEqual(state.status(self.db),before)
        self.assertEqual(config.routes({'DISCORD_CHANNEL_SAMPLE':OTHER,config.MIRROR_KEY:CHANNEL}),{'sample':OTHER})

    def test_unicode_chunks_and_no_mentions(self):
        text='😀'*2100+'\n@everyone\n終'
        r=self.send(self.data(text=text))
        self.assertGreater(r['sent'],2)
        chunks=[c.args[1] for c in self.send_api.call_args_list]
        self.assertEqual(''.join(c.split('\n',1)[1] for c in chunks),text)
        for c in chunks:
            self.assertLessEqual(len(c.encode('utf-16-le'))//2,2000)
            payload=json.loads(discord.encode(c,'nonce',None)[1]);self.assertEqual(payload['allowed_mentions'],{'parse':[]})
        self.assertEqual(self.send(self.data(text=text)),r)

    def test_partial_uncertain_is_not_retried_or_skipped(self):
        self.send_api.side_effect=[('sent',RECEIPT),TimeoutError('not logged')]
        raw=self.data(text='abcd'*1000)
        self.assertEqual(self.send(raw),{'status':'uncertain','sent':1})
        self.assertEqual(self.send(raw),{'status':'uncertain','sent':1})
        self.assertEqual(self.send_api.call_count,2)

    def test_definite_rate_limit_bounded_retry(self):
        self.send_api.side_effect=[('limited',7),('sent',RECEIPT)]
        raw=self.data()
        self.assertEqual(self.send(raw)['status'],'limited')
        self.assertEqual(self.send(raw)['status'],'cooldown')
        self.now+=9
        self.assertEqual(self.send(raw)['status'],'sent')
        self.assertEqual(self.send_api.call_count,2)
        self.assertEqual(self.send(raw)['status'],'sent')
        self.assertEqual(self.send_api.call_count,2)

    def test_reject_secrets_and_untrusted_input(self):
        for raw in [self.data(text=TOKEN),self.data(text='-----BEGIN PRIVATE KEY-----'),self.data(text='bad\x00text'),self.data(source='bad source!'),b'{"text":"hi","text":"bye"}']:
            with self.assertRaises(ValueError):self.send(raw)
        self.send_api.assert_not_called()

    def test_grant_renewal_keeps_start_and_prunes_7_days(self):
        raw=self.data();self.send(raw)
        self.now+=4;mirror.enable(self.home,CHANNEL,TOKEN,60)
        self.assertEqual(self.send(raw)['status'],'sent')
        self.now+=state.RETENTION
        mirror.prune_if_present(self.home)
        with closing(mirror.connect(self.home)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM parts').fetchone()[0],0)
        self.assertEqual(self.send(raw)['status'],'disabled')

    def test_cli_requires_explicit_dotenv_and_private_confirmation(self):
        env=self.home/'relay.env'
        env.write_text(f'DISCORD_BOT_TOKEN={TOKEN}\nDISCORD_CHANNEL_SAMPLE={OTHER}\nDISCORD_CHAT_MIRROR_CHANNEL={CHANNEL}\n')
        env.chmod(0o600)
        self.assertEqual(config.routes(config.read_env(env)),{'sample':OTHER})
        opts=['--home',str(self.home),'--env-file',str(env)]
        out=io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(opts+['chat-mirror-enable','--minutes','60','--confirm-private']),0)
            with patch('sys.stdin',io.TextIOWrapper(io.BytesIO(self.data()))):
                self.assertEqual(main(opts+['chat-mirror-send']),0)
            self.assertEqual(main(opts+['chat-mirror-disable']),0)
            with patch('sys.stdin',io.TextIOWrapper(io.BytesIO(self.data(source='after-disable')))):
                self.assertEqual(main(opts+['chat-mirror-send']),1)
        self.assertNotIn('Synthetic reply',out.getvalue());self.assertEqual(self.send_api.call_count,1)

    def test_failed_privacy_check_never_creates_new_grant(self):
        other=self.home/'other'
        other.mkdir(mode=0o700)
        self.private.return_value=False
        with self.assertRaises(ValueError):mirror.enable(other,CHANNEL,TOKEN,60)
        self.assertFalse((other/'chat-mirror.sqlite3').exists())
        self.send_api.assert_not_called()

    def test_private_check_fails_closed(self):
        self.check.stop()
        with patch('http.client.HTTPSConnection') as http:
            r=http.return_value.getresponse.return_value;r.status=200
            d={'id':CHANNEL,'type':0,'guild_id':GUILD,'permission_overwrites':[{'id':GUILD,'type':0,'deny':'1024','allow':'0'}]}
            r.read.return_value=json.dumps(d).encode()
            self.assertTrue(mirror.private_channel(CHANNEL,TOKEN))
            d['permission_overwrites'][0]['deny']='0';r.read.return_value=json.dumps(d).encode()
            self.assertFalse(mirror.private_channel(CHANNEL,TOKEN))
            r.status=403;self.assertFalse(mirror.private_channel(CHANNEL,TOKEN))
            r.status=301;self.assertFalse(mirror.private_channel(CHANNEL,TOKEN))
            r.status=200;r.read.return_value=b'bad json';self.assertFalse(mirror.private_channel(CHANNEL,TOKEN))


if __name__=='__main__':unittest.main()
