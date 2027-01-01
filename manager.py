"""Persistent queue and its thread-safe handoff to transfer workers."""

from collections import Counter
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
import ftplib
import http.client
import json
import logging
import math
import ntpath
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
from stat import S_ISREG
from threading import Event, Lock, Thread
import time
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit
from urllib.error import HTTPError, URLError
from uuid import uuid4

from categories import CategoryRule, load_category_rules
from antivirus import scan_file
from hls import run_hls
from proxy_routing import sanitize_saved_proxy
from scheduling import MAX_QUEUE_RETRIES, QueueSchedule, load_queue_schedules
from transfer import (BandwidthPool, DownloadOptions, DownloadPaused, RollingQuota, _work_dir,
                      connection_host, discard_partial, run_download)
from windows_files import has_link_component


ACTIVE = frozenset({'Downloading', 'Pausing', 'Cancelling'})
RESUMABLE = frozenset({'Paused', 'Failed', 'Held'})
MEDIA = {'.mp4', '.mkv', '.webm', '.mov', '.mp3', '.m4a', '.wav', '.flac', '.ogg', '.avi', '.ts',
         '.m4v', '.mpg', '.mpeg', '.ogv', '.opus', '.aac', '.wma', '.wmv', '.flv', '.m2ts'}
SUBTITLES = {'.srt', '.vtt', '.ass', '.ssa', '.sub', '.idx', '.sup', '.smi', '.sbv', '.lrc', '.ttml', '.dfxp'}
IMAGES = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.heic', '.svg',
          '.avif', '.bmp', '.ico', '.tif', '.tiff', '.heif', '.psd'}
ARCHIVES = {'.zip', '.7z', '.rar', '.gz', '.bz2', '.xz', '.tar', '.iso',
            '.tgz', '.tbz2', '.zst', '.lz4', '.cab', '.img', '.vhd', '.vhdx', '.wim', '.toast'}
DOCUMENTS = {'.pdf', '.docx', '.doc', '.txt', '.csv', '.xlsx', '.pptx', '.epub', '.md',
             '.rtf', '.odt', '.ods', '.odp', '.mobi', '.azw3', '.djvu', '.json', '.xml',
             '.yaml', '.yml', '.parquet', '.sql', '.sqlite'}
PROGRAMS = {'.exe', '.msi', '.msix', '.apk', '.pkg', '.dmg', '.appimage', '.deb', '.rpm',
            '.msixbundle', '.appx', '.appxbundle', '.ipa', '.jar', '.whl', '.vsix', '.crx',
            '.xpi', '.wasm', '.bin'}
VALID_STATES = ACTIVE | RESUMABLE | {'Queued', 'Scheduled', 'Completed', 'Cancelled'}
AWAITING_BROWSER = 'Awaiting browser'
RETRY_DELAY_SECONDS = 30
MAX_RETRY_DELAY_SECONDS = 15 * 60


def _retryable(error):
    if isinstance(error, HTTPError):
        return error.code in {408, 425, 429} or error.code >= 500
    if isinstance(error, (FileExistsError, PermissionError, FileNotFoundError, IsADirectoryError, NotADirectoryError)):
        return False
    return isinstance(error, (OSError, URLError, http.client.HTTPException, EOFError, ftplib.error_temp))


def data_directory():
    local = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'Wayline Downloads'
    return Path(os.environ.get('WAYLINE_DATA_DIR') or local).resolve()


def sanitize_source_page(value) -> str:
    if not isinstance(value, str):
        return ''
    text = value.strip()
    if not text or len(text) > 8192 or re.search(r'[\x00-\x20\x7f\\]', text):
        return ''
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        return ''
    if (parsed.scheme.lower() not in {'http', 'https'} or not parsed.hostname or port == 0
            or parsed.username is not None or parsed.password is not None):
        return ''
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.query, ''))


def is_expired_link_error(error: str) -> bool:
    if not isinstance(error, str) or not error:
        return False
    lowered = error.casefold()
    if any(code in lowered for code in (' 401', ' 403', ' 404', ' 410', 'http error 401',
                                        'http error 403', 'http error 404', 'http error 410')):
        return True
    return any(term in lowered for term in ('expired', 'forbidden', 'unauthorized', 'access denied',
                                            'token', 'signature', 'signed url', '410 gone'))


def validate_url(value):
    value = value.strip()
    if len(value) > 8192 or re.search(r'[\x00-\x20\x7f]', value):
        raise ValueError('Enter a complete HTTP, HTTPS, or FTP URL with spaces encoded as %20.')
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError as exc:
        raise ValueError('The URL has an invalid host or port.') from exc
    if url.scheme not in {'http', 'https', 'ftp'} or not url.hostname or port == 0:
        raise ValueError('Enter a complete HTTP, HTTPS, or FTP URL.')
    if url.username is not None or url.password is not None:
        raise ValueError('Enter credentials in the Authentication fields.')
    return urlunsplit((url.scheme, url.netloc, url.path, url.query, ''))


def filename_for(url, preferred=''):
    candidate = preferred.strip() or unquote(urlsplit(url).path.rsplit('/', 1)[-1])
    # Bidirectional overrides can make an executable appear to have a different extension.
    candidate = re.sub(r'[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]', '_', candidate)
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', candidate).strip(' .') or 'download'
    suffix = Path(clean).suffix[:24]
    clean = clean[: 160 - len(suffix)].rstrip(' .') + suffix if len(clean) > 160 else clean
    return '_' + clean if ntpath.isreserved(clean) else clean


def is_hls(url):
    parsed = urlsplit(url)
    return parsed.scheme in {'http', 'https'} and unquote(parsed.path).lower().endswith('.m3u8')


def category_for(name):
    suffix = Path(name).suffix.lower()
    for label, extensions in [('Media', MEDIA), ('Subtitles', SUBTITLES), ('Images', IMAGES),
                              ('Archives', ARCHIVES), ('Documents', DOCUMENTS), ('Programs', PROGRAMS)]:
        if suffix in extensions:
            return label
    return 'Other'


@dataclass
class Settings:
    folder: str = field(default_factory=lambda: str(Path.home() / 'Downloads'))
    concurrent: int = 3
    connections: int = 8
    host_connections: dict[str, int] = field(default_factory=dict)
    limit_kib: int = 0
    global_limit_kib: int = 0
    quota_mib: int = 0
    quota_minutes: int = 60
    retries: int = 3
    queue_retry_limit: int = 3
    proxy: str = ''
    proxy_bypass: str = ''
    clipboard: bool = True
    clipboard_files_only: bool = True
    show_completion: bool = True
    show_transfer_window: bool = True
    scan_downloads: bool = False
    scan_executable: str = ''
    scan_arguments: str = ''
    completion_sound: str = ''
    start_at_signin: bool = True
    close_to_tray: bool = True
    update_mode: str = 'download'
    notified_release: str = ''
    last_update_check: int = 0
    partial_folder: str = ''
    login_origins: list[str] = field(default_factory=list)
    transfer_columns: list[str] = field(default_factory=list)
    transfer_column_widths: dict[str, int] = field(default_factory=dict)
    window_geometry: list[int] = field(default_factory=list)
    bridge_enabled: bool = True
    bridge_token: str = field(default_factory=lambda: uuid4().hex + uuid4().hex)
    confirm_browser_downloads: bool = True
    onboarding_seen: bool = False
    appearance: str = 'day'
    appearance_mode: str = 'system'
    calibre_edition: str = 'ObsidianVermilion'
    glass_frost: int = 55
    queue_paused: bool = False
    held_queues: list[str] = field(default_factory=list)
    queue_schedules: dict[str, QueueSchedule] = field(default_factory=dict)
    category_rules: list[CategoryRule] = field(default_factory=list)
    category_folders: dict[str, str] = field(default_factory=dict)


@dataclass
class Job:
    id: str
    url: str
    target: str
    category: str
    queue: str = 'Main'
    status: str = 'Queued'
    created: float = field(default_factory=time.time)
    due: float | None = None
    received: int = 0
    total: int | None = None
    error: str = ''
    window_paused: bool = False
    expected_bytes: int | None = None
    retry_count: int = 0
    retry_at: float | None = None
    completed_at: float = 0
    sync_checked: float = 0
    sync_error: str = ''
    speed_limit_kib: int | None = None
    partial_folder: str = ''
    notes: str = ''
    resumable: bool | None = None
    etag: str = ''
    last_modified: str = ''
    source_page: str = ''
    source_refreshed: bool = False
    browser_handoff: str = ''
    browser_source: bool = False
    drive_session: bool = False

    @property
    def name(self):
        return Path(self.target).name


@dataclass
class Worker:
    stop: Event
    started: float
    action: str = ''
    refresh: bool = False
    bandwidth: BandwidthPool | None = None
    scanning: Event = field(default_factory=Event)


class QueueInUse(RuntimeError):
    pass


def _drive_file_id(url):
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {'http', 'https'}:
        return ''
    host = (parsed.hostname or '').lower()
    if host not in {'drive.google.com', 'drive.usercontent.google.com', 'docs.google.com'}:
        return ''
    match = re.fullmatch(r'/file/d/([A-Za-z0-9_-]+)(?:/.*)?', parsed.path)
    if match:
        return match.group(1)
    if parsed.path.rstrip('/') in {'/uc', '/open', '/download'}:
        ids = parse_qs(parsed.query).get('id', [])
        if len(ids) == 1 and re.fullmatch(r'[A-Za-z0-9_-]+', ids[0]):
            return ids[0]
    return ''


def is_drive_download(url):
    """Whether a URL identifies a stable Google Drive file."""
    try:
        return bool(_drive_file_id(url))
    except (TypeError, ValueError):
        return False


def download_identity(url):
    """Keep meaningful URL queries; Drive transport tokens do not change its file ID."""
    drive_id = _drive_file_id(url)
    if drive_id:
        return ('drive', drive_id)
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    port = parsed.port
    if port == {'http': 80, 'https': 443, 'ftp': 21}.get(scheme):
        port = None
    return (scheme, (parsed.hostname or '').lower(), port, parsed.path or '/', parsed.query)


@dataclass(frozen=True)
class DuplicateMatch:
    index: int
    url: str
    reason: str
    target: str = ''
    job_id: str = ''
    status: str = ''


class DuplicateDownload(ValueError):
    def __init__(self, duplicates):
        self.duplicates = list(duplicates)
        super().__init__('This download already exists. Choose to skip it or download another copy.')


class _BatchTargets:
    """Share directory and filename lookups within one synchronous batch."""

    def __init__(self, jobs):
        jobs = list(jobs)
        self.reserved = {os.path.normcase(job.target) for job in jobs}
        self.directories = {}
        self.next_suffix = {}
        self.by_url = {}
        self.by_target = {}
        for job in jobs:
            if job.status != 'Cancelled':
                self.remember(job)

    def remember(self, job):
        self.by_target.setdefault(os.path.normcase(job.target), job)
        try:
            self.by_url.setdefault(download_identity(job.url), job)
        except (TypeError, ValueError):
            pass

    def directory(self, folder):
        if folder not in self.directories:
            self.directories[folder] = Path(folder).expanduser().resolve()
        return self.directories[folder]

    def reserve(self, directory, name):
        original = directory / name
        key = os.path.normcase(str(original))
        index = self.next_suffix.get(key, 1)
        while True:
            target = original if index == 1 else directory / f'{original.stem} ({index}){original.suffix}'
            candidate = os.path.normcase(str(target))
            if (candidate not in self.reserved and not target.exists()
                    and not target.is_symlink() and not target.is_junction()):
                self.reserved.add(candidate)
                self.next_suffix[key] = index + 1
                return target
            index += 1


class Manager:
    def __init__(self, directory=None):
        self.directory = Path(directory or data_directory()).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.state_file = self.directory / 'queue.json'
        self.lock_file = self.directory / 'queue.lock'
        self._lock_handle = self.lock_file.open('a+b')
        if os.name == 'nt':
            import msvcrt
            if self._lock_handle.seek(0, os.SEEK_END) == 0:
                self._lock_handle.write(b'\0')
                self._lock_handle.flush()
            self._lock_handle.seek(0)
            try:
                msvcrt.locking(self._lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                self._lock_handle.close()
                raise QueueInUse('Wayline Downloads is already using this queue.') from exc
        self.settings = Settings()
        self.jobs = {}
        self.saved_error = ''
        self._events = SimpleQueue()
        self._quota = None
        self._progress = {}
        self._segments = {}
        self._metadata = {}
        self._progress_lock = Lock()
        self._workers = {}
        self._credentials = {}
        self._headers: dict[str, dict[str, str]] = {}
        self._drive_streams = {}
        self.speeds = {}
        self._dirty = False
        self._last_save = 0.0
        self.closing = False
        self._write_lock = Lock()
        self._save_state_lock = Lock()
        self._pending_payload: str | None = None
        self._save_event = Event()
        self._save_stop = Event()
        self._save_thread: Thread | None = None
        try:
            self._quota = RollingQuota(self.directory / 'quota.json')
            self._shared_bandwidth = BandwidthPool(quota=self._quota)
            self._load()
            self._configure_quota()
        except Exception:
            self._lock_handle.close()
            raise

    def _load(self):
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding='utf-8'))
            settings_fields = {item.name for item in fields(Settings)}
            self.settings = Settings(**{key: value for key, value in data['settings'].items()
                                        if key in settings_fields})
            self.settings.concurrent = min(12, max(1, int(self.settings.concurrent)))
            self.settings.connections = min(32, max(1, int(self.settings.connections)))
            saved_limits = self.settings.host_connections
            self.settings.host_connections = {}
            if isinstance(saved_limits, dict):
                for host, limit in list(saved_limits.items())[:100]:
                    if type(limit) is int and 1 <= limit <= 32:
                        try:
                            self.settings.host_connections[connection_host(host)] = limit
                        except ValueError:
                            continue
            self.settings.retries = min(10, max(0, int(self.settings.retries)))
            self.settings.queue_retry_limit = min(MAX_QUEUE_RETRIES, max(0, int(self.settings.queue_retry_limit)))
            self.settings.limit_kib = max(0, int(self.settings.limit_kib))
            self.settings.global_limit_kib = max(0, int(self.settings.global_limit_kib))
            self.settings.quota_mib = max(0, int(self.settings.quota_mib))
            self.settings.quota_minutes = max(1, int(self.settings.quota_minutes))
            self.settings.proxy, proxy_scrubbed = sanitize_saved_proxy(self.settings.proxy)
            if proxy_scrubbed:
                self._dirty = True
            if not isinstance(self.settings.proxy_bypass, str):
                self.settings.proxy_bypass = ''
                self._dirty = True
            else:
                clean_bypass = re.sub(r'[\x00-\x1f\x7f]+', ' ', self.settings.proxy_bypass).strip()[:2048]
                if clean_bypass != self.settings.proxy_bypass:
                    self.settings.proxy_bypass = clean_bypass
                    self._dirty = True
            if 'appearance_mode' not in data['settings']:
                self.settings.appearance_mode = {'day': 'light', 'night': 'dark'}.get(self.settings.appearance, 'system')
            if self.settings.appearance_mode not in {'system', 'light', 'dark'}:
                self.settings.appearance_mode = 'system'
            if self.settings.calibre_edition not in {'ObsidianVermilion', 'WarmBrass', 'TitaniumIce', 'EmeraldCalibre'}:
                self.settings.calibre_edition = 'ObsidianVermilion'
            if not isinstance(self.settings.category_folders, dict):
                self.settings.category_folders = {}
            saved_origins = self.settings.login_origins
            if isinstance(saved_origins, list):
                from site_logins import origin as _login_origin
                clean_origins = []
                for entry in saved_origins[:100]:
                    if isinstance(entry, str):
                        try:
                            normalized_origin = _login_origin(entry)
                            if normalized_origin not in clean_origins:
                                clean_origins.append(normalized_origin)
                        except ValueError:
                            continue
                if clean_origins != saved_origins:
                    self._dirty = True
                self.settings.login_origins = clean_origins
            else:
                self.settings.login_origins = []
                self._dirty = True
            for text_field in ('scan_executable', 'scan_arguments', 'completion_sound', 'partial_folder'):
                val = getattr(self.settings, text_field)
                if not isinstance(val, str):
                    setattr(self.settings, text_field, '')
                    self._dirty = True
            self.settings.glass_frost = min(100, max(0, int(self.settings.glass_frost)))
            self.settings.close_to_tray = bool(self.settings.close_to_tray)
            if self.settings.update_mode not in ('manual', 'notify', 'download', 'install'):
                self.settings.update_mode = 'notify'
            if (not isinstance(self.settings.notified_release, str)
                    or not re.fullmatch(r'[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,5}', self.settings.notified_release)):
                self.settings.notified_release = ''
            if type(self.settings.last_update_check) is not int or self.settings.last_update_check < 0:
                self.settings.last_update_check = 0
            self.settings.confirm_browser_downloads = bool(self.settings.confirm_browser_downloads)
            self.settings.clipboard_files_only = bool(self.settings.clipboard_files_only)
            self.settings.onboarding_seen = bool(self.settings.onboarding_seen)
            raw_widths = self.settings.transfer_column_widths
            self.settings.transfer_column_widths = {}
            if isinstance(raw_widths, dict):
                for col, width in list(raw_widths.items())[:20]:
                    if isinstance(col, str) and type(width) is int and 40 <= width <= 1200:
                        self.settings.transfer_column_widths[col] = width
            raw_geom = self.settings.window_geometry
            if (isinstance(raw_geom, list) and len(raw_geom) == 5
                    and all(type(val) is int for val in raw_geom)
                    and 640 <= raw_geom[2] <= 8000 and 480 <= raw_geom[3] <= 5000):
                self.settings.window_geometry = list(raw_geom)
            else:
                self.settings.window_geometry = []
            if not isinstance(self.settings.held_queues, list):
                self.settings.held_queues = []
            self.settings.queue_schedules = load_queue_schedules(self.settings.queue_schedules)
            self.settings.category_rules = load_category_rules(self.settings.category_rules)
            job_fields = {item.name for item in fields(Job)}
            for raw in data['jobs']:
                job = Job(**{key: value for key, value in raw.items() if key in job_fields})
                if type(job.speed_limit_kib) is not int or job.speed_limit_kib < 0:
                    job.speed_limit_kib = None
                job.retry_count = min(MAX_QUEUE_RETRIES, max(0, int(job.retry_count)))
                job.source_page = sanitize_source_page(job.source_page)
                job.source_refreshed = bool(job.source_refreshed)
                if job.browser_handoff not in ('start', 'later'):
                    job.browser_handoff = ''
                job.browser_source = bool(job.browser_source or job.browser_handoff)
                if (not isinstance(job.retry_at, (int, float)) or not math.isfinite(job.retry_at)
                        or job.status != 'Scheduled'):
                    job.retry_at = None
                elif job.retry_at is not None:
                    job.due = job.retry_at
                for field_name in ('completed_at', 'sync_checked'):
                    stamp = getattr(job, field_name)
                    if type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp < 0:
                        setattr(job, field_name, 0)
                if job.status == 'Cancelling' or (not job.browser_handoff and job.expected_bytes is not None
                                                  and job.status in ACTIVE | {'Queued', 'Scheduled'}):
                    self._cancel(job)
                    self._dirty = True
                elif job.browser_handoff and job.status == AWAITING_BROWSER:
                    pass
                elif job.browser_handoff and job.status in {'Downloading', 'Pausing'}:
                    job.status, job.window_paused = 'Queued', False
                    self._dirty = True
                elif job.status == 'Pausing' and job.window_paused:
                    job.status, job.window_paused = 'Queued', False
                    self._dirty = True
                elif job.status in ACTIVE or job.status not in VALID_STATES:
                    job.status = 'Paused'
                    self._dirty = True
                self.jobs[job.id] = job
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            self.jobs.clear()
            self.settings = Settings()
            recovery = self.directory / f'queue-recovery-{uuid4().hex[:10]}.json'
            try:
                self.state_file.rename(recovery)
            except OSError as move_error:
                raise RuntimeError(f'Wayline could not safely recover its queue: {move_error}') from exc
            self.saved_error = f'Queue could not be read. A recovery copy is at {recovery}.'

    def _write_state_atomic(self, payload: str):
        pending = self.state_file.with_suffix('.tmp')
        with pending.open('w', encoding='utf-8') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, self.state_file)

    def _save_loop(self):
        while not self._save_stop.is_set():
            self._save_event.wait()
            self._save_event.clear()
            # Claim the snapshot only after acquiring the writer lock. Otherwise
            # a newer forced save can finish before this snapshot reaches disk.
            with self._write_lock:
                if self._save_stop.is_set():
                    return
                with self._save_state_lock:
                    payload = self._pending_payload
                    self._pending_payload = None
                if payload is None:
                    continue
                try:
                    self._write_state_atomic(payload)
                except OSError:
                    self._dirty = True
                    logging.getLogger(__name__).debug('Background state save failed', exc_info=True)

    def _ensure_save_thread(self):
        with self._save_state_lock:
            if self._save_thread is not None and self._save_thread.is_alive():
                return
            self._save_stop.clear()
            self._save_thread = Thread(target=self._save_loop, name='veloget-state-save', daemon=True)
            self._save_thread.start()

    def save(self, force=False):
        if not self._dirty or (not force and time.monotonic() - self._last_save < 2):
            return
        # Jobs contain only scalar fields. Keep dynamic runtime attributes
        # (including any transient session data) out of the persisted schema.
        keys = tuple(f.name for f in fields(Job))
        snapshot = {'version': 1, 'settings': asdict(self.settings),
                    'jobs': [{key: getattr(job, key) for key in keys} for job in self.jobs.values()]}
        payload = json.dumps(snapshot, ensure_ascii=False, separators=(',', ':'))
        if force:
            with self._write_lock:
                with self._save_state_lock:
                    self._pending_payload = None
                self._write_state_atomic(payload)
                self._dirty = False
        else:
            self._ensure_save_thread()
            with self._save_state_lock:
                self._pending_payload = payload
                self._dirty = False
            self._save_event.set()
        self._last_save = time.monotonic()

    def changed(self):
        self._dirty = True
        self.save(force=True)

    def _configure_quota(self):
        self._quota.configure(self.settings.quota_mib * 1024 * 1024, self.settings.quota_minutes * 60)

    def apply_speed_limits(self):
        self._shared_bandwidth.set_limit(self.settings.global_limit_kib)
        for job_id, worker in self._workers.items():
            if worker.bandwidth is not None:
                worker.bandwidth.set_limit(self.effective_limit(self.jobs[job_id]))

    def effective_limit(self, job):
        return self.settings.limit_kib if job.speed_limit_kib is None else job.speed_limit_kib

    def change_address(self, job, address):
        if job.status not in RESUMABLE or job.id in self._workers:
            raise ValueError('Pause the transfer before changing its address.')
        address = validate_url(address)
        if address == job.url:
            return
        if is_hls(address) != is_hls(job.url):
            raise ValueError('Choose the same kind of source, either a playlist or a direct file.')
        self._credentials.pop(job.id, None)
        self._headers.pop(job.id, None)
        self._release_drive(job)
        job.drive_session = False
        with self._progress_lock:
            self._segments.pop(job.id, None)
            self._metadata.pop(job.id, None)
            self._progress.pop(job.id, None)
        job.url, job.status, job.error = address, 'Held', ''
        job.received, job.total, job.expected_bytes = 0, None, None
        job.resumable, job.etag, job.last_modified = None, '', ''
        job.due, job.retry_at, job.retry_count = None, None, 0
        self.changed()

    def _target(self, directory, name):
        return _BatchTargets(self.jobs.values()).reserve(directory, name)

    def refresh_address(self, job, address, *, source_page: str = '', auto_resume: bool = False):
        """Update an expired or broken job URL while preserving verified partial bytes."""
        if job.status not in RESUMABLE or job.id in self._workers:
            raise ValueError('Pause the transfer before refreshing its download address.')
        address = validate_url(address)
        if is_hls(address) != is_hls(job.url):
            raise ValueError('Choose the same kind of source, either a playlist or a direct file.')
        if address == job.url and not auto_resume:
            return
        self._credentials.pop(job.id, None)
        self._headers.pop(job.id, None)
        self._release_drive(job)
        job.drive_session = False
        clean_page = sanitize_source_page(source_page)
        if clean_page:
            job.source_page = clean_page
        preserve_partial = (not is_hls(address)) and job.received > 0
        if not preserve_partial:
            with self._progress_lock:
                self._segments.pop(job.id, None)
                self._metadata.pop(job.id, None)
                self._progress.pop(job.id, None)
            job.received, job.total, job.expected_bytes = 0, None, None
            job.resumable, job.etag, job.last_modified = None, '', ''
            job.source_refreshed = False
        else:
            job.source_refreshed = True
        job.url = address
        job.error = ''
        job.due, job.retry_at, job.retry_count = None, None, 0
        job.status = 'Queued' if auto_resume else 'Held'
        self.changed()

    def _addition_plans(self, urls, folder, name, category, batch):
        validated = [(index, validate_url(url)) for index, url in enumerate(urls) if url.strip()]
        if not validated:
            raise ValueError('Enter at least one download URL.')
        plans = []
        category = category.strip()
        for index, url in validated:
            filename = filename_for(url, name if len(validated) == 1 else '')
            if is_hls(url):
                filename = filename_for(url, f'{Path(filename).stem}.ts')
            rule = next((rule for rule in self.settings.category_rules
                         if (not category or rule.name == category) and rule.matches(url, filename)), None)
            resolved_category = category or (rule.name if rule else category_for(filename))
            remembered_folder = self.settings.category_folders.get(resolved_category, '')
            directory = batch.directory(folder or (rule.folder if rule else '') or remembered_folder or self.settings.folder)
            plans.append((index, url, filename, directory, resolved_category))
        return plans

    def _duplicate_plans(self, plans, batch, explicit_name=False):
        duplicates, seen = [], set()
        for index, url, filename, directory, _category in plans:
            identity = download_identity(url)
            previous = batch.by_url.get(identity)
            if previous is not None:
                duplicates.append(DuplicateMatch(index, url, 'url', previous.target, previous.id, previous.status))
            elif identity in seen:
                duplicates.append(DuplicateMatch(index, url, 'batch', str(directory / filename)))
            elif explicit_name or Path(filename).suffix:
                target = directory / filename
                target_job = batch.by_target.get(os.path.normcase(str(target))) if explicit_name else None
                if target_job is not None:
                    duplicates.append(DuplicateMatch(index, url, 'target', target_job.target,
                                                     target_job.id, target_job.status))
                elif target.is_file():
                    duplicates.append(DuplicateMatch(index, url, 'disk', str(target)))
            seen.add(identity)
        return duplicates

    def _target_batch(self):
        # The review dialog may ask on each keystroke. Reuse parsed URL
        # identities while checking mutable jobs for renames, edits and removals.
        key = [(id(j), j.url, j.target, j.status == 'Cancelled') for j in self.jobs.values()]
        if key != getattr(self, '_target_key', None):
            self._target_index = _BatchTargets(self.jobs.values())
            self._target_key = key
        batch = _BatchTargets(())
        batch.by_url = self._target_index.by_url.copy()
        batch.by_target = self._target_index.by_target.copy()
        batch.reserved = self._target_index.reserved.copy()
        return batch

    def check_duplicates(self, urls, *, folder='', name='', category=''):
        """Inspect an addition without creating directories, reserving names, or saving."""
        batch = self._target_batch()
        plans = self._addition_plans(urls, folder, name, category, batch)
        return self._duplicate_plans(plans, batch, len(plans) == 1 and bool(name.strip()))

    def add(self, urls, *, folder='', name='', category='', queue='Main', hold=False, due=None,
            username='', password='', expected_bytes=None, source_page='', request_headers=None,
            allow_duplicates=False, browser_source=False, _save=True, _handoff=None, _batch=None,
            _check_target=True, browser_stream=None):
        batch = _batch or self._target_batch()
        plans = self._addition_plans(urls, folder, name, category, batch)
        if browser_stream is not None and (len(plans) != 1 or not is_drive_download(plans[0][1]) or hold or due):
            raise ValueError('Choose one Drive file to download now.')
        if expected_bytes is not None and (type(expected_bytes) is not int or expected_bytes <= 0 or len(plans) != 1):
            raise ValueError('A browser handoff requires one file with a known size.')
        if not allow_duplicates:
            duplicates = self._duplicate_plans(plans, batch,
                                               _check_target and len(plans) == 1 and bool(name.strip()))
            if duplicates:
                raise DuplicateDownload(duplicates)
        for directory in {plan[3] for plan in plans}:
            directory.mkdir(parents=True, exist_ok=True)
            if not directory.is_dir():
                raise ValueError('Choose a download folder.')
        items = []
        clean_page = sanitize_source_page(source_page)
        clean_headers = {}
        if isinstance(request_headers, dict):
            for header_key in ('referer', 'user_agent', 'cookies'):
                val = request_headers.get(header_key, '')
                if isinstance(val, str) and val.strip():
                    clean_headers[header_key] = val.strip()
        for _index, url, filename, directory, job_category in plans:
            target = batch.reserve(directory, filename)
            status = 'Scheduled' if due and due > time.time() else 'Held' if hold else 'Queued'
            job_id, handoff_choice = _handoff or (uuid4().hex, '')
            job = Job(job_id, url, str(target), job_category,
                      queue.strip() or 'Main', AWAITING_BROWSER if _handoff else status,
                      due=due if status == 'Scheduled' else None, browser_handoff=handoff_choice,
                      browser_source=bool(browser_source or _handoff or browser_stream is not None),
                      drive_session=browser_stream is not None,
                      expected_bytes=expected_bytes, partial_folder=self.settings.partial_folder,
                      source_page=clean_page)
            self.jobs[job.id] = job
            if browser_stream is not None:
                self._drive_streams[job.id] = browser_stream
            batch.remember(job)
            if username:
                self._credentials[job.id] = (username, password)
            if clean_headers:
                self._headers[job.id] = dict(clean_headers)
            items.append(job)
        if _save:
            self.changed()
        else:
            self._dirty = True
        return items

    def stage_browser_handoff(self, receipt, url, *, later, **options):
        previous = self.jobs.get(receipt)
        if previous is not None:
            return previous
        job, = self.add([url], hold=later, _save=False, _handoff=(receipt, 'later' if later else 'start'), **options)
        try:
            self.changed()
        except OSError:
            self.jobs.pop(job.id, None)
            self._headers.pop(job.id, None)
            raise
        return job

    def activate_browser_handoff(self, receipt):
        job = self.jobs.get(receipt)
        if job is None or not job.browser_handoff:
            return None
        if job.status == AWAITING_BROWSER:
            previous_due = job.due
            if job.browser_handoff == 'start':
                job.status = 'Queued'
            elif job.due and job.due > time.time():
                job.status = 'Scheduled'
            else:
                job.status, job.due = 'Held', None
            try:
                self.changed()
            except OSError:
                job.status, job.due = AWAITING_BROWSER, previous_due
                raise
        return job

    def discard_browser_handoff(self, receipt):
        job = self.jobs.get(receipt)
        if job is None or not job.browser_handoff or job.status != AWAITING_BROWSER:
            return
        self.jobs.pop(receipt)
        saved_headers = self._headers.pop(receipt, None)
        try:
            self.changed()
        except OSError:
            self.jobs[receipt] = job
            if saved_headers is not None:
                self._headers[receipt] = saved_headers
            raise

    def import_entries(self, entries, *, allow_duplicates=False) -> list[Job]:
        """Batch-import structured QueueEntry records with a single durable fsync."""
        imported = []
        batch = _BatchTargets(self.jobs.values())
        for entry in entries:
            try:
                jobs = self.add(
                    [entry.url],
                    name=entry.filename,
                    category=entry.category,
                    queue=entry.queue,
                    hold=entry.hold,
                    _save=False,
                    _batch=batch,
                    allow_duplicates=allow_duplicates,
                    _check_target=False,
                )
            except (OSError, ValueError):
                continue
            if jobs:
                jobs[0].speed_limit_kib = entry.speed_limit_kib
                jobs[0].notes = entry.notes
                imported.append(jobs[0])
        if imported:
            self.changed()
        return imported

    def credentials(self, job, username, password):
        if username:
            self._credentials[job.id] = (username, password)
        else:
            self._credentials.pop(job.id, None)

    def _release_drive(self, job):
        stream = self._drive_streams.pop(job.id, None)
        if stream is not None:
            stream.close()

    def pause(self, selected):
        for job in selected:
            worker = self._workers.get(job.id)
            if worker and worker.action in {'', 'window'}:
                if not worker.refresh:
                    job.status = 'Pausing'
                    job.window_paused = False
                worker.action = 'pause'
                worker.stop.set()
            elif job.status in {'Queued', 'Scheduled', 'Held'}:
                self._release_drive(job)
                job.status, job.due, job.retry_at = 'Paused', None, None
        self.changed()

    def resume(self, selected):
        for job in selected:
            if job.status in RESUMABLE or job.status == 'Scheduled':
                job.status, job.due, job.error = 'Queued', None, ''
                job.retry_count, job.retry_at = 0, None
        self.changed()

    def schedule(self, selected, due):
        if not isinstance(due, (int, float)) or not math.isfinite(due) or due <= time.time():
            raise ValueError('Choose a start time in the future.')
        for job in selected:
            if job.status in RESUMABLE | {'Queued', 'Scheduled'}:
                job.status, job.due, job.error = 'Scheduled', due, ''
                job.retry_count, job.retry_at = 0, None
        self.changed()

    def move_priority(self, selected, direction):
        """Move selected waiting jobs one place in the persisted dispatch order."""
        if direction == 'up' or (type(direction) is int and direction == -1):
            step = -1
        elif direction == 'down' or (type(direction) is int and direction == 1):
            step = 1
        else:
            raise ValueError("Choose 'up' or 'down' for queue priority.")
        waiting = [job for job in self.jobs.values() if job.status in RESUMABLE | {'Queued', 'Scheduled'}]
        selected_ids = {job.id for job in selected}
        original = [job.id for job in waiting]
        indices = range(1, len(waiting)) if step < 0 else range(len(waiting) - 2, -1, -1)
        for index in indices:
            neighbor = index + step
            if waiting[index].id in selected_ids and waiting[neighbor].id not in selected_ids:
                waiting[index], waiting[neighbor] = waiting[neighbor], waiting[index]
        if original == [job.id for job in waiting]:
            return False
        reordered = iter(waiting)
        jobs = [next(reordered) if job.status in RESUMABLE | {'Queued', 'Scheduled'} else job
                for job in self.jobs.values()]
        self.jobs = {job.id: job for job in jobs}
        self.changed()
        return True

    def queue_held(self, group=''):
        return group in self.settings.held_queues if group else self.settings.queue_paused

    def toggle_queue(self, group=''):
        if not group:
            self.settings.queue_paused = not self.settings.queue_paused
        elif group in self.settings.held_queues:
            self.settings.held_queues.remove(group)
        else:
            self.settings.held_queues.append(group)
        self.changed()

    @staticmethod
    def _cancel(job):
        job.window_paused = False
        job.source_refreshed = False
        job.browser_handoff = ''
        job.retry_at = None
        try:
            discard_partial(job.target, job.partial_folder)
        except (OSError, ValueError) as exc:
            job.status, job.error = 'Failed', f'Partial cleanup failed: {exc}'
            return
        job.status, job.received, job.total, job.due, job.error = 'Cancelled', 0, None, None, ''

    def cancel(self, selected):
        for job in selected:
            if job.status in {'Completed', 'Cancelled', AWAITING_BROWSER}:
                continue
            worker = self._workers.get(job.id)
            if worker:
                worker.action = 'cancel'
                job.status = 'Cancelling'
                job.window_paused = False
                worker.stop.set()
            else:
                self._release_drive(job)
                self._cancel(job)
                self._credentials.pop(job.id, None)
                self._headers.pop(job.id, None)
                with self._progress_lock:
                    self._segments.pop(job.id, None)
                    self._metadata.pop(job.id, None)
        self.changed()

    def remove(self, selected):
        for job in selected:
            if job.status == AWAITING_BROWSER:
                continue
            worker = self._workers.get(job.id)
            if worker is not None and worker.refresh:
                worker.action = 'remove'
                worker.stop.set()
                continue
            if job.status in ACTIVE:
                continue
            if job.status != 'Completed':
                self._release_drive(job)
                self._cancel(job)
                if job.status == 'Failed':
                    continue
            self.jobs.pop(job.id, None)
            self._credentials.pop(job.id, None)
            self._headers.pop(job.id, None)
            with self._progress_lock:
                self._segments.pop(job.id, None)
                self._metadata.pop(job.id, None)
                self._progress.pop(job.id, None)
        self.changed()

    def delete_with_file(self, selected):
        """Remove inactive entries and delete their completed regular files from disk."""
        errors = []
        for job in selected:
            worker = self._workers.get(job.id)
            if job.status in ACTIVE or worker is not None:
                if worker is not None and worker.refresh:
                    errors.append(f'{job.name}: refresh is currently running; wait for it to finish.')
                continue
            self._release_drive(job)
            if job.status == 'Completed':
                target = Path(job.target)
                try:
                    if has_link_component(target):
                        raise ValueError('The saved file path contains a symbolic link or junction.')
                    if target.exists() and target.is_file():
                        target.unlink()
                except (OSError, ValueError) as exc:
                    errors.append(f'{job.name}: {exc}')
                    continue
            else:
                self._cancel(job)
                if job.status == 'Failed':
                    errors.append(f'{job.name}: {job.error}')
                    continue
            self.jobs.pop(job.id, None)
            self._credentials.pop(job.id, None)
            self._headers.pop(job.id, None)
            with self._progress_lock:
                self._segments.pop(job.id, None)
                self._metadata.pop(job.id, None)
        self.changed()
        if errors:
            raise OSError('; '.join(errors))

    def remember_category_folder(self, category: str, folder: str):
        if category and folder and Path(folder).is_absolute():
            self.settings.category_folders[category] = folder
            self._dirty = True

    def quota_snapshot(self) -> dict:
        return self._quota.snapshot() if self._quota is not None else {
            'limit_bytes': 0, 'period_seconds': 3600, 'used_bytes': 0, 'remaining_bytes': None, 'retry_after': 0.0
        }

    def segments_snapshot(self) -> dict[str, list[int]]:
        with self._progress_lock:
            return {job_id: list(values) for job_id, values in self._segments.items()}

    def segments(self, job: Job, live_map: dict[str, list[int]] | None = None) -> list[int]:
        if job.status == 'Completed':
            return [100] * 8
        if job.status in {'Queued', 'Held', 'Scheduled', 'Cancelled'} and not job.received:
            return [0] * 8
        if live_map is not None:
            live = live_map.get(job.id)
        else:
            with self._progress_lock:
                live = self._segments.get(job.id)
        if live and len(live) == 8:
            return list(live)
        if job.total and job.total > 0 and job.received > 0:
            pct = max(0.0, min(100.0, job.received / job.total * 100.0))
            full = int(pct // 12.5)
            rem = round((pct - full * 12.5) / 12.5 * 100)
            out = [100] * min(8, full)
            if len(out) < 8:
                out.append(max(0, min(100, rem)))
            while len(out) < 8:
                out.append(0)
            return out
        return [0] * 8

    def refreshing(self, job):
        worker = self._workers.get(job.id)
        return worker is not None and worker.refresh

    def scanning(self, job):
        worker = self._workers.get(job.id)
        return worker is not None and worker.scanning.is_set()

    def pause_all(self) -> int:
        targets = [job for job in self.jobs.values()
                   if job.status in {'Downloading', 'Queued', 'Held', 'Scheduled'} or job.window_paused]
        if targets:
            self.pause(targets)
        return len(targets)

    def resume_all(self) -> int:
        targets = [job for job in self.jobs.values() if job.status in RESUMABLE | {'Scheduled'}]
        if targets:
            self.resume(targets)
        return len(targets)

    def retry_failed(self) -> int:
        targets = [job for job in self.jobs.values() if job.status == 'Failed']
        if targets:
            self.resume(targets)
        return len(targets)

    def clear_completed(self) -> int:
        targets = [job for job in self.jobs.values()
                   if job.status == 'Completed' and job.id not in self._workers]
        if targets:
            self.remove(targets)
        return len(targets)

    def bridge_status_summary(self) -> dict:
        try:
            jobs = list(self.jobs.values())
        except RuntimeError:
            jobs = []
        active = sum(1 for job in jobs if job.status in ACTIVE)
        queued = sum(1 for job in jobs if job.status in {'Queued', 'Scheduled', 'Held'})
        completed = sum(1 for job in jobs if job.status == 'Completed')
        failed = sum(1 for job in jobs if job.status == 'Failed')
        total_speed = 0.0
        for job in jobs:
            if job.status == 'Downloading':
                try:
                    total_speed += self.speed(job)
                except RuntimeError:
                    continue
        return {
            'active': active,
            'queued': queued,
            'completed': completed,
            'failed': failed,
            'totalSpeed': round(total_speed),
            'speedText': f'{format_bytes(total_speed)}/s' if total_speed > 0 else '',
        }

    def _start(self, job, *, refresh=False):
        drive_stream = self._drive_streams.pop(job.id, None)
        if job.drive_session and drive_stream is None:
            job.status = 'Failed'
            job.error = 'This private session has ended. Start a new download from Google Drive.'
            self._dirty = True
            return
        if not refresh:
            target_path = Path(job.target)
            if ((target_path.exists() or target_path.is_symlink() or target_path.is_junction())
                    and not _work_dir(target_path, job.partial_folder).exists()):
                job.target = str(self._target(target_path.parent, job.name))
                self._dirty = True
            job.status, job.error = 'Downloading', ''
        bandwidth = BandwidthPool(parent=self._shared_bandwidth)
        bandwidth.set_limit(self.effective_limit(job))
        worker = Worker(Event(), time.monotonic(), refresh=refresh, bandwidth=bandwidth)
        self._workers[job.id] = worker
        username, password = self._credentials.get(job.id, ('', ''))
        direct_source = bool(job.browser_source or job.browser_handoff)
        scanner, arguments = self.settings.scan_executable, self.settings.scan_arguments
        saved_login_origins = tuple(self.settings.login_origins or ())
        def check_file(path):
            worker.scanning.set()
            try:
                if scanner:
                    scan_file(path, worker.stop, scanner, arguments)
                else:
                    scan_file(path, worker.stop)
            finally:
                worker.scanning.clear()

        def on_segments(values):
            if not refresh:
                with self._progress_lock:
                    self._segments[job.id] = values

        def on_metadata(meta):
            if not refresh:
                with self._progress_lock:
                    self._metadata[job.id] = meta

        headers = self._headers.get(job.id, {})
        options = DownloadOptions(connections=self.settings.connections,
                                  retries=self.settings.retries, proxy=self.settings.proxy,
                                  proxy_bypass=self.settings.proxy_bypass,
                                  username=username, password=password,
                                  shared_bandwidth=bandwidth,
                                  before_publish=check_file if self.settings.scan_downloads else None,
                                  expected_bytes=None if refresh else job.expected_bytes,
                                  host_connections=self.settings.host_connections.copy(),
                                  partial_folder=job.partial_folder,
                                  on_segments=on_segments, on_metadata=on_metadata,
                                  allow_refreshed_source=bool(job.source_refreshed), direct_source=direct_source,
                                  browser_stream=drive_stream,
                                  referer=headers.get('referer', '') or job.source_page,
                                  user_agent=headers.get('user_agent', ''),
                                  cookies=headers.get('cookies', ''),
                                  auto_rename_on_collision=not refresh)

        def progress(received, total):
            if not refresh:
                with self._progress_lock:
                    self._progress[job.id] = (received, total)

        def download():
            try:
                from dataclasses import replace
                from site_logins import load, origin
                effective = options
                if not direct_source and not username and origin(job.url) in saved_login_origins:
                    saved_user, saved_password = load(job.url)
                    effective = replace(options, username=saved_user, password=saved_password)
                if refresh:
                    from sync_downloads import run_refresh

                    published_path = run_refresh(job.url, Path(job.target), effective, worker.stop, progress,
                                                 metadata_dir=self.directory / 'refresh', job_id=job.id)
                else:
                    operation = run_hls if is_hls(job.url) else run_download
                    published_path = operation(job.url, Path(job.target), effective, worker.stop, progress)
            except DownloadPaused:
                self._events.put((job.id, 'Paused', '', False))
            except Exception as exc:
                logging.getLogger(__name__).debug('Transfer failed', exc_info=True)
                message = re.sub(r'[\r\n]+', ' ', str(exc)).strip()[:400]
                self._events.put((job.id, 'Failed', message or type(exc).__name__,
                                  drive_stream is None and _retryable(exc)))
            else:
                self._events.put((job.id, 'Completed', '', False, str(published_path or job.target)))

        Thread(target=download, name=f'download-{job.id[:7]}', daemon=True).start()
        self._dirty = True

    def _dispatch(self, now):
        local_time = datetime.fromtimestamp(now)
        limits = {queue: rule.concurrent if rule.is_open(local_time) else 0
                  for queue, rule in self.settings.queue_schedules.items()}
        running, occupied = Counter(), Counter()
        window_stops = False
        for job_id, worker in self._workers.items():
            job = self.jobs[job_id]
            occupied[job.queue] += 1
            if worker.refresh and (not (rule := self.settings.queue_schedules.get(job.queue)) or not rule.sync_minutes
                                   or self.settings.queue_paused or self.queue_held(job.queue)):
                if not worker.action:
                    worker.action = 'window'
                    worker.stop.set()
                continue
            if worker.action or job.queue not in limits:
                continue
            if running[job.queue] >= limits[job.queue]:
                if not worker.refresh:
                    job.status, job.window_paused = 'Pausing', True
                worker.action = 'window'
                worker.stop.set()
                window_stops = self._dirty = True
            else:
                running[job.queue] += 1

        for job in self.jobs.values():
            if job.status == 'Scheduled' and job.due is not None and job.due <= now:
                job.status, job.due, job.retry_at = 'Queued', None, None
                self._dirty = True
            if (job.status == 'Queued' and not self.settings.queue_paused and not self.queue_held(job.queue)
                    and len(self._workers) < self.settings.concurrent
                    and occupied[job.queue] < limits.get(job.queue, self.settings.concurrent)):
                self._start(job)
                occupied[job.queue] += 1
        if not self.settings.queue_paused and any(rule.sync_minutes for rule in self.settings.queue_schedules.values()):
            for job in self.jobs.values():
                if len(self._workers) >= self.settings.concurrent:
                    break
                rule = self.settings.queue_schedules.get(job.queue)
                if (rule is None or not rule.sync_minutes or self.queue_held(job.queue)
                        or occupied[job.queue] >= limits[job.queue] or job.id in self._workers
                        or job.drive_session or job.status != 'Completed' or now < job.sync_checked + rule.sync_minutes * 60
                        or urlsplit(job.url).scheme not in {'https', 'http'} or is_hls(job.url)):
                    continue
                self._start(job, refresh=True)
                occupied[job.queue] += 1
        return window_stops

    def tick(self) -> list[Job]:
        self._configure_quota()
        self.apply_speed_limits()
        completed = []
        retry_scheduled = False
        handoff_completed = False
        with self._progress_lock:
            progress, self._progress = self._progress, {}
            metadata, self._metadata = self._metadata, {}
        for job_id, meta in metadata.items():
            job = self.jobs.get(job_id)
            if job is not None:
                job.resumable = meta.get('resumable')
                job.etag = meta.get('etag', '') or job.etag
                job.last_modified = meta.get('last_modified', '') or job.last_modified
                self._dirty = True
        for job_id, (received, total) in progress.items():
            job = self.jobs.get(job_id)
            if job is None or job_id not in self._workers:
                continue
            history = self.speeds.setdefault(job_id, [])
            now = time.monotonic()
            if history and received < history[-1][1]:
                history.clear()
            if not history:
                history.append((now, received))
            elif received != history[-1][1] or now - history[-1][0] >= 1:
                history.append((now, received))
            while len(history) > 2 and now - history[1][0] >= 4:
                history.pop(0)
            job.received, job.total = received, total
            self._dirty = True

        while True:
            try:
                event = self._events.get_nowait()
            except Empty:
                break
            job_id, status, error, retryable = event[:4]
            published_target = event[4] if len(event) > 4 else ''
            worker = self._workers.pop(job_id, None)
            job = self.jobs.get(job_id)
            self.speeds.pop(job_id, None)
            if worker is None or job is None:
                continue
            if worker.refresh:
                if worker.action == 'remove':
                    self.jobs.pop(job_id)
                    self._credentials.pop(job_id, None)
                    self._headers.pop(job_id, None)
                elif status != 'Paused':
                    job.sync_checked = time.time()
                    job.sync_error = error if status == 'Failed' else ''
                    if status == 'Completed':
                        try:
                            job.received = job.total = Path(job.target).stat().st_size
                        except OSError:
                            job.sync_error = 'The saved file is no longer at its download location.'
                self._dirty = True
                continue
            job.window_paused = False
            job.due, job.retry_at = None, None
            if status == 'Completed':
                if published_target:
                    job.target = published_target
                try:
                    file_info = Path(job.target).stat()
                except OSError:
                    file_info = None
                if file_info is not None and S_ISREG(file_info.st_mode):
                    job.status, job.error = status, ''
                    job.received = job.total = file_info.st_size
                    job.completed_at = job.sync_checked = time.time()
                    job.retry_count, job.retry_at = 0, None
                    job.source_refreshed = False
                    completed.append(job)
                    handoff_completed = handoff_completed or bool(job.browser_handoff)
                    job.browser_handoff = ''
                else:
                    job.status, job.error = 'Failed', 'The completed file could not be found at the download location.'
                self._credentials.pop(job_id, None)
                self._headers.pop(job_id, None)
                with self._progress_lock:
                    self._segments.pop(job_id, None)
            elif worker.action == 'cancel':
                self._cancel(job)
                self._credentials.pop(job_id, None)
                self._headers.pop(job_id, None)
                with self._progress_lock:
                    self._segments.pop(job_id, None)
            elif worker.action == 'window' and status == 'Paused':
                job.status, job.error = 'Queued', ''
            elif worker.action == 'shutdown' and status == 'Paused':
                job.status, job.error = 'Queued', ''
            elif worker.action == 'pause' or self.closing:
                job.status, job.error = 'Paused', ''
            else:
                job.status, job.error = status, error
                rule = self.settings.queue_schedules.get(job.queue)
                retry_limit = rule.retry_limit if rule else min(MAX_QUEUE_RETRIES, max(0, self.settings.queue_retry_limit))
                if status == 'Failed' and retryable and job.retry_count < retry_limit:
                    delay = min(RETRY_DELAY_SECONDS * 2 ** job.retry_count, MAX_RETRY_DELAY_SECONDS)
                    job.retry_count += 1
                    job.status, job.retry_at = 'Scheduled', time.time() + delay
                    job.due = job.retry_at
                    retry_scheduled = True
            self._dirty = True

        window_stops = not self.closing and self._dispatch(time.time())
        self.save(force=window_stops or retry_scheduled or handoff_completed)
        return completed

    def speed(self, job):
        history = self.speeds.get(job.id, [])
        if len(history) < 2 or time.monotonic() - history[-1][0] > 4:
            return 0.0
        latest_t, latest_b = history[-1]
        full_elapsed = latest_t - history[0][0]
        full_rate = max(0, latest_b - history[0][1]) / full_elapsed if full_elapsed > 0 else 0.0
        if len(history) == 2:
            return full_rate
        cutoff = latest_t - 2.5
        recent_start = next((entry for entry in history[:-1] if entry[0] >= cutoff), history[0])
        recent_elapsed = latest_t - recent_start[0]
        if recent_elapsed >= 0.4:
            recent_rate = max(0, latest_b - recent_start[1]) / recent_elapsed
            return 0.7 * recent_rate + 0.3 * full_rate
        return full_rate

    def begin_close(self):
        self.closing = True
        for job_id, worker in self._workers.items():
            if self.jobs[job_id].browser_handoff and worker.action == '' and not worker.refresh:
                worker.action = 'shutdown'
                worker.stop.set()
        self.pause(self.jobs[job_id] for job_id, worker in self._workers.items()
                   if worker.action not in {'window', 'shutdown'})

    @property
    def busy(self):
        return bool(self._workers)

    def close(self):
        for stream in self._drive_streams.values():
            stream.close()
        self._drive_streams.clear()
        self._save_stop.set()
        self._save_event.set()
        if self._save_thread is not None and self._save_thread.is_alive():
            self._save_thread.join()
        with self._save_state_lock:
            has_pending = self._pending_payload is not None
        if has_pending:
            self._dirty = True
        self.save(force=True)
        self._lock_handle.close()


def format_bytes(value):
    if value is None:
        return '—'
    number = float(value)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if number < 1024 or unit == 'TB':
            if unit == 'B':
                return f'{number:,.0f} B'
            if unit in ('GB', 'TB'):
                return f'{number:,.2f} {unit}'
            return f'{number:,.1f} {unit}'
        number /= 1024


def due_label(value):
    return datetime.fromtimestamp(value).astimezone().strftime('%b %d, %Y · %I:%M %p') if value else '—'
