"""Opt-in literal dotenv configuration; never evaluate shell expressions."""
import os
from pathlib import Path
import re

from . import discord, png, state

PREFIX = 'DISCORD_CHANNEL_'
INTERVAL_KEY = 'DISCORD_REPORT_INTERVAL_MINUTES'
MIRROR_KEY = 'DISCORD_CHAT_MIRROR_CHANNEL'
CHAT_KEYS = ('DISCORD_CHAT_CHANNEL', 'DISCORD_CHAT_GUILD_ID', 'DISCORD_CHAT_OWNER_ID', 'DISCORD_CHAT_BOT_ID')
KEY = re.compile(r'[A-Z][A-Z0-9_]*')
TOKEN = re.compile(r'[A-Za-z0-9_.-]+')


def read_env(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as f:
        png.check_private(os.fstat(f.fileno()))
        raw = f.read(16385)
    if len(raw) > 16384:
        raise ValueError('configuration too large')
    result = {}
    for line in raw.decode('utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        key, sep, value = line.partition('=')
        if not sep or not KEY.fullmatch(key) or key in result:
            raise ValueError('invalid configuration')
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key == INTERVAL_KEY:
            if value not in ('5','10','15','30','60'):
                raise ValueError('unsupported interval')
            result[key] = value
            continue
        if key not in ('DISCORD_BOT_TOKEN', MIRROR_KEY, *CHAT_KEYS) and not key.startswith(PREFIX):
            raise ValueError('unknown configuration key')
        if value and not (TOKEN.fullmatch(value) if key == 'DISCORD_BOT_TOKEN' else discord.CHANNEL.fullmatch(value)):
            raise ValueError('invalid configuration value')
        result[key] = value
    return result


def routes(values):
    result = {}
    for key, value in values.items():
        if not key.startswith(PREFIX) or not value:
            continue
        slug = key[len(PREFIX):].lower().replace('_', '-')
        if not state.SLUG.fullmatch(slug) or not discord.CHANNEL.fullmatch(value):
            raise ValueError('invalid route')
        result[slug] = value
    if not result:
        raise ValueError('no destinations configured')
    return result


def interval_minutes(values):
    return int(values.get(INTERVAL_KEY, "5"))
