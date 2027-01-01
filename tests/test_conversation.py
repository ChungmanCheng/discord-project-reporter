"""Owner-only bridge: fake IDs, synthetic texts, offline transport."""
import json, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import closing
from reporter import config, conversation as c, discord, state, mirror

IDS=('1'*18,'2'*18,'3'*18,'4'*18); TOKEN='synthetic-test-token'; OTHER='5'*18; RECEIPT='6'*18
class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home=Path(self.tmp.name).resolve()/'spool'
        state.connect(self.home,create=True).close()
        self.now=1800000000
        self.timer=patch('time.time',side_effect=lambda:self.now);self.timer.start();self.addCleanup(self.timer.stop)
        self.ver=patch('reporter.conversation.verify');self.verify=self.ver.start();self.addCleanup(self.ver.stop)
        self.s=patch('reporter.discord.send',return_value=('sent',RECEIPT));self.send=self.s.start();self.addCleanup(self.s.stop)
        self.g=patch('reporter.conversation.get');self.get=self.g.start();self.addCleanup(self.g.stop)
        c.enable(self.home,IDS,TOKEN,60)
        self.now+=10
    def msg(self,n=1,author=IDS[2],bot=False,text='Hello'):
        source=str(((int((self.now-1)*1000)-c.EPOCH)<<22)+n)
        return {'id':source,'channel_id':IDS[0],'author':{'id':author,'bot':bot},'type':0,'content':text,'timestamp':state.utc(self.now-1),'attachments':[]}
    def incoming(self,msg,bubbles=None):
        self.get.return_value=msg
        return c.reply(self.home,IDS,TOKEN,json.dumps({'source_id':msg['id'],'bubbles':bubbles or ['Hello back','Separate bubble']}).encode())
    def forward(self,text='Synthetic owner text',source='owner-id'):
        return c.forward(self.home,IDS,TOKEN,json.dumps({'source_id':source,'text':text,'created_at':state.utc(self.now),'label':'Owner'}).encode())
    def test_owner_poll_filters_bots_other_users_and_prior(self):
        good=self.msg(1); self.get.return_value=[self.msg(3,OTHER),self.msg(2,IDS[3],True),good]
        self.assertEqual([x['source_id'] for x in c.poll(self.home,IDS,TOKEN)],[good['id']])
        self.send.assert_not_called()
    def test_each_bubble_replies_to_exact_owner_message_once(self):
        m=self.msg();r=self.incoming(m);self.assertEqual(r,{'status':'sent','sent':2})
        self.assertEqual(self.send.call_count,2); self.assertEqual(self.send.call_args.kwargs['reply_to'],m['id'])
        self.assertEqual(self.incoming(m)['status'],'already handled');self.assertEqual(self.send.call_count,2)
        self.assertNotIn(b'Hello back',(self.home/c.DB).read_bytes())
    def test_other_user_and_bot_do_not_trigger(self):
        for m in (self.msg(author=OTHER),self.msg(author=IDS[2],bot=True)):
            with self.assertRaises(ValueError):self.incoming(m)
        self.send.assert_not_called()
    def test_forward_is_attributed_no_reply_and_deduplicated(self):
        self.assertEqual(self.forward()['status'],'sent')
        self.assertEqual(self.send.call_args.args[1],'\u200b\n>>> **Owner (ChatGPT)**\nSynthetic owner text')
        self.assertIsNone(self.send.call_args.kwargs['reply_to'])
        self.assertEqual(self.forward()['status'],'sent');self.assertEqual(self.send.call_count,1)
        self.assertEqual(self.forward('changed')['status'],'conflict')
        self.assertNotIn(b'Synthetic owner text',(self.home/c.DB).read_bytes())
    def test_owner_quote_preserves_body_and_old_receipts(self):
        body = 'One\nTwo'
        self.forward(body)
        self.assertEqual(self.send.call_args.args[1], '\u200b\n>>> **Owner (ChatGPT)**\n'+body)
        with c.closing(c.connect(self.home)) as db:
            digest = db.execute('SELECT digest FROM events').fetchone()[0]
        self.assertEqual(digest, c.hashlib.sha256(json.dumps(['Owner (ChatGPT)\n'+body]).encode()).hexdigest())

    def test_answer_forwarded_is_plain_referenced_and_no_inbound_cursor_skip(self):
        self.forward()
        before=c.status(self.home)['cursor']
        self.get.return_value={'id':RECEIPT,'channel_id':IDS[0],'author':{'id':IDS[3]}}
        data=json.dumps({'source_id':'owner-id','bubbles':['Plain answer','Second']}).encode()
        self.assertEqual(c.answer_forwarded(self.home,IDS,TOKEN,data),{'status':'sent','sent':2})
        self.assertEqual(self.send.call_args.args[1],'Second')
        self.assertEqual(self.send.call_args.kwargs['reply_to'],RECEIPT)
        self.assertEqual(c.status(self.home)['cursor'],before)
        calls=self.send.call_count
        self.assertEqual(c.answer_forwarded(self.home,IDS,TOKEN,data)['status'],'sent')
        self.assertEqual(self.send.call_count,calls)
        with self.assertRaises(ValueError):c.answer_forwarded(self.home,IDS,TOKEN,json.dumps({'source_id':'unverified','bubbles':['No']}).encode())
    def test_answer_forwarded_refuses_other_bot_message(self):
        self.forward()
        self.get.return_value={'id':RECEIPT,'channel_id':IDS[0],'author':{'id':OTHER}}
        with self.assertRaises(ValueError):
            c.answer_forwarded(self.home,IDS,TOKEN,json.dumps({'source_id':'owner-id','bubbles':['No']}).encode())
        self.assertEqual(self.send.call_count,1)

    def test_pause_separate_from_legacy_mirror(self):
        c.disable(self.home);self.assertFalse(c.status(self.home)['enabled'])
        with self.assertRaises(ValueError): self.forward()
        self.send.assert_not_called();self.assertFalse(mirror.status(self.home)['enabled'])
    def test_uncertain_partial_never_replayed(self):
        m=self.msg();self.send.side_effect=[('sent',RECEIPT),TimeoutError()]
        self.assertEqual(self.incoming(m),{'status':'uncertain','sent':1})
        self.assertEqual(self.incoming(m),{'status':'uncertain','sent':1})
        self.assertEqual(self.send.call_count,2)
    def test_only_safe_text(self):
        for txt in (TOKEN,'-----BEGIN PRIVATE KEY-----','bad\x00text'):
            with self.assertRaises(ValueError):self.forward(txt)
        self.send.assert_not_called()
    def test_prunes_seven_days(self):
        self.forward();self.now+=state.RETENTION+1;c.prune(self.home)
        with closing(c.connect(self.home)) as db:self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0],0)
    def test_reply_payload_disables_mentions_and_has_reference(self):
        m=self.msg();payload=json.loads(discord.encode('@everyone','nonce',None,m['id'],IDS[0])[1])
        self.assertEqual(payload['message_reference']['message_id'],m['id'])
        self.assertEqual(payload['allowed_mentions'],{'parse':[],'replied_user':False})
    def notice(self,source='notice-1',when=None,bubbles=None):
        return c.notify(self.home,IDS,TOKEN,json.dumps({'source_id':source,'created_at':state.utc(self.now if when is None else when),'bubbles':bubbles or ['New notice']}).encode())
    def decision(self, source='decision-1', **extra):
        data = dict(source_id=source, created_at=state.utc(self.now))
        data.update(extra)
        return c.decision_notice(self.home, IDS, TOKEN, json.dumps(data).encode())

    def test_decision_fixed_private_once_per_card(self):
        c.notice_enable(self.home, IDS, TOKEN)
        before = c.status(self.home)['cursor']
        self.assertEqual(self.decision(), {'status':'sent', 'sent':1})
        self.assertEqual(self.send.call_args.args[1], '🔔 I need your input. Open our ChatGPT chat to approve or choose an option.')
        self.assertIsNone(self.send.call_args.kwargs['reply_to'])
        self.assertEqual(self.decision()['status'], 'sent')
        self.send.assert_called_once()
        self.assertEqual(self.notice(source='decision-1')['status'], 'conflict')
        self.assertEqual(self.decision('decision-2')['sent'], 1)
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(c.status(self.home)['cursor'], before)

    def test_decision_rejects_content_or_controls(self):
        c.notice_enable(self.home, IDS, TOKEN)
        for field in ('question','text','options','token','approve','bubbles','url'):
            with self.assertRaises(ValueError):
                self.decision(**{field:'unexpected'})
        self.send.assert_not_called()

    def test_decision_respects_grant_and_time(self):
        with self.assertRaises(ValueError):
            self.decision()
        c.notice_enable(self.home, IDS, TOKEN)
        for delta in (-1, 1):
            self.assertEqual(self.decision(created_at=state.utc(self.now+delta))['status'], 'disabled')
        c.notice_disable(self.home)
        with self.assertRaises(ValueError):
            self.decision()
        self.send.assert_not_called()

    def test_notice_requires_explicit_grant_and_no_backfill(self):
        with self.assertRaises(ValueError):self.notice()
        c.notice_enable(self.home,IDS,TOKEN)
        self.assertEqual(self.notice(when=self.now-1)['status'],'disabled')
        self.send.assert_not_called()
    def test_notice_plain_dedupe_does_not_advance_cursor(self):
        c.notice_enable(self.home,IDS,TOKEN);before=c.status(self.home)['cursor']
        self.assertEqual(self.notice(bubbles=['One','Two']),{'status':'sent','sent':2})
        self.assertEqual(self.send.call_args.args[1],'Two')
        self.assertIsNone(self.send.call_args.kwargs['reply_to'])
        self.assertEqual(c.status(self.home)['cursor'],before)
        self.assertEqual(self.notice(bubbles=['One','Two'])['status'],'sent')
        self.assertEqual(self.notice(bubbles=['changed'])['status'],'conflict')
        self.assertEqual(self.send.call_count,2)
        self.assertNotIn(b'New notice',(self.home/c.DB).read_bytes())
        self.assertFalse(mirror.status(self.home)['enabled'])
    def test_notice_disable_does_not_disable_owner_chat(self):
        c.notice_enable(self.home,IDS,TOKEN);c.notice_disable(self.home)
        self.assertFalse(c.notice_status(self.home)['enabled'])
        self.assertTrue(c.status(self.home)['enabled'])
        with self.assertRaises(ValueError):self.notice()
        self.send.assert_not_called()
    def test_notice_not_inherited_by_new_conversation_grant(self):
        c.notice_enable(self.home,IDS,TOKEN);c.disable(self.home)
        c.enable(self.home,IDS,TOKEN,60)
        self.assertFalse(c.notice_status(self.home)['enabled'])
        with self.assertRaises(ValueError):self.notice()
    def test_notice_existing_grant_renewal_preserves_opt_in(self):
        c.notice_enable(self.home,IDS,TOKEN);start=c.notice_status(self.home)['since']
        self.now+=20;c.enable(self.home,IDS,TOKEN,60)
        self.assertEqual(c.notice_status(self.home)['since'],start)
        self.assertTrue(c.notice_status(self.home)['enabled'])
        self.assertEqual(self.notice()['status'],'sent')
    def test_notice_uncertain_not_retried(self):
        c.notice_enable(self.home,IDS,TOKEN);self.send.side_effect=TimeoutError()
        self.assertEqual(self.notice()['status'],'uncertain')
        self.assertEqual(self.notice()['status'],'uncertain')
        self.assertEqual(self.send.call_count,1)
    def test_notice_secret_and_mentions_guard(self):
        c.notice_enable(self.home,IDS,TOKEN)
        with self.assertRaises(ValueError):self.notice(bubbles=[TOKEN])
        self.send.assert_not_called()
        payload=json.loads(discord.encode('@everyone','nonce',None,None,IDS[0])[1])
        self.assertEqual(payload['allowed_mentions'],{'parse':[]})
        self.assertNotIn('message_reference',payload)
    def test_notice_expires_with_owner_grant(self):
        c.notice_enable(self.home,IDS,TOKEN);self.now+=3601
        self.assertFalse(c.notice_status(self.home)['enabled'])
        with self.assertRaises(ValueError):self.notice()
    def test_config_keys_not_project_routes(self):
        values={**dict(zip(config.CHAT_KEYS,IDS)),'DISCORD_CHANNEL_SAMPLE':OTHER,'DISCORD_BOT_TOKEN':TOKEN}
        self.assertEqual(config.routes(values),{'sample':OTHER});self.assertEqual(c.settings(values),(IDS,TOKEN))


    def follow(self, source='reply-one', text='Update', paths=()):
        import hashlib
        raw=json.dumps(dict(source_id=source, created_at=state.utc(self.now), text=text,
                            sha256=[hashlib.sha256(p.read_bytes()).hexdigest() for p in paths])).encode()
        return c.followup(self.home, IDS, TOKEN, raw, paths)

    def test_distinct_followups_and_exact_replay(self):
        c.notice_enable(self.home,IDS,TOKEN)
        self.follow(); self.follow(); self.follow('reply-two')
        self.assertEqual(self.send.call_count,2)
        self.assertEqual(self.follow(text='Changed')['status'],'conflict')

    def test_followup_images_partial_failure(self):
        from examples.synthetic import make_png
        c.notice_enable(self.home,IDS,TOKEN)
        a=self.home/'a.png';a.write_bytes(make_png())
        self.send.side_effect=[('sent',RECEIPT),('uncertain',None)]
        for _ in range(2):
            self.assertEqual(self.follow(paths=[a,a]),dict(status='uncertain',sent=1))
        self.assertEqual(self.send.call_count,2)
        self.assertEqual(self.send.call_args.args[3],make_png())
        self.assertEqual(self.send.call_args.args[1],'')

    def test_followup_changed_file_and_symlink(self):
        from examples.synthetic import make_png
        c.notice_enable(self.home,IDS,TOKEN)
        a=self.home/'a.png';a.write_bytes(make_png())
        link=self.home/'linked.png';link.symlink_to(a)
        with self.assertRaises(OSError):self.follow(paths=[link])
        raw=json.dumps(dict(source_id='one',created_at=state.utc(self.now),text='ok',sha256=['0'*64])).encode()
        with self.assertRaises(ValueError):c.followup(self.home,IDS,TOKEN,raw,[a])
        self.send.assert_not_called()

    def test_followup_disabled_and_invalid(self):
        with self.assertRaises(ValueError):self.follow()
        c.notice_enable(self.home,IDS,TOKEN)
        a=self.home/'broken.png';a.write_bytes(b'invalid')
        with self.assertRaises(ValueError):self.follow(paths=[a])
        with self.assertRaises(ValueError):self.follow(text='')
        c.disable(self.home)
        with self.assertRaises(ValueError):self.follow()
        self.send.assert_not_called()


    def test_paragraphs_preserve_lists_code_and_unicode(self):
        self.assertEqual(c.chunks('One\r\n \r\nTwo\n- a\n- b\n\n\nThree'),
                         ['One', 'Two\n- a\n- b', 'Three'])
        code = "```py\nx = 1\n\nprint(x)\n```"
        self.assertEqual(c.chunks('Intro\n\n'+code+'\n\nEnd'), ['Intro',code,'End'])
        self.assertEqual(c.chunks('🚁'*951),['🚁'*950,'🚁'])

    def test_owner_paragraphs_only_have_owner_header(self):
        self.forward('One\n\nTwo')
        self.assertEqual([x.args[1] for x in self.send.call_args_list],
                         ['\u200b\n>>> **Owner (ChatGPT)**\nOne','\u200b\n>>> **Owner (ChatGPT)**\nTwo'])
        self.incoming(self.msg(),['First\n\nSecond'])
        self.assertEqual([x.args[1] for x in self.send.call_args_list[2:]],['First','Second'])

    def test_followup_paragraph_receipts_and_image_order(self):
        from examples.synthetic import make_png
        c.notice_enable(self.home,IDS,TOKEN)
        a=self.home/'a.png';a.write_bytes(make_png())
        for _ in range(2):
            self.assertEqual(self.follow(text='One\n\nTwo',paths=[a])['sent'],2)
        calls=self.send.call_args_list
        self.assertEqual([(x.args[1],x.args[3]) for x in calls],[('One',make_png()),('Two',None)])
        self.assertNotEqual(calls[0].args[2],calls[1].args[2])


    def test_thirteen_short_paragraphs_on_all_routes(self):
        paragraphs = [str(i) for i in range(13)]
        text = '\n\n'.join(paragraphs)
        c.notice_enable(self.home,IDS,TOKEN)
        self.assertEqual(self.notice(bubbles=[text])['sent'],13)
        self.assertEqual(self.forward(text)['sent'],13)
        self.get.return_value={'id':RECEIPT,'channel_id':IDS[0],'author':{'id':IDS[3]}}
        raw=json.dumps({'source_id':'owner-id','bubbles':[text]}).encode()
        self.assertEqual(c.answer_forwarded(self.home,IDS,TOKEN,raw)['sent'],13)
        self.assertEqual(self.incoming(self.msg(),[text])['sent'],13)
        self.assertEqual(self.follow(text=text)['sent'],13)
        self.notice(bubbles=[text])
        self.assertEqual(self.send.call_count,65)
        self.assertEqual([x.args[1] for x in self.send.call_args_list[:13]],paragraphs)

    def test_over_limit_is_explicit_and_preserves_cursor(self):
        text='\n\n'.join(['part']*41)
        cursor=c.status(self.home)['cursor']
        result={'status':'too_many_parts','parts':41,'sent':0}
        c.notice_enable(self.home,IDS,TOKEN)
        self.assertEqual(self.notice(bubbles=[text]),result)
        self.assertEqual(self.incoming(self.msg(),[text]),result)
        self.assertEqual(self.forward(text),result)
        self.assertEqual(self.follow(text=text),result)
        self.assertEqual(c.status(self.home)['cursor'],cursor)
        self.send.assert_not_called()
        self.assertEqual(self.follow(text='\n\n'.join(['part']*40))['sent'],40)

if __name__=='__main__':unittest.main()
