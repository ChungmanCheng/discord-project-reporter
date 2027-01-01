"""Independent owner-only conversation transport. No AI, user impersonation or stored text."""
import hashlib, http.client, json, os, sqlite3, stat, time
from contextlib import closing
from pathlib import Path
from . import config, discord, mirror, png, state

SCHEMA = """
CREATE TABLE grant (id INTEGER PRIMARY KEY CHECK(id=1), channel TEXT, guild TEXT, owner TEXT, bot TEXT,
 since INTEGER, expires INTEGER, enabled INTEGER, cursor TEXT, cooldown INTEGER DEFAULT 0);
CREATE TABLE events (source TEXT PRIMARY KEY, digest TEXT, created INTEGER, count INTEGER);
CREATE TABLE parts (source TEXT REFERENCES events ON DELETE CASCADE, part INTEGER, status TEXT,
 attempts INTEGER, receipt TEXT, PRIMARY KEY(source,part));
"""
NOTICE_SCHEMA = 'CREATE TABLE IF NOT EXISTS notice_grant (id INTEGER PRIMARY KEY CHECK(id=1), conversation_since INTEGER NOT NULL, since INTEGER NOT NULL, enabled INTEGER NOT NULL)'
DB = 'chat-conversation.sqlite3'
MAX_INPUT = 65536
MAX_PARTS = 40
EPOCH = 1420070400000

def connect(home, create=False):
    if '..' in home.parts or home.absolute() != home.resolve():
        raise ValueError('direct path required')
    png.check_private(home.lstat(), directory=True)
    path = home / DB
    new = False
    if create:
        try:
            fd = os.open(path, os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW, 0o600)
            os.close(fd); new = True
        except FileExistsError: pass
    png.check_private(path.lstat())
    for suffix in ('-journal','-wal','-shm'):
        try: png.check_private((home/(DB+suffix)).lstat())
        except FileNotFoundError: pass
    db = sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,isolation_level=None)
    db.row_factory=sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON'); db.execute('PRAGMA secure_delete=ON'); db.execute('PRAGMA synchronous=FULL')
    if new: db.executescript('BEGIN IMMEDIATE;'+SCHEMA+'COMMIT;')
    return db

def get(path, token):
    conn=http.client.HTTPSConnection(discord.HOST,timeout=10)
    try:
        conn.request('GET','/api/v10'+path,headers={'Authorization':'Bot '+token,'User-Agent':'DiscordBot (https://docs.discord.com/developers, 0.1.0)'})
        r=conn.getresponse(); body=r.read(2097153)
        if r.status!=200 or len(body)>2097152: raise ValueError('Discord read failed')
        return json.loads(body)
    finally: conn.close()

def settings(values):
    ids=tuple(values.get(key,'') for key in config.CHAT_KEYS)
    token=values.get('DISCORD_BOT_TOKEN','')
    if not token or not all(discord.CHANNEL.fullmatch(x) for x in ids): raise ValueError('explicit chat settings required')
    return ids, token

def verify(ids,token):
    channel,guild,owner,bot=ids
    ch=get('/channels/'+channel,token)
    if ch.get('id')!=channel or ch.get('guild_id')!=guild or ch.get('type')!=0: raise ValueError('channel mismatch')
    if get('/guilds/'+guild,token).get('owner_id')!=owner or get('/users/@me',token).get('id')!=bot: raise ValueError('ownership mismatch')
    if not mirror.private_channel(channel,token): raise ValueError('private channel required')

def snowflake_now(now): return str(max(0,int(now*1000)-EPOCH)<<22)

def enable(home,ids,token,minutes):
    if not 5<=minutes<=10080: raise ValueError('invalid grant')
    verify(ids,token); now=int(time.time())
    with closing(connect(home,True)) as db,state.transaction(db):
        old=db.execute('SELECT * FROM grant').fetchone()
        same=old and tuple(old[x] for x in ('channel','guild','owner','bot'))==ids and old['enabled'] and old['expires']>now
        since=old['since'] if same else now
        cursor=old['cursor'] if same else snowflake_now(time.time())
        cooldown=old['cooldown'] if same else 0
        db.execute('INSERT OR REPLACE INTO grant VALUES (1,?,?,?,?,?,?,1,?,?)',(*ids,since,now+minutes*60,cursor,cooldown))
        if not same and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notice_grant'").fetchone():db.execute('UPDATE notice_grant SET enabled=0')

def disable(home):
    if (home/DB).exists():
        with closing(connect(home)) as db,state.transaction(db):
            db.execute('UPDATE grant SET enabled=0')
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notice_grant'").fetchone():db.execute('UPDATE notice_grant SET enabled=0')

def active(db,ids):
    row=db.execute('SELECT * FROM grant').fetchone()
    if not row or not row['enabled'] or row['expires']<=time.time() or tuple(row[x] for x in ('channel','guild','owner','bot'))!=ids:
        raise ValueError('inactive conversation grant')
    return row

def notice_active(db, g):
    # Existing databases have no notice grant until the owner explicitly opts in.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notice_grant'").fetchone():
        raise ValueError('inactive proactive notice grant')
    row=db.execute('SELECT * FROM notice_grant').fetchone()
    if not row or not row['enabled'] or row['conversation_since']!=g['since']:
        raise ValueError('inactive proactive notice grant')
    return row

def notice_enable(home,ids,token):
    verify(ids,token)
    with closing(connect(home)) as db,state.transaction(db):
        g=active(db,ids)
        db.execute(NOTICE_SCHEMA)
        old=db.execute('SELECT * FROM notice_grant').fetchone()
        if old and old['enabled'] and old['conversation_since']==g['since']:return
        db.execute('INSERT OR REPLACE INTO notice_grant VALUES (1,?,?,1)',(g['since'],int(time.time())))

def notice_disable(home):
    if (home/DB).exists():
        with closing(connect(home)) as db,state.transaction(db):
            db.execute(NOTICE_SCHEMA)
            db.execute('UPDATE notice_grant SET enabled=0')

def notice_status(home):
    if not (home/DB).exists():return {'enabled':False}
    with closing(connect(home)) as db:
        g=db.execute('SELECT * FROM grant').fetchone()
        if not g or not g['enabled'] or g['expires']<=time.time():return {'enabled':False}
        try:r=notice_active(db,g)
        except ValueError:return {'enabled':False}
        return {'enabled':True,'channel':g['channel'],'since':state.utc(r['since']),'expires':state.utc(g['expires'])}

def prune(home):
    if (home/DB).exists():
        with closing(connect(home)) as db,state.transaction(db): db.execute('DELETE FROM events WHERE created<=?',(int(time.time())-state.RETENTION,))

def status(home):
    if not (home/DB).exists(): return {'enabled':False,'configured':False}
    with closing(connect(home)) as db:
        g=db.execute('SELECT * FROM grant').fetchone()
        if not g:return {'enabled':False,'configured':False}
        return {'enabled':bool(g['enabled'] and g['expires']>time.time()),'configured':True,'channel':g['channel'],'since':state.utc(g['since']),'expires':state.utc(g['expires']),'cursor':g['cursor'],'states':{r[0]:r[1] for r in db.execute('SELECT status,count(*) FROM parts GROUP BY status')}}

def owner_message(m,ids):
    a=m.get('author',{})
    return m.get('channel_id')==ids[0] and a.get('id')==ids[2] and not a.get('bot') and not m.get('webhook_id') and m.get('type') in (0,19)

def poll(home,ids,token):
    verify(ids,token); prune(home)
    with closing(connect(home)) as db:
        g=active(db,ids); cursor=int(g['cursor']); all_messages=[]; before=''
        for _ in range(5):
            batch=get('/channels/'+ids[0]+'/messages?limit=100'+before,token)
            if not isinstance(batch,list) or len(batch)>100: raise ValueError('invalid messages')
            if not batch: break
            if any(not discord.CHANNEL.fullmatch(str(m.get('id',''))) or m.get('channel_id')!=ids[0] for m in batch): raise ValueError('invalid message')
            all_messages.extend(m for m in batch if int(m['id'])>cursor)
            lowest=min(int(m['id']) for m in batch)
            if lowest<=cursor or len(batch)<100: break
            before='&before='+str(lowest)
        else: raise ValueError('backlog exceeds bounded window')
        ordered=sorted({m['id']:m for m in all_messages}.values(),key=lambda m:int(m['id']))
        out=[{'source_id':m['id'],'text':m.get('content',''),'created_at':m.get('timestamp'),'has_attachments':bool(m.get('attachments'))} for m in ordered if owner_message(m,ids)]
        if not out and ordered:
            with state.transaction(db):
                current=active(db,ids)
                if int(current['cursor'])==cursor: db.execute('UPDATE grant SET cursor=?',(ordered[-1]['id'],))
        return out

def validated_text(text,token):
    if not isinstance(text,str) or not text.strip() or token in text or '-----BEGIN PRIVATE KEY-----' in text or '-----BEGIN RSA PRIVATE KEY-----' in text: raise ValueError('invalid or sensitive text')
    if any(ord(c)<32 and c not in '\r\n\t' or 0xd800<=ord(c)<=0xdfff for c in text): raise ValueError('invalid text')
    return text

def chunks(text):
    """Blank lines separate bubbles, except inside fenced code."""
    result, lines, fence = [], [], None
    for line in text.splitlines(keepends=True):
        clean = line.strip()
        if fence is None and not clean:
            if lines:
                result.extend(_bounded(''.join(lines).rstrip('\r\n')))
                lines.clear()
            continue
        if fence is None and clean.startswith(('```', '~~~')):
            fence = clean[:len(clean) - len(clean.lstrip(clean[0]))]
        elif fence and clean.startswith(fence) and not clean.strip(fence[0]):
            fence = None
        lines.append(line)
    if lines:
        result.extend(_bounded(''.join(lines).rstrip('\r\n')))
    return result


def _bounded(text):
    result=[]; part=[]; size=0
    for c in text:
        units=2 if ord(c)>0xffff else 1
        if size+units>1900: result.append(''.join(part));part=[];size=0
        part.append(c);size+=units
    if part:result.append(''.join(part))
    return result

def deliver(home,ids,token,source,created,bubbles,reply_to=None,advance_cursor=True,require_notice=False,images=()):
    # Reject the whole source before reserving or sending any part.
    if len(bubbles) > MAX_PARTS:
        return {'status': 'too_many_parts', 'sent': 0, 'parts': len(bubbles)}
    verify(ids,token); prune(home)
    digest=hashlib.sha256(json.dumps(bubbles,ensure_ascii=False).encode()).hexdigest()
    if images:
        digest=hashlib.sha256(json.dumps([digest, [hashlib.sha256(data).hexdigest() for data in images]]).encode()).hexdigest()
    key=hashlib.sha256(source.encode()).hexdigest()
    with closing(connect(home)) as db:
        with state.transaction(db):
            g=active(db,ids);now=int(time.time())
            if require_notice and created<notice_active(db,g)['since']:return {'status':'disabled','sent':0}
            if created<g['since'] or created>now or now-created>=state.RETENTION: return {'status':'disabled','sent':0}
            old=db.execute('SELECT * FROM events WHERE source=?',(key,)).fetchone()
            if old and (old['digest'],old['created'],old['count'])!=(digest,created,len(bubbles)): return {'status':'conflict','sent':0}
            if not old:
                if reply_to and advance_cursor and int(reply_to)<=int(g['cursor']): return {'status':'already handled','sent':0}
                db.execute('INSERT INTO events VALUES (?,?,?,?)',(key,digest,created,len(bubbles)))
        sent=0
        for i,text in enumerate(bubbles):
            with state.transaction(db):
                g=active(db,ids);now=int(time.time())
                if require_notice and created<notice_active(db,g)['since']:return {'status':'disabled','sent':sent}
                old=db.execute('SELECT * FROM parts WHERE source=? AND part=?',(key,i)).fetchone()
                if old and old['status']=='sent':sent+=1;continue
                if old and (old['status']!='limited' or old['attempts']>=2):return {'status':old['status'],'sent':sent}
                if g['cooldown']>now:return {'status':'cooldown','sent':sent}
                db.execute("INSERT OR REPLACE INTO parts VALUES (?,?,'pending',?,NULL)",(key,i,1 if not old else old['attempts']+1))
            nonce=hashlib.sha256(f'owner-chat:{key}:{ids[0]}:{i}'.encode()).hexdigest()[:24]
            try:
                image = images[i] if i < len(images) else None
                kwargs = {'verify_image': True} if image is not None else {}
                # Discord groups consecutive posts by the same bot. Give each
                # owner turn a visible gap and quote rail. Render only on send
                # so existing receipt hashes and retry identities stay stable.
                if source.startswith('chatgpt-owner:'):
                    header, body = text.split('\n', 1)
                    text = f'\u200b\n>>> **{header}**\n{body}'
                outcome,detail=discord.send(ids[0],text,nonce,image,token,reply_to=reply_to,**kwargs)
            except Exception: outcome,detail='uncertain',None
            with state.transaction(db):
                if outcome=='limited': db.execute('UPDATE grant SET cooldown=max(cooldown,?)',(int(time.time())+detail+1,))
                db.execute('UPDATE parts SET status=?,receipt=? WHERE source=? AND part=?',(outcome,detail if outcome=='sent' else None,key,i))
            if outcome!='sent':return {'status':outcome,'sent':sent}
            sent+=1
        if reply_to and advance_cursor:
            with state.transaction(db):
                g=active(db,ids)
                if int(g['cursor'])<int(reply_to): db.execute('UPDATE grant SET cursor=?',(reply_to,))
        return {'status':'sent','sent':sent}

def parse(raw, fields):
    if len(raw)>MAX_INPUT:raise ValueError('input too large')
    d=json.loads(raw.decode(),object_pairs_hook=state.distinct_fields)
    if type(d) is not dict or set(d)!=set(fields):raise ValueError('invalid fields')
    return d

def reply(home,ids,token,raw):
    d=parse(raw,('source_id','bubbles'))
    source=d['source_id']
    if not isinstance(source,str) or not discord.CHANNEL.fullmatch(source):raise ValueError('invalid source')
    if not isinstance(d['bubbles'],list) or not 1<=len(d['bubbles'])<=8:raise ValueError('invalid bubbles')
    verify(ids,token);m=get('/channels/'+ids[0]+'/messages/'+source,token)
    if m.get('id')!=source or not owner_message(m,ids):raise ValueError('source not owner')
    created=(int(source)>>22)+EPOCH; created//=1000
    with closing(connect(home)) as db:
        g=active(db,ids)
        if int(source)<=int(g['cursor']):return {'status':'already handled','sent':0}
    bubbles=[piece for text in d['bubbles'] for piece in chunks(validated_text(text,token))]

    return deliver(home,ids,token,'discord:'+source,created,bubbles,reply_to=source)

def forward(home,ids,token,raw):
    d=parse(raw,('source_id','created_at','text','label'))
    source=d['source_id'];label=d['label']
    if not isinstance(source,str) or not mirror.SOURCE.fullmatch(source) or not isinstance(label,str) or not 1<=len(label)<=40 or not all(c.isalnum() or c in ' ._()-' for c in label):raise ValueError('invalid source or label')
    text=validated_text(d['text'],token)
    bubbles=[label+' (ChatGPT)\n'+part for part in chunks(text)]

    return deliver(home,ids,token,'chatgpt-owner:'+source,state.timestamp(d['created_at']),bubbles)


def answer_forwarded(home,ids,token,raw):
    """Answer only an already confirmed, authenticated owner-forwarded source."""
    d=parse(raw,('source_id','bubbles'))
    source=d['source_id']
    if not isinstance(source,str) or not mirror.SOURCE.fullmatch(source):raise ValueError('invalid source')
    if not isinstance(d['bubbles'],list) or not 1<=len(d['bubbles'])<=8:raise ValueError('invalid bubbles')
    bubbles=[piece for text in d['bubbles'] for piece in chunks(validated_text(text,token))]

    verify(ids,token)
    key=hashlib.sha256(('chatgpt-owner:'+source).encode()).hexdigest()
    with closing(connect(home)) as db:
        active(db,ids)
        origin=db.execute('SELECT * FROM events WHERE source=?',(key,)).fetchone()
        if not origin: raise ValueError('unverified forwarded source')
        parts=db.execute('SELECT * FROM parts WHERE source=? ORDER BY part',(key,)).fetchall()
        if len(parts)!=origin['count'] or not all(p['status']=='sent' and discord.CHANNEL.fullmatch(p['receipt'] or '') for p in parts):
            raise ValueError('forwarding not confirmed')
        receipt=parts[-1]['receipt']; created=origin['created']
    original=get('/channels/'+ids[0]+'/messages/'+receipt,token)
    if original.get('id')!=receipt or original.get('channel_id')!=ids[0] or original.get('author',{}).get('id')!=ids[3]:
        raise ValueError('forwarded source mismatch')
    return deliver(home,ids,token,'chatgpt-answer:'+source,created,bubbles,reply_to=receipt,advance_cursor=False)

def decision_notice(home, ids, token, raw):
    """Notify only. Never accept a question, options, credentials or a decision."""
    event = parse(raw, ('source_id', 'created_at'))
    event['bubbles'] = ['🔔 I need your input. Open our ChatGPT chat to approve or choose an option.']
    # Share the notice ledger so a source cannot also produce a regular notice.
    return notify(home, ids, token, json.dumps(event).encode())


def notify(home,ids,token,raw):
    """Deliver a new, verified ordinary proactive notice using its source ID.
    A trusted producer classifies visible notices; never feed a transcript,
    credentials, approval controls, attachments or replies to owner messages.
    """
    d=parse(raw,('source_id','created_at','bubbles'))
    source=d['source_id']
    if not isinstance(source,str) or not mirror.SOURCE.fullmatch(source):raise ValueError('invalid source')
    if not isinstance(d['bubbles'],list) or not 1<=len(d['bubbles'])<=8:raise ValueError('invalid bubbles')
    bubbles=[part for text in d['bubbles'] for part in chunks(validated_text(text,token))]

    return deliver(home,ids,token,'chatgpt-notice:'+source,state.timestamp(d['created_at']),bubbles,advance_cursor=False,require_notice=True)


def followup(home, ids, token, raw, screenshots=()):
    """A trusted producer supplies one visible reply and reviewed PNGs, never a directory."""
    d = parse(raw, ('source_id', 'created_at', 'text', 'sha256'))
    source = d['source_id']
    if not isinstance(source, str) or not mirror.SOURCE.fullmatch(source):
        raise ValueError('invalid source')
    if not isinstance(d['sha256'], list) or len(d['sha256']) != len(screenshots) or len(screenshots) > 20:
        raise ValueError('invalid screenshot list')
    created = state.timestamp(d['created_at'])
    with closing(connect(home)) as db:
        if created < notice_active(db, active(db, ids))['since']:
            raise ValueError('source before consent')
    bubbles = [] if d['text'] == '' else chunks(validated_text(d['text'], token))
    images = []
    for path, expected in zip(screenshots, d['sha256']):
        if not path.is_absolute() or path.suffix.lower() != '.png':
            raise ValueError('expected absolute PNG path')
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError('unsafe screenshot')
            data = stream.read(png.LIMIT + 1)
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError('screenshot changed')
        images.append(png.clean_png(data))
    if not bubbles and not images:
        raise ValueError('empty follow-up')
    bubbles.extend([''] * (len(images) - len(bubbles)))
    return deliver(home, ids, token, 'chatgpt-followup:' + source, created,
                   bubbles, advance_cursor=False, require_notice=True, images=images)
