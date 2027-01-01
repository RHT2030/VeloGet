"""Validate user-supplied torrent launch requests before handing them to Qt."""
import ntpath
import os
from pathlib import Path
import re
from urllib.parse import parse_qsl, urlsplit

_ID = re.compile(r'urn:(?:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})|btmh:1220[a-f0-9]{64})', re.I | re.ASCII)

def validate_magnet(value):
    if (not isinstance(value, str) or len(value) > 16384 or not value.lower().startswith('magnet:?')
            or any(ord(c) < 32 or ord(c) == 127 or c == '"' for c in value)):
        raise ValueError('Paste a single magnet link, up to 16,384 characters.')
    fields = parse_qsl(urlsplit(value).query, max_num_fields=256)
    ids = [v for k, v in fields if k.lower() == 'xt']
    if not ids or not all(_ID.fullmatch(v) for v in ids):
        raise ValueError('The magnet link needs a valid BitTorrent info hash.')
    return value

def validate_source(value):
    if isinstance(value, str) and value.lower().startswith('magnet:'):
        return validate_magnet(value)
    if (not isinstance(value, str) or len(value) > 8192 or not value.lower().endswith('.torrent')
            or value.startswith(('\\', '/')) and (os.name == 'nt' or value.startswith('//'))
            or ':' in ntpath.splitdrive(value)[1] or any(ord(c) < 32 or c == '"' for c in value)):
        raise ValueError('Choose a local .torrent file or paste a magnet link.')
    path = Path(value).resolve()
    if str(path).startswith(('\\\\', '//')) or not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError('Choose a local .torrent file up to 32 MB.')
    return str(path)
