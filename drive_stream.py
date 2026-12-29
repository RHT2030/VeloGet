"""One approved browser response, bounded in memory and consumed by VeloGet."""
import base64
from collections import deque
import re
import secrets
from threading import Condition, Lock
import time

MAX_SIZE = 8 * 1024**3
CHUNK = 256 * 1024
DRIVE_URL = re.compile(r'https://drive\.usercontent\.google\.com/download\?id=[A-Za-z0-9_-]{1,256}')


class DriveStream:
    def __init__(self, size):
        self.size = size
        self._lock = Condition()
        self._parts = deque()
        self._offset = 0
        self._stop = None
        self.state = 'pending'
        self._expires = time.monotonic() + 300

    def start(self, stop):
        with self._lock:
            if self.state != 'pending':
                raise ValueError('Request a fresh download in Google Drive.')
            self._stop = stop
            self.state = 'ready'
            self._expires = time.monotonic() + 90

    def update(self, data):
        op = data.get('op')
        with self._lock:
            if op == 'status':
                return self.state
            if op == 'abort':
                if self.state != 'received':
                    self.close()
                return self.state
            if self.state != 'ready':
                raise ValueError('This transfer is not accepting data.')
            offset = data.get('offset')
            if type(offset) is not int or offset != self._offset:
                raise ValueError('Unexpected Drive file offset.')
            if op == 'finish':
                if self.size is not None and self.size != offset:
                    self.close()
                    raise ValueError('Incomplete Drive file.')
                self.state = 'received'
                self._lock.notify_all()
                return self.state
            payload = data.get('data')
            if op != 'push' or not isinstance(payload, str) or not 0 < len(payload) <= 349528:
                raise ValueError('Invalid Drive file chunk.')
            if len(self._parts) >= 4:
                self._expires = time.monotonic() + 90
                return 'busy'
            chunk = base64.b64decode(payload, validate=True)
            if not 0 < len(chunk) <= CHUNK or offset + len(chunk) > (self.size if self.size is not None else MAX_SIZE):
                raise ValueError('Invalid Drive file size.')
            self._parts.append(chunk)
            self._offset += len(chunk)
            self._expires = time.monotonic() + 90
            self._lock.notify_all()
            return self.state

    def read(self, n):
        from transfer import DownloadPaused
        with self._lock:
            while True:
                if self._stop is not None and self._stop.is_set():
                    raise DownloadPaused()
                if self.state == 'stopped':
                    raise ValueError('Google Drive transfer stopped. Download the file again from Drive.')
                if self._parts:
                    chunk = self._parts.popleft()
                    if len(chunk) > n:
                        self._parts.appendleft(chunk[n:])
                    return chunk[:n]
                if self.state == 'received':
                    return b''
                if self._expires < time.monotonic():
                    self.close()
                    raise ValueError('Google Drive stopped sending data. Try again from Drive.')
                self._lock.wait(.25)

    def expired(self):
        with self._lock:
            if self.state in ('received', 'stopped'):
                return True
            if self._expires <= time.monotonic():
                self.close()
                return True
            return False

    def close(self):
        with self._lock:
            self.state = 'stopped'
            self._parts.clear()
            self._lock.notify_all()


class DriveSessions:
    def __init__(self, callback):
        self.callback = callback
        self._sessions = {}
        self._lock = Lock()

    def sweep(self, shutdown=False):
        with self._lock:
            for receipt, (_, stream) in list(self._sessions.items()):
                if shutdown or stream.expired():
                    if shutdown:
                        stream.close()
                    del self._sessions[receipt]

    def handle(self, data, origin):
        if not origin or not self.callback:
            return 403, {'error': 'This Drive connection is unavailable.'}
        if data.get('op') == 'open':
            from bridge import _allowed_filename
            url, name, size = data.get('url'), data.get('filename'), data.get('bytes')
            if (not isinstance(url, str) or not DRIVE_URL.fullmatch(url)
                    or not isinstance(name, str) or not 0 < len(name) <= 180
                    or name.startswith('.') or name.endswith(('.', ' '))
                    or any(ord(c) < 32 or c in '/\\<>:"|?*\x7f' for c in name)
                    or not _allowed_filename(name, None, capture_all=True)
                    or name.lower().endswith(('.m3u8', '.m3u'))
                    or (size is not None and (type(size) is not int or not 0 <= size <= MAX_SIZE))):
                raise ValueError('Invalid Drive file details or file exceeds 8 GiB.')
            receipt = secrets.token_hex(16)
            stream = DriveStream(size)
            with self._lock:
                if len(self._sessions) >= 8:
                    return 503, {'error': 'Finish another Drive transfer first.'}
                self._sessions[receipt] = origin, stream
            try:
                self.callback(url, name, stream)
            except Exception:
                stream.close()
                return 503, {'error': 'Could not open the Drive download window.'}
            return 200, {'receipt': receipt, 'state': 'pending'}
        receipt = data.get('receipt')
        if not isinstance(receipt, str) or not re.fullmatch('[a-f0-9]{32}', receipt):
            raise ValueError('Invalid Drive receipt.')
        with self._lock:
            owner, stream = self._sessions.get(receipt, (None, None))
        if owner != origin:
            return 404, {'error': 'The Drive session has ended.'}
        return 200, {'state': stream.update(data)}
