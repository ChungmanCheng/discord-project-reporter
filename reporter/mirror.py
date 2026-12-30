"""Explicit opt-in outbound text relay, independent of project reporting.

The producer supplies one already-visible reply over stdin. This module does
not read chat history, impersonate a user, monitor Discord, or generate replies.
Only digests, delivery states and receipts persist; ambiguous sends never retry.
"""
from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from . import discord, png, state

KEY = 'DISCORD_CHAT_MIRROR_CHANNEL'
VIEW_CHANNEL = 1 << 10
MAX_RECENT = state.RETENTION
MAX_INPUT = 262144
SOURCE = re.compile(r'[A-Za-z0-9_.:~/-]{1,256}')
SCHEMA = """
CREATE TABLE grant (id INTEGER PRIMARY KEY CHECK(id=1), channel TEXT NOT NULL,
    since INTEGER NOT NULL, expires INTEGER NOT NULL, enabled INTEGER NOT NULL, cooldown INTEGER NOT NULL DEFAULT 0);
CREATE TABLE messages (source TEXT PRIMARY KEY, digest TEXT NOT NULL, channel TEXT NOT NULL,
    created INTEGER NOT NULL, parts INTEGER NOT NULL);
CREATE TABLE parts (source TEXT NOT NULL REFERENCES messages ON DELETE CASCADE,
    part INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL, receipt TEXT,
    PRIMARY KEY(source,part));
"""


def connect(home: Path, create=False):
    if '..' in home.parts or home.absolute() != home.resolve():
        raise ValueError('use direct path')
    png.check_private(home.lstat(), directory=True)
    path = home / 'chat-mirror.sqlite3'
    created = False
    if create:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            os.close(fd)
            created = True
        except FileExistsError:
            pass
    png.check_private(path.lstat())
    for suffix in ('-journal', '-wal', '-shm'):
        try:
            png.check_private((home / (path.name + suffix)).lstat())
        except FileNotFoundError:
            pass
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.execute('PRAGMA secure_delete=ON')
    db.execute('PRAGMA synchronous=FULL')
    if created:
        db.executescript('BEGIN IMMEDIATE;' + SCHEMA + 'COMMIT;')
    return db


def private_channel(channel, token):
    """Verify a guild text channel explicitly denies @everyone VIEW_CHANNEL.

    Administrators can still view it. Explicit owner confirmation is required
    for role/member visibility; no permission or channel changes are made.
    """
    if not isinstance(channel, str) or not discord.CHANNEL.fullmatch(channel) or not token:
        return False
    conn = http.client.HTTPSConnection(discord.HOST, timeout=10)
    try:
        conn.request('GET', f'/api/v10/channels/{channel}', headers={
            'Authorization': 'Bot ' + token, 'User-Agent': 'DiscordBot (https://docs.discord.com/developers/resources/channel, 0.1.0)'})
        r = conn.getresponse()
        if r.status != 200:
            return False
        body = r.read(65537)
        if len(body) > 65536:
            return False
        d = json.loads(body)
        if not isinstance(d, dict) or d.get('id') != channel or d.get('type') != 0:
            return False
        guild = d.get('guild_id')
        if not isinstance(guild, str) or not discord.CHANNEL.fullmatch(guild):
            return False
        everyone = [o for o in d.get('permission_overwrites', []) if isinstance(o, dict)
                    and o.get('id') == guild and o.get('type') == 0]
        return (len(everyone) == 1 and int(everyone[0].get('deny', '0')) & VIEW_CHANNEL != 0
                and int(everyone[0].get('allow', '0')) & VIEW_CHANNEL == 0)
    except (ValueError, TypeError, OSError, http.client.HTTPException, OverflowError):
        return False
    finally:
        conn.close()


def cleanup(db, now):
    with state.transaction(db):
        db.execute('DELETE FROM messages WHERE created<=?', (now-MAX_RECENT,))


def prune_if_present(home):
    if not (home / 'chat-mirror.sqlite3').exists():
        return
    with closing(connect(home)) as db:
        cleanup(db, int(time.time()))


def enable(home, channel, token, minutes):
    if not 5 <= minutes <= 10080 or not private_channel(channel, token):
        raise ValueError('private channel verification failed')
    with closing(connect(home, create=True)) as db, state.transaction(db):
        now = int(time.time())
        old = db.execute('SELECT * FROM grant WHERE id=1').fetchone()
        # Renewal of the same live grant preserves its start time. Resume from
        # a stopped/expired grant does not backfill earlier messages.
        since = old['since'] if old and old['channel'] == channel and old['enabled'] and old['expires'] > now else now
        cooldown = old['cooldown'] if old else 0
        db.execute('INSERT OR REPLACE INTO grant VALUES (1,?,?,?,1,?)', (channel,since,now+minutes*60,cooldown))


def disable(home):
    with closing(connect(home)) as db, state.transaction(db):
        db.execute('UPDATE grant SET enabled=0 WHERE id=1')


def status(home):
    if not (home / 'chat-mirror.sqlite3').exists():
        return {'enabled': False, 'configured': False}
    with closing(connect(home)) as db:
        row = db.execute('SELECT * FROM grant WHERE id=1').fetchone()
        if not row:
            return {'enabled': False, 'configured': False}
        return {'configured': True, 'channel': row['channel'], 'since': state.utc(row['since']),
                'expires': state.utc(row['expires']), 'enabled': bool(row['enabled'] and row['expires'] > time.time()),
                'states': {r[0]:r[1] for r in db.execute('SELECT status,count(*) FROM parts GROUP BY status')}}


def parse(raw, token):
    if len(raw) > MAX_INPUT:
        raise ValueError('message too large')
    data = json.loads(raw.decode('utf-8'), object_pairs_hook=state.distinct_fields)
    if type(data) is not dict or set(data) != {'source_id','created_at','text'}:
        raise ValueError('invalid message fields')
    source, text = data['source_id'], data['text']
    if not isinstance(source,str) or not SOURCE.fullmatch(source) or not isinstance(text,str) or not text.strip():
        raise ValueError('invalid reply')
    if token and token in text or '-----BEGIN PRIVATE KEY-----' in text or '-----BEGIN RSA PRIVATE KEY-----' in text:
        raise ValueError('sensitive reply')
    # Retain ordinary newlines/tabs and Unicode; reject invalid control characters.
    if any(ord(c)<32 and c not in '\n\r\t' or 0xd800<=ord(c)<=0xdfff for c in text):
        raise ValueError('invalid text')
    created = state.timestamp(data['created_at'])
    source_hash = hashlib.sha256(source.encode()).hexdigest()
    digest = hashlib.sha256(text.encode()).hexdigest()
    chunks = []
    curr = []
    size = 0
    for c in text:
        units = 2 if ord(c)>0xffff else 1
        if size + units > 1900:
            chunks.append(''.join(curr)); curr=[]; size=0
        curr.append(c); size += units
    if curr:
        chunks.append(''.join(curr))
    return source_hash, digest, created, [f'Chat mirror · {i+1}/{len(chunks)}\n'+p for i,p in enumerate(chunks)]


def active(row, channel, created, now):
    return (row and row['enabled'] and row['channel'] == channel and row['expires'] > now
            and row['since'] <= created <= now and now-created < MAX_RECENT)


def send(home, channel, token, raw):
    if not token or not private_channel(channel, token):
        return {'status':'blocked','sent':0}
    source,digest,created,parts = parse(raw,token)
    with closing(connect(home)) as db:
        cleanup(db,int(time.time()))
        with state.transaction(db):
            now=int(time.time())
            row=db.execute('SELECT * FROM grant WHERE id=1').fetchone()
            if not active(row,channel,created,now):
                return {'status':'disabled','sent':0}
            old=db.execute('SELECT * FROM messages WHERE source=?',(source,)).fetchone()
            if old and (old['digest'],old['channel'],old['created'],old['parts']) != (digest,channel,created,len(parts)):
                return {'status':'conflict','sent':0}
            if not old:
                db.execute('INSERT INTO messages VALUES (?,?,?,?,?)',(source,digest,channel,created,len(parts)))
        sent=0
        for i,content in enumerate(parts):
            with state.transaction(db):
                now=int(time.time())
                row=db.execute('SELECT * FROM grant WHERE id=1').fetchone()
                if not active(row,channel,created,now):
                    return {'status':'disabled','sent':sent}
                previous=db.execute('SELECT * FROM parts WHERE source=? AND part=?',(source,i)).fetchone()
                if previous and previous['status']=='sent':
                    sent+=1; continue
                if previous and (previous['status']!='limited' or previous['attempts']>=2):
                    return {'status':previous['status'],'sent':sent}
                if row['cooldown']>now:
                    return {'status':'cooldown','sent':sent}
                db.execute("INSERT OR REPLACE INTO parts VALUES (?,?,'pending',?,NULL)",(source,i,1 if not previous else previous['attempts']+1))
            nonce=hashlib.sha256(f'mirror:{source}:{channel}:{i}'.encode()).hexdigest()[:24]
            try:
                result,detail=discord.send(channel,content,nonce,None,token)
            except Exception:
                result,detail='uncertain',None
            with state.transaction(db):
                if result=='limited':
                    db.execute('UPDATE grant SET cooldown=max(cooldown,?) WHERE id=1',(int(time.time())+detail+1,))
                db.execute('UPDATE parts SET status=?,receipt=? WHERE source=? AND part=?',(result,detail if result=='sent' else None,source,i))
            if result!='sent':
                return {'status':result,'sent':sent}
            sent+=1
        return {'status':'sent','sent':sent}
