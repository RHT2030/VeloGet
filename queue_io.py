"""Structured Wayline Queue (.wlq), plain-text (.txt), and IDM (.ef2) import/export."""

from __future__ import annotations

from dataclasses import dataclass
import json
import ntpath
from pathlib import Path
import re

from manager import validate_url


QUEUE_FORMAT = 'wayline-queue-v1'
MAX_IMPORT_BYTES = 4 * 1024 * 1024
MAX_IMPORT_ITEMS = 2_000
_EF2_BLOCK = re.compile(r'<([^<>]*)>')
_CTRL = re.compile(r'[\x00-\x1f\x7f]+')


def _clean_text(value: object, limit: int, *, allow_newlines: bool = False) -> str:
    if not isinstance(value, str):
        return ''
    if allow_newlines:
        cleaned = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+', '', value)
    else:
        cleaned = _CTRL.sub(' ', value)
    return cleaned.strip()[:limit]


def _check_export_destination(destination: Path) -> None:
    if destination.is_symlink() or destination.is_junction():
        raise ValueError('Refusing to write to a symbolic link or junction.')


@dataclass(frozen=True)
class QueueEntry:
    url: str
    filename: str = ''
    category: str = ''
    queue: str = 'Main'
    speed_limit_kib: int | None = None
    notes: str = ''
    hold: bool = False


def export_wlq(jobs, path: str | Path) -> Path:
    """Export selected jobs to a versioned Wayline Queue (.wlq) JSON file."""
    entries = []
    for job in jobs:
        entries.append({
            'url': job.url,
            'filename': job.name,
            'category': job.category,
            'queue': job.queue,
            'speed_limit_kib': job.speed_limit_kib,
            'notes': getattr(job, 'notes', '') or '',
            'hold': job.status == 'Held',
        })
    payload = {
        'format': QUEUE_FORMAT,
        'version': 1,
        'count': len(entries),
        'entries': entries,
    }
    destination = Path(path)
    _check_export_destination(destination)
    destination.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    return destination


def export_ef2(jobs, path: str | Path) -> Path:
    """Export selected jobs in IDM-compatible .ef2 block format (URLs only, no secrets)."""
    blocks = []
    for job in jobs:
        lines = ['<', job.url]
        note = (getattr(job, 'notes', '') or '').replace('\r', ' ').replace('\n', ' ').strip()
        if note:
            lines.append(f'description: {note}')
        lines.append('>')
        blocks.append('\n'.join(lines))
    destination = Path(path)
    _check_export_destination(destination)
    destination.write_text('\n'.join(blocks) + ('\n' if blocks else ''), encoding='utf-8')
    return destination


def export_txt(jobs, path: str | Path) -> Path:
    destination = Path(path)
    _check_export_destination(destination)
    destination.write_text('\n'.join(job.url for job in jobs) + ('\n' if jobs else ''), encoding='utf-8')
    return destination


def parse_ef2(text: str) -> list[QueueEntry]:
    """Parse IDM .ef2 export blocks safely, ignoring cookies/auth headers."""
    entries: list[QueueEntry] = []
    seen: set[str] = set()
    for match in _EF2_BLOCK.finditer(text):
        lines = [line.strip() for line in match.group(1).splitlines() if line.strip()]
        if not lines:
            continue
        url = ''
        notes = ''
        for line in lines:
            low = line.lower()
            if not url and (low.startswith('http://') or low.startswith('https://') or low.startswith('ftp://')):
                try:
                    url = validate_url(line)
                except ValueError:
                    url = ''
            elif low.startswith('description:'):
                notes = line.split(':', 1)[1].strip()[:300]
        if url and url not in seen:
            seen.add(url)
            entries.append(QueueEntry(url=url, notes=notes))
            if len(entries) >= MAX_IMPORT_ITEMS:
                break
    return entries


def parse_wlq(text: str) -> list[QueueEntry]:
    """Parse a versioned Wayline Queue (.wlq) JSON document with strict validation."""
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as error:
        raise ValueError('The queue file is not valid JSON.') from error
    if not isinstance(data, dict) or data.get('format') != QUEUE_FORMAT:
        raise ValueError('Unsupported queue file format. Expected wayline-queue-v1.')
    raw_entries = data.get('entries')
    if not isinstance(raw_entries, list):
        raise ValueError('Queue file entries must be a list.')
    if len(raw_entries) > MAX_IMPORT_ITEMS:
        raise ValueError(f'Queue files can contain at most {MAX_IMPORT_ITEMS:,} entries.')
    entries: list[QueueEntry] = []
    for index, item in enumerate(raw_entries, 1):
        if not isinstance(item, dict) or not isinstance(item.get('url'), str):
            raise ValueError(f'Entry {index} is missing a valid URL.')
        url = validate_url(item['url'])
        limit = item.get('speed_limit_kib')
        if limit is not None and (type(limit) is not int or limit < 0):
            limit = None
        queue = _clean_text(item.get('queue'), 48) or 'Main'
        category = _clean_text(item.get('category'), 48)
        raw_filename = _clean_text(item.get('filename'), 240)
        safe_filename = ntpath.basename(raw_filename.replace('/', '\\')).strip(' .')[:180]
        if safe_filename in {'.', '..'}:
            safe_filename = ''
        notes = _clean_text(item.get('notes'), 400, allow_newlines=True)
        entries.append(QueueEntry(
            url=url,
            filename=safe_filename,
            category=category,
            queue=queue,
            speed_limit_kib=limit,
            notes=notes,
            hold=bool(item.get('hold', False)),
        ))
    return entries


def import_queue_file(path: str | Path) -> list[QueueEntry]:
    """Import entries from .wlq (Wayline Queue), .ef2 (IDM), or plain .txt files."""
    file_path = Path(path)
    if file_path.is_symlink() or file_path.is_junction() or not file_path.is_file():
        raise ValueError('Choose a regular queue file to import.')
    if file_path.stat().st_size > MAX_IMPORT_BYTES:
        raise ValueError('Choose an import file smaller than 4 MiB.')
    with file_path.open('rb') as stream:
        payload = stream.read(MAX_IMPORT_BYTES + 1)
    if len(payload) > MAX_IMPORT_BYTES:
        raise ValueError('Choose an import file smaller than 4 MiB.')
    text = payload.decode('utf-8-sig')
    suffix = file_path.suffix.lower()
    stripped = text.lstrip()
    if suffix == '.wlq' or stripped.startswith('{'):
        return parse_wlq(text)
    if suffix == '.ef2' or (stripped.startswith('<') and '>' in text):
        entries = parse_ef2(text)
        if not entries:
            raise ValueError('No valid download URLs were found in this EF2 file.')
        return entries
    entries = []
    seen: set[str] = set()
    for line in text.splitlines():
        raw = line.strip()
        if not raw or raw.startswith('#'):
            continue
        url = validate_url(raw)
        if url not in seen:
            seen.add(url)
            entries.append(QueueEntry(url=url))
            if len(entries) >= MAX_IMPORT_ITEMS:
                break
    if not entries:
        raise ValueError('No valid HTTP, HTTPS, or FTP URLs were found in this file.')
    return entries
