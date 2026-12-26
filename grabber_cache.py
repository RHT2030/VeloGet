"""Conditional request inventory stored alongside a published offline snapshot."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from zipfile import BadZipFile, ZIP_STORED, ZipFile


CACHE_NAME = '.wayline-inventory.zip'
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_CACHE_BYTES = 80 * 1024 * 1024


def validator(value):
    if isinstance(value, str) and 0 < len(value) <= 1024 and all(32 <= ord(char) < 127 for char in value):
        return value
    return ''


@dataclass(frozen=True)
class GrabResponse:
    url: str
    kind: str
    data: bytes
    charset: str | None
    etag: str = ''
    modified: str = ''


class GrabCache:
    def __init__(self, previous, origin_url):
        self.archive = None
        self._zip: ZipFile | None = None
        self.entries = {}
        if not previous:
            return
        index = Path(previous)
        if (index.name != 'index.html' or index.parent.name != 'site'
                or index.is_symlink() or index.is_junction()
                or index.parent.is_symlink() or index.parent.is_junction()
                or not index.is_file()):
            return
        path = index.parent.parent / CACHE_NAME
        try:
            if path.is_symlink() or path.is_junction() or not path.is_file():
                return
            if path.stat().st_size > MAX_CACHE_BYTES:
                return
            archive = ZipFile(path)
            try:
                data = self._read(archive, 'inventory.json', MAX_MANIFEST_BYTES)
                manifest = json.loads(data)
                if manifest.get('version') == 1 and manifest.get('seed') == origin_url:
                    entries = manifest['entries']
                    if isinstance(entries, dict) and len(entries) <= 1000:
                        self.entries = entries
                        self.archive = path
                        self._zip = archive
                        archive = None
            finally:
                if archive is not None:
                    archive.close()
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, BadZipFile):
            return

    def close(self):
        if self._zip is not None:
            try:
                self._zip.close()
            finally:
                self._zip = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    @staticmethod
    def _read(archive, name, limit):
        with archive.open(name) as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError('Offline inventory entry is too large.')
        return data

    def lookup(self, url, kinds, limit):
        if self.archive is None:
            return None
        entry = self.entries.get(url)
        if not isinstance(entry, dict):
            return None
        etag, modified = validator(entry.get('etag')), validator(entry.get('modified'))
        kind, charset, checksum = entry.get('kind'), entry.get('charset'), entry.get('sha256')
        if (not (etag or modified) or not isinstance(kind, str) or kind not in kinds
                or not isinstance(checksum, str) or len(checksum) != 64
                or not (charset is None or isinstance(charset, str) and len(charset) <= 100)):
            return None
        try:
            if self._zip is not None:
                data = self._read(self._zip, f'blobs/{checksum}', limit)
            else:
                with ZipFile(self.archive) as archive:
                    data = self._read(archive, f'blobs/{checksum}', limit)
        except (OSError, RuntimeError, ValueError, KeyError, BadZipFile):
            return None
        if sha256(data).hexdigest() == checksum:
            return GrabResponse(url, kind, data, charset, etag, modified)
        return None

    @staticmethod
    def write(path, seed, responses, check_cancel):
        entries, written = {}, set()
        with ZipFile(path, 'x', compression=ZIP_STORED) as archive:
            for response in responses:
                check_cancel()
                checksum = sha256(response.data).hexdigest()
                if checksum not in written:
                    archive.writestr(f'blobs/{checksum}', response.data)
                    written.add(checksum)
                entries[response.url] = {'kind': response.kind, 'charset': response.charset, 'sha256': checksum,
                                         'etag': response.etag, 'modified': response.modified}
            manifest = json.dumps({'version': 1, 'seed': seed, 'entries': entries}, ensure_ascii=False)
            if len(manifest.encode('utf-8')) > MAX_MANIFEST_BYTES:
                raise ValueError('The offline inventory exceeded its size limit.')
            archive.writestr('inventory.json', manifest)
