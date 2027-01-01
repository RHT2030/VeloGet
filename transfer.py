"""Standard-library transfer engine for Wayline Downloads.

Only the caller chooses the destination. Partials contain no source URL or
credentials, and a completed file is published without replacing an existing
destination. Callers must not run two transfers for the same destination.
"""

from __future__ import annotations

import base64
from collections import deque
import concurrent.futures
from contextlib import ExitStack
from dataclasses import dataclass, replace
import ftplib
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import select
import shutil
import socket
import threading
import time
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request
import zlib


@dataclass
class DownloadOptions:
    connections: int = 4
    limit_kib: int = 0
    retries: int = 3
    proxy: str = ""
    proxy_bypass: str = ""
    username: str = ""
    password: str = ""
    shared_bandwidth: BandwidthPool | None = None
    expected_bytes: int | None = None
    before_publish: Callable[[Path], None] | None = None
    host_connections: dict[str, int] | None = None
    partial_folder: str = ""
    on_segments: Callable[[list[int]], None] | None = None
    on_metadata: Callable[[dict], None] | None = None
    allow_refreshed_source: bool = False
    direct_source: bool = False
    referer: str = ""
    user_agent: str = ""
    cookies: str = ""
    allow_gzip: bool = True
    auto_rename_on_collision: bool = False
    browser_stream: object | None = None


class DownloadPaused(Exception):
    """The caller requested an interruption; verified partials are retained."""


class _RestartRequired(Exception):
    pass


class _RangeUnsupported(Exception):
    pass


class _Aborted(Exception):
    pass


@dataclass(frozen=True)
class _Info:
    total: int | None
    ranges: bool
    etag: str = ""
    modified: str = ""
    location: str = ""
    host: str = ""
    resolved_url: str = ""
    redirect_hosts: tuple[str, ...] = ()
    content_encoding: str = "identity"

    @property
    def validator(self) -> str:
        return self.etag if self.etag and not self.etag.startswith("W/") else self.modified


_FORMAT = "wayline-partial-v3"
_LEGACY_FORMATS = {"wayline-partial-v1", "wayline-partial-v2"}
_CHUNK = 1024 * 1024
_FILE_BUFFER = 256 * 1024
_PUBLISH_CHUNK = 8 * 1024 * 1024
_MAX_DECOMPRESSED = 256 * 1024 * 1024
_MAX_BROWSER_STREAM = 8 * 1024 * 1024 * 1024
_TIMEOUT = 15
_MIN_RANGE = 256 * 1024
_MIN_SPLIT = 128 * 1024
_MAX_PARTS = 4096
_CHECKPOINT_SECONDS = 5.0
_SEGMENT_SNAPSHOT_SECONDS = 0.10
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)\Z", re.I)
_PART_NAME = re.compile(r"(?:part-\d{2,4}|seg-\d{5})\.bin\Z")
_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 VeloGet/2.0"
)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _work_dir(target: Path, folder: str = '') -> Path:
    if folder:
        return Path(folder).expanduser().absolute() / ('.wayline-' + _digest(os.path.normcase(str(target))) + '.part')
    return target.with_name("." + target.name + ".wayline-part")


def _check_file(path: Path) -> None:
    if path.is_symlink() or path.is_junction() or (path.exists() and not path.is_file()):
        raise ValueError("The partial download path is not a regular file.")


def _work_entries(work: Path) -> list[Path]:
    from windows_files import has_link_component
    if has_link_component(work) or not work.is_dir():
        raise ValueError("The partial download directory is not a regular directory.")
    entries = list(work.iterdir())
    for entry in entries:
        if (entry.name not in {"state.json", "state.tmp", "complete.tmp", "data.bin", "hls-state.json", "hls-state.tmp"}
                and not _PART_NAME.fullmatch(entry.name)):
            raise ValueError("The partial directory contains an unrecognized file.")
        _check_file(entry)
    return entries


def _clear_work(work: Path) -> None:
    if not work.exists() and not work.is_symlink() and not work.is_junction():
        return
    entries = _work_entries(work)
    for entry in entries:
        entry.unlink()
    work.rmdir()


def discard_partial(target: str | Path, folder: str = '') -> None:
    """Discard this destination's partials, after its transfer worker exits."""
    path = Path(target).absolute()
    _clear_work(_work_dir(path, folder))
    if folder:
        _clear_work(_assembly_dir(path))


def _assembly_dir(target):
    return target.parent / ('.wayline-publish-' + _digest(os.path.normcase(str(target))))


def _hash_file(path: Path, limit: int | None = None, offset: int = 0) -> str:
    _check_file(path)
    hasher = hashlib.sha256()
    if path.exists():
        with path.open("rb") as stream:
            if offset:
                stream.seek(offset)
            while limit is None or limit:
                block = stream.read(1024 * 1024 if limit is None else min(limit, 1024 * 1024))
                if not block:
                    break
                hasher.update(block)
                if limit is not None:
                    limit -= len(block)
    return hasher.hexdigest()


def _hasher_for_slice(path: Path, limit: int, offset: int = 0) -> hashlib._Hash:
    _check_file(path)
    hasher = hashlib.sha256()
    if limit > 0 and path.exists():
        with path.open("rb") as stream:
            if offset:
                stream.seek(offset)
            remaining = limit
            while remaining:
                block = stream.read(min(remaining, 1024 * 1024))
                if not block:
                    break
                hasher.update(block)
                remaining -= len(block)
    return hasher


def _write_state_file(work: Path, state: dict, *, durable: bool = True) -> None:
    temporary = work / "state.tmp"
    _check_file(temporary)
    _check_file(work / "state.json")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(state, stream, separators=(",", ":"))
        stream.flush()
        if durable:
            os.fsync(stream.fileno())
    os.replace(temporary, work / "state.json")


def _save_state(work: Path, state: dict, checkpoints: list[dict] | None = None,
                *, open_streams: dict[int, object] | None = None,
                dirty_indices: set[int] | None = None) -> None:
    if checkpoints is None:
        if state.get("storage") == "single":
            empty_digest = hashlib.sha256().hexdigest()
            state["checkpoints"] = [{"size": 0, "sha256": empty_digest} for _ in state["segments"]]
        else:
            captured = []
            for index in range(len(state["segments"])):
                part = work / f"part-{index:02d}.bin"
                _check_file(part)
                if part.exists():
                    # Publish a durable prefix before recording its checksum.
                    # Windows FlushFileBuffers requires a handle opened for writing.
                    with part.open("r+b") as stream:
                        os.fsync(stream.fileno())
                captured.append({"size": part.stat().st_size if part.exists() else 0,
                                 "sha256": _hash_file(part)})
            state["checkpoints"] = captured
    else:
        indices = range(len(state["segments"])) if dirty_indices is None else dirty_indices
        if state.get("storage") == "single":
            if open_streams is not None:
                for index in indices:
                    stream = open_streams.get(index)
                    if stream is not None:
                        stream.flush()
            elif indices:
                data_path = work / "data.bin"
                _check_file(data_path)
                if data_path.exists():
                    with data_path.open("r+b") as handle:
                        os.fsync(handle.fileno())
        else:
            for index in indices:
                stream = open_streams.get(index) if open_streams is not None else None
                if stream is not None:
                    stream.flush()
                elif open_streams is None:
                    part = work / f"part-{index:02d}.bin"
                    _check_file(part)
                    if part.exists():
                        with part.open("r+b") as handle:
                            os.fsync(handle.fileno())
        state["checkpoints"] = checkpoints
    _write_state_file(work, state)


def _stop_check(stop: threading.Event, abort: threading.Event | None = None) -> None:
    if stop.is_set():
        raise DownloadPaused("Download paused.")
    if abort is not None and abort.is_set():
        raise _Aborted()


def _wait(seconds: float, stop: threading.Event, abort: threading.Event | None = None) -> None:
    deadline = time.monotonic() + seconds
    while True:
        _stop_check(stop, abort)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        stop.wait(min(remaining, 0.1))


class RollingQuota:
    """Durable rolling payload allowance shared by a queue's transfer workers.

    ``take`` has the same interruptible contract as ``BandwidthPool.take``.
    Workers wait for old usage to expire, then continue automatically. The
    caller owns the queue's process lock; threads share this one instance.
    Chunks are charged before admission, including chunks later discarded by a
    retry. Socket buffers, headers, and HTTP probes are outside this allowance.
    Recent charges in the same bucket expire together at the latest charge,
    making the rolling allowance conservative by at most one second.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else None
        self.limit_bytes = 0
        self.period_seconds = 3600.0
        self.events = deque()
        self.used = 0
        self.lock = threading.Lock()
        self._clock = time.time()
        self._monotonic = time.monotonic()
        self._dirty = False
        self._last_take_save = 0.0
        if self.path is not None:
            self._load()

    @staticmethod
    def _validate(limit_bytes, period_seconds) -> None:
        if (type(limit_bytes) is not int or limit_bytes < 0
                or type(period_seconds) not in {int, float}
                or not math.isfinite(period_seconds) or period_seconds <= 0):
            raise ValueError("Use a nonnegative byte quota and a positive quota period.")

    def _now(self) -> float:
        # A backward clock adjustment must not refill a persisted allowance.
        monotonic = time.monotonic()
        self._clock = max(time.time(), self._clock + max(0, monotonic - self._monotonic))
        self._monotonic = monotonic
        return self._clock

    def _expire(self, now: float) -> None:
        while self.events and self.events[0][0] + self.period_seconds <= now:
            self.used -= self.events.popleft()[1]

    def _load(self) -> None:
        try:
            _check_file(self.path)
            if not self.path.exists():
                return
            if self.path.stat().st_size > 4 * 1024 * 1024:
                raise ValueError("The quota ledger is too large.")
            state = json.loads(self.path.read_text(encoding="utf-8"))
            if state["format"] != "wayline-quota-v1":
                raise ValueError("Unrecognized quota ledger.")
            self._validate(state["limit_bytes"], state["period_seconds"])
            updated, events = state["updated"], state["events"]
            if (type(updated) not in {int, float} or not math.isfinite(updated) or updated < 0
                    or not isinstance(events, list) or len(events) > 8192):
                raise ValueError("Invalid quota ledger.")
            previous = 0.0
            for event in events:
                if (not isinstance(event, list) or len(event) != 2
                        or type(event[0]) not in {int, float} or not math.isfinite(event[0])
                        or not previous <= event[0] <= updated
                        or type(event[1]) is not int or event[1] <= 0):
                    raise ValueError("Invalid quota charge.")
                previous = event[0]
            self.limit_bytes = state["limit_bytes"]
            self.period_seconds = float(state["period_seconds"])
            self.events = deque(events)
            self.used = sum(event[1] for event in events)
            self._clock = max(self._clock, updated)
            self._expire(self._now())
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            raise ValueError("The download quota ledger could not be read safely; preserve it for recovery.") from error

    def _save(self, now: float) -> None:
        if self.path is None:
            return
        pending = self.path.with_name(self.path.name + ".tmp")
        try:
            _check_file(self.path)
            _check_file(pending)
            state = {"format": "wayline-quota-v1", "limit_bytes": self.limit_bytes,
                     "period_seconds": self.period_seconds, "updated": now,
                     "events": list(self.events)}
            with pending.open("w", encoding="utf-8") as stream:
                json.dump(state, stream, separators=(",", ":"), allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(pending, self.path)
        except (OSError, ValueError) as error:
            # Persistence failures must fail closed, rather than become ordinary
            # retryable socket errors that quietly lose quota accounting.
            raise ValueError("The download quota ledger could not be saved safely.") from error

    def configure(self, limit_bytes: int, period_seconds: float) -> None:
        """Change the allowance without resetting retained usage; zero disables it."""
        self._validate(limit_bytes, period_seconds)
        with self.lock:
            if (limit_bytes, period_seconds) == (self.limit_bytes, self.period_seconds):
                return
            self.limit_bytes, self.period_seconds = limit_bytes, float(period_seconds)
            now = self._now()
            self._expire(now)
            self._save(now)
            self._dirty = False

    def flush(self) -> None:
        """Persist any coalesced quota charges to disk synchronously."""
        with self.lock:
            if not self._dirty or not self.limit_bytes:
                self._dirty = False
                return
            now = self._now()
            self._expire(now)
            self._save(now)
            self._dirty = False
            self._last_take_save = time.monotonic()

    def snapshot(self) -> dict:
        with self.lock:
            now = self._now()
            self._expire(now)
            remaining = max(0, self.limit_bytes - self.used) if self.limit_bytes else None
            retry_after = (max(0.0, self.events[0][0] + self.period_seconds - now)
                           if remaining == 0 and self.events else 0.0)
            return {"limit_bytes": self.limit_bytes, "period_seconds": self.period_seconds,
                    "used_bytes": self.used, "remaining_bytes": remaining,
                    "retry_after": retry_after}

    def take(self, amount: int, stop: threading.Event, abort: threading.Event | None = None) -> None:
        if type(amount) is not int or amount < 0:
            raise ValueError("Quota charges must be nonnegative whole bytes.")
        if not self.limit_bytes:
            return
        while amount:
            _stop_check(stop, abort)
            with self.lock:
                if not self.limit_bytes:
                    return
                now = self._now()
                self._expire(now)
                available = max(0, self.limit_bytes - self.used) if self.limit_bytes else amount
                count = min(amount, available)
                if count:
                    # Bound ledger size while retaining a conservative rolling
                    # window, including when the user shortens its period.
                    bucket = min(1.0, self.period_seconds / 4096)
                    if self.events and int(self.events[-1][0] / bucket) == int(now / bucket):
                        _, old_count = self.events.pop()
                        self.events.append([now, old_count + count])
                    else:
                        self.events.append([now, count])
                    while len(self.events) > 8192:
                        first, second = self.events.popleft(), self.events.popleft()
                        self.events.appendleft([second[0], first[1] + second[1]])
                    self.used += count
                    amount -= count
                    self._dirty = True
                    mono = time.monotonic()
                    if (self.limit_bytes < 128 * 1024 or self._last_take_save == 0.0
                            or amount > 0 or mono - self._last_take_save >= 0.5):
                        self._save(now)
                        self._dirty = False
                        self._last_take_save = mono
                delay = (self.events[0][0] + self.period_seconds - now) if amount else 0.0
            if amount:
                _wait(min(0.1, max(0.001, delay)), stop, abort)


class BandwidthPool:
    """An adjustable byte budget shared by all running transfers."""

    def __init__(self, quota: RollingQuota | None = None, *, parent: BandwidthPool | None = None):
        self.quota = quota
        self.parent = parent
        self._buckets = (*parent._buckets, self) if parent is not None else (self,)
        self.rate = 0
        self.tokens = 0.0
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def set_limit(self, kib: int) -> None:
        rate = kib * 1024
        with self.lock:
            if rate != self.rate:
                self.rate = rate
                self.tokens = 0.0
                self.updated = time.monotonic()

    def take(self, amount: int, stop: threading.Event, abort: threading.Event | None = None) -> None:
        if all(b.rate == 0 and (b.quota is None or b.quota.limit_bytes == 0) for b in self._buckets):
            return
        for bucket in self._buckets:
            if bucket.quota is not None:
                bucket.quota.take(amount, stop, abort)
        while amount:
            _stop_check(stop, abort)
            with ExitStack() as locks:
                for bucket in self._buckets:
                    locks.enter_context(bucket.lock)
                limited = [bucket for bucket in self._buckets if bucket.rate]
                if not limited:
                    return
                now = time.monotonic()
                for bucket in limited:
                    capacity = (min(65536, bucket.rate / 8) if bucket.rate < 512 * 1024
                                else min(4 * 1024 * 1024, max(65536, bucket.rate * 0.25)))
                    bucket.tokens = min(capacity, bucket.tokens + (now - bucket.updated) * bucket.rate)
                    bucket.updated = now
                count = min(amount, *(int(bucket.tokens) for bucket in limited))
                for bucket in limited:
                    bucket.tokens -= count
                amount -= count
                delay = min(0.1, amount / min(bucket.rate for bucket in limited))
            if amount:
                _wait(delay, stop, abort)

    def flush(self) -> None:
        for bucket in self._buckets:
            if bucket.quota is not None:
                bucket.quota.flush()


class _Limiter:
    def __init__(self, kib: int, stop: threading.Event, shared: BandwidthPool | None = None):
        self.rate = kib * 1024
        self.stop = stop
        self.shared = shared
        self.lock = threading.Lock()
        self.next_time = time.monotonic()

    def take(self, amount: int, abort: threading.Event | None = None) -> None:
        _stop_check(self.stop, abort)
        deadline = 0.0
        if self.rate:
            with self.lock:
                now = time.monotonic()
                self.next_time = max(now, self.next_time) + amount / self.rate
                deadline = self.next_time
        if self.shared is not None:
            self.shared.take(amount, self.stop, abort)
        if deadline:
            _wait(deadline - time.monotonic(), self.stop, abort)

    def flush(self) -> None:
        if self.shared is not None:
            self.shared.flush()


class _Progress:
    def __init__(self, done: int, total: int | None, callback: Callable[[int, int | None], None]):
        self.done, self.total, self.callback = done, total, callback
        self.lock = threading.Lock()
        callback(done, total)

    def add(self, count: int) -> None:
        with self.lock:
            self.done += count
            self.callback(self.done, self.total)

    def reset(self, done: int = 0) -> None:
        with self.lock:
            self.done = done
            self.callback(self.done, self.total)

    def finish(self, size: int) -> None:
        with self.lock:
            self.done = self.total = size
            self.callback(size, size)


def _read_chunk_size(limiter: _Limiter) -> int:
    size = _CHUNK
    rates = [limiter.rate] if limiter.rate else []
    if limiter.shared is not None:
        for bucket in limiter.shared._buckets:
            if bucket.rate:
                rates.append(bucket.rate)
            if bucket.quota is not None and 0 < bucket.quota.limit_bytes < size:
                size = max(8 * 1024, bucket.quota.limit_bytes)
    if rates:
        size = min(size, max(16 * 1024, min(rates) // 8))
    return size


class _ReceiveBuffer:
    """Reuse receive storage and coalesce socket fragments into useful disk writes.

    Start small, then target roughly 50 ms of the observed receive rate. Slow
    sources retain small reads; fast sources avoid thousands of Python calls,
    allocations, scheduler locks and progress signals for small TCP fragments.
    The returned view is valid until the next read from this buffer.
    """

    def __init__(self):
        self.size = 64 * 1024
        self.buffer = bytearray(self.size)

    def read(self, response, maximum: int):
        amount = min(maximum, self.size)
        readinto = getattr(response, "readinto", None)
        if readinto is None:
            return response.read1(amount)
        started = time.monotonic()
        raw_response = getattr(response, "_raw", response)
        incoming = getattr(raw_response, "fp", raw_response)
        sock = getattr(getattr(incoming, "raw", None), "_sock", None)
        if sock is not None and hasattr(response, "read1"):
            # A fixed-size HTTP read can wait indefinitely while a peer trickles
            # bytes, delaying pause/abort. Read one fragment normally, then only
            # coalesce fragments which are already ready, for at most 50 ms.
            block = response.read1(amount)
            received = len(block)
            if received == amount or not block:
                elapsed = max(0.000001, time.monotonic() - started)
                if received:
                    self.size = max(16 * 1024, min(_CHUNK, int(received / elapsed * 0.05)))
                return block
            if amount > len(self.buffer):
                self.buffer = bytearray(amount)
            view = memoryview(self.buffer)[:amount]
            view[:received] = block
            while True:
                if (time.monotonic() - started >= 0.05 or sock.fileno() < 0
                        or not select.select([sock], [], [], 0)[0]):
                    break
                block = response.read1(amount - received)
                view[received:received + len(block)] = block
                received += len(block)
                if (not block or received == amount or time.monotonic() - started >= 0.05
                        or sock.fileno() < 0 or not select.select([sock], [], [], 0)[0]):
                    break
        else:
            if amount > len(self.buffer):
                self.buffer = bytearray(amount)
            view = memoryview(self.buffer)[:amount]
            received = readinto(view)
        elapsed = max(0.000001, time.monotonic() - started)
        if received:
            target = int(received / elapsed * 0.05)
            self.size = max(16 * 1024, min(_CHUNK, target))
        return view[:received]


def _origin(url: str) -> tuple[str, str, int | None]:
    parsed = urllib.parse.urlsplit(url)
    return parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port or (
        443 if parsed.scheme.lower() == "https" else 80)


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, segment_options: DownloadOptions | None = None, *,
                 allow_redirects=True, visited_hosts: list[str] | None = None):
        self.segment_options = segment_options
        self.allow_redirects = allow_redirects
        self.visited_hosts = visited_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.allow_redirects:
            return None
        if (not isinstance(newurl, str) or not newurl or len(newurl) > 16_384 or "\\" in newurl
                or any(ord(ch) <= 32 or ord(ch) == 127 for ch in newurl)):
            raise ValueError("The server redirected to an unsupported URL.")
        try:
            destination = urllib.parse.urlsplit(newurl)
            port = destination.port
        except ValueError as error:
            raise ValueError("The server redirected to an unsupported URL.") from error
        if (destination.scheme.lower() not in {"http", "https"} or not destination.hostname
                or destination.username is not None or destination.password is not None or port == 0):
            raise ValueError("The server redirected to an unsupported URL.")
        host = destination.hostname or ""
        if self.visited_hosts is not None and host and host not in self.visited_hosts:
            self.visited_hosts.append(host)
        if (self.segment_options is not None and
                _connection_count(self.segment_options, host) < self.segment_options.connections):
            fp.close()
            raise _RangeUnsupported("The redirect target requires fewer connections.")
        result = super().redirect_request(req, fp, code, msg, headers, newurl)
        if result is not None:
            result.remove_header("Proxy-authorization")
            if _origin(req.full_url) != _origin(newurl):
                result.remove_header("Authorization")
                result.remove_header("Cookie")
                result.remove_header("Referer")
        return result


def _safe_authorization(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == "https":
        return True
    host = (parsed.hostname or "").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _opener(options: DownloadOptions, *, segment: bool = False, visited_hosts: list[str] | None = None):
    from proxy_routing import build_proxy_handlers

    handlers = build_proxy_handlers(options.proxy, options.proxy_bypass)
    handlers.append(_Redirects(options if segment and options.host_connections else None,
                               allow_redirects=True, visited_hosts=visited_hosts))
    return urllib.request.build_opener(*handlers)


def _clean_header_value(value: str, limit: int = 512) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned or len(cleaned) > limit or any(ord(ch) < 32 or ord(ch) >= 127 for ch in cleaned):
        return ""
    return cleaned


def _request(url: str, options: DownloadOptions, extra: dict | None = None, *, origin_url: str = ""):
    ua = _clean_header_value(options.user_agent, 512) or _DEFAULT_USER_AGENT
    accept_encoding = "gzip, deflate, identity" if (options.allow_gzip and not (extra and "Range" in extra)) else "identity"
    headers = {"User-Agent": ua, "Accept": "*/*", "Accept-Encoding": accept_encoding}
    same_origin = not origin_url or _origin(url) == _origin(origin_url)
    ref = _clean_header_value(options.referer, 8192)
    if same_origin and ref and ref.lower().startswith(("http://", "https://")):
        headers["Referer"] = ref
    if same_origin and (options.username or options.password):
        if not _safe_authorization(url):
            raise ValueError("HTTP authentication requires HTTPS (or a loopback server).")
        token = base64.b64encode((options.username + ":" + options.password).encode("utf-8")).decode("ascii")
        headers["Authorization"] = "Basic " + token
    if same_origin and options.cookies:
        cookie = _clean_header_value(options.cookies, 16384)
        if cookie:
            headers["Cookie"] = cookie
    if extra:
        headers.update(extra)
    return urllib.request.Request(url, headers=headers)


def _length(headers) -> int | None:
    raw = headers.get("Content-Length")
    if raw is None:
        return None
    if not raw.isdecimal():
        raise ValueError("The server returned an invalid content length.")
    return int(raw)


def _encoding(headers, *, allow_compressed: bool = False) -> str:
    enc = headers.get("Content-Encoding", "identity").strip().lower() or "identity"
    allowed = {"identity", "gzip", "x-gzip", "deflate"} if allow_compressed else {"identity"}
    if enc not in allowed:
        raise ValueError("The server ignored the request for an uncompressed download.")
    return enc


def _check_response_type(response, direct_source):
    if direct_source and response.headers.get_content_type() in {"text/html", "application/xhtml+xml"}:
        raise ValueError("The direct download returned a web page.")


def _response_info(response, total: int | None, ranges: bool, direct_source=False,
                   *, redirect_hosts: tuple[str, ...] = (), content_encoding: str = "identity") -> _Info:
    if content_encoding in {"gzip", "x-gzip", "deflate"}:
        total = None
        ranges = False
    location = response.geturl()
    return _Info(total, ranges, response.headers.get("ETag", ""),
                 response.headers.get("Last-Modified", ""), _digest(location),
                 urllib.parse.urlsplit(location).hostname or "",
                 resolved_url=location, redirect_hosts=redirect_hosts,
                 content_encoding=content_encoding)


def connection_host(value: str) -> str:
    """Normalize a hostname or IP address used in an HTTP connection rule."""
    host = value.strip().rstrip(".").lower()
    address = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if "%" not in address:
        try:
            return str(ipaddress.ip_address(address))
        except ValueError:
            pass
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError as error:
        raise ValueError("Enter a hostname or IP address without a protocol, port, or path.") from error
    if len(host) > 253 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*", host):
        raise ValueError("Enter a hostname or IP address without a protocol, port, or path.")
    return host


def _connection_count(options: DownloadOptions, *hosts: str) -> int:
    count = options.connections
    rules = options.host_connections or {}
    for host in hosts:
        try:
            count = min(count, rules.get(connection_host(host), count))
        except ValueError:
            # A URL may contain a hostname which cannot be entered as a rule.
            continue
    return count


def _probe_http(url: str, options: DownloadOptions, stop: threading.Event) -> tuple[_Info, object | None]:
    _stop_check(stop)
    visited_hosts: list[str] = []
    opener = _opener(options, visited_hosts=visited_hosts)
    try:
        response = opener.open(_request(url, options, {"Range": "bytes=0-0"}), timeout=_TIMEOUT)
    except urllib.error.HTTPError as error:
        if error.code == 416 and error.headers.get("Content-Range", "").lower() == "bytes */0":
            try:
                _encoding(error.headers)
                _check_response_type(error, options.direct_source)
                return _response_info(error, 0, True, options.direct_source,
                                      redirect_hosts=tuple(visited_hosts)), None
            finally:
                error.close()
        if error.code in {400, 403, 405, 501}:
            error.close()
            response = None
        else:
            raise
    if response is not None:
        close_it = True
        try:
            if response.status == 206:
                _encoding(response.headers)
                _check_response_type(response, options.direct_source)
                match = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
                if match and tuple(map(int, match.groups()[:2])) == (0, 0) and int(match[3]) > 0:
                    if _length(response.headers) not in {None, 1} or len(response.read(2)) != 1:
                        raise ValueError("The server returned an invalid range probe.")
                    return _response_info(response, int(match[3]), True, options.direct_source,
                                          redirect_hosts=tuple(visited_hosts)), None
            elif response.status == 200:
                enc = _encoding(response.headers, allow_compressed=options.allow_gzip)
                _check_response_type(response, options.direct_source)
                info = _response_info(response, _length(response.headers), False, options.direct_source,
                                      redirect_hosts=tuple(visited_hosts), content_encoding=enc)
                close_it = False
                return info, response
            else:
                raise ValueError(f"Unexpected HTTP response: {response.status}.")
        finally:
            if close_it:
                response.close()
    # A malformed or rejected range response can still have a usable ordinary GET endpoint.
    _stop_check(stop)
    visited_hosts.clear()
    opener = _opener(options, visited_hosts=visited_hosts)
    response = opener.open(_request(url, options), timeout=_TIMEOUT)
    close_it = True
    try:
        if response.status != 200:
            raise ValueError("The server did not return a complete download.")
        enc = _encoding(response.headers, allow_compressed=options.allow_gzip)
        _check_response_type(response, options.direct_source)
        info = _response_info(response, _length(response.headers), False, options.direct_source,
                              redirect_hosts=tuple(visited_hosts), content_encoding=enc)
        close_it = False
        return info, response
    finally:
        if close_it:
            response.close()


def _same_response(info: _Info, response, *, require_validator: bool = False,
                   direct_source=False, allow_compressed: bool = False) -> str:
    enc = _encoding(response.headers, allow_compressed=allow_compressed)
    _check_response_type(response, direct_source)
    validators_match = False
    for header, expected in (("ETag", info.etag), ("Last-Modified", info.modified)):
        actual = response.headers.get(header, "")
        if expected and actual:
            if expected != actual:
                raise _RestartRequired("The remote file changed during download.")
            validators_match = True
    if _digest(response.geturl()) != info.location and not (info.validator and validators_match):
        raise _RestartRequired("The download destination changed.")
    if require_validator and info.validator:
        header = "ETag" if info.etag == info.validator else "Last-Modified"
        if not response.headers.get(header):
            raise _RangeUnsupported("The server omitted the range validator.")
    return enc


def _retryable(error: Exception) -> bool:
    if isinstance(error, urllib.error.HTTPError):
        return error.code in {408, 425, 429} or error.code >= 500
    return isinstance(error, (OSError, urllib.error.URLError, http.client.HTTPException,
                              EOFError, ftplib.error_temp))


def _retry_delay(attempt: int, stop: threading.Event, abort: threading.Event | None = None,
                 error: Exception | None = None) -> None:
    delay = min(0.5 * 2 ** attempt, 8.0)
    if isinstance(error, urllib.error.HTTPError) and error.code in {429, 503} and error.headers:
        raw_after = (error.headers.get("Retry-After") or "").strip()
        if raw_after.isdigit():
            delay = max(1.0, min(30.0, float(raw_after)))
    _wait(delay, stop, abort)


def parse_content_disposition_filename(header: str) -> str:
    """Extract a safe filename from an HTTP Content-Disposition header (RFC 5987 / RFC 6266)."""
    if not isinstance(header, str) or not header.strip():
        return ""
    ext_match = re.search(r"filename\*\s*=\s*(?:[a-z0-9_-]+)?''([^;\r\n]+)", header, re.I)
    if ext_match:
        candidate = urllib.parse.unquote(ext_match[1].strip().strip('"')).strip()
        if candidate:
            return os.path.basename(candidate.replace("\\", "/"))
    plain_match = re.search(r'filename\s*=\s*(?:"([^"\r\n]+)"|([^;\r\n]+))', header, re.I)
    if plain_match:
        candidate = (plain_match[1] or plain_match[2] or "").strip().strip('"')
        if candidate:
            return os.path.basename(urllib.parse.unquote(candidate).replace("\\", "/"))
    return ""


def probe_url_metadata(url: str, options: DownloadOptions, stop: threading.Event | None = None) -> dict:
    """Probe remote HTTP(S) URL for filename, size, resumability, and content-type."""
    ev = stop or threading.Event()
    _stop_check(ev)
    if options.browser_stream is not None:
        return {"filename": "", "total": _browser_stream_size(options.browser_stream, options.expected_bytes),
                "resumable": False, "content_type": "", "final_url": ""}
    parsed = urllib.parse.urlsplit(url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Metadata probe requires an HTTP or HTTPS URL.")
    clean = urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.query, ""))
    opener = _opener(options)

    def _extract(resp, *, ranged: bool) -> dict:
        enc = (resp.headers.get("Content-Encoding", "identity") or "identity").strip().lower()
        total = None
        ranges = False
        if resp.status == 206 and ranged:
            ranges = True
            match = _CONTENT_RANGE.fullmatch(resp.headers.get("Content-Range", ""))
            if match:
                total = int(match[3])
        elif resp.status == 200 and enc == "identity":
            try:
                total = _length(resp.headers)
            except ValueError:
                total = None
            ranges = (resp.headers.get("Accept-Ranges", "").strip().lower() == "bytes")
        fname = parse_content_disposition_filename(resp.headers.get("Content-Disposition", ""))
        return {
            "filename": fname,
            "total": total,
            "resumable": ranges,
            "content_type": resp.headers.get_content_type() or "",
            "final_url": resp.geturl() or clean,
        }

    try:
        with opener.open(_request(clean, options, {"Range": "bytes=0-0"}), timeout=4.0) as response:
            return _extract(response, ranged=True)
    except urllib.error.HTTPError as error:
        status = error.code
        cr = (error.headers.get("Content-Range", "") if error.headers else "").lower()
        error.close()
        if status == 416 and cr == "bytes */0":
            return {"filename": "", "total": 0, "resumable": True, "content_type": "", "final_url": clean}
        if status not in {400, 403, 405, 406, 416, 500, 501}:
            raise
    _stop_check(ev)
    req = _request(clean, options)
    req.get_method = lambda: "HEAD"
    try:
        with opener.open(req, timeout=4.0) as response:
            return _extract(response, ranged=False)
    except urllib.error.HTTPError as error:
        if error.code not in {403, 405, 501}:
            error.close()
            raise
        error.close()
    _stop_check(ev)
    with opener.open(_request(clean, options), timeout=4.0) as response:
        return _extract(response, ranged=False)


class _RangeScheduler:
    """Keep idle connections useful by dividing the largest unfinished tail.

    Part indices remain stable when their bounds change. Only unreceived bytes
    are donated; an in-flight response may contain a few discarded extra bytes.
    The same lock protects geometry, writes, and consistent hash checkpoints.
    """

    def __init__(self, state: dict, work: Path, stop: threading.Event, abort: threading.Event,
                 *, initial_offsets: list[int] | None = None,
                 initial_hashes: list | None = None):
        self.state, self.work, self.stop, self.abort = state, work, stop, abort
        self.single_file = state.get("storage") == "single"
        self.condition = threading.Condition()
        self._checkpoint_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self.part_locks = [threading.Lock() for _ in range(len(state["segments"]))]
        self.active = set()
        self.streams: dict[int, object] = {}
        self.stream_positions: dict[int, int] = {}
        self.dirty: set[int] = set()
        self.last_checkpoint = time.monotonic()
        self.last_segment_snapshot = 0.0
        if initial_offsets is not None and initial_hashes is not None:
            self.offsets = list(initial_offsets)
            self.hashes = list(initial_hashes)
        else:
            self.offsets = []
            self.hashes = []
            data_path = work / "data.bin"
            for index, bounds in enumerate(state["segments"]):
                if self.single_file:
                    ckpt = state.get("checkpoints", [])
                    size = ckpt[index]["size"] if index < len(ckpt) else 0
                    self.offsets.append(size)
                    self.hashes.append(_hasher_for_slice(data_path, size, bounds[0]))
                else:
                    part = work / f"part-{index:02d}.bin"
                    self.offsets.append(part.stat().st_size if part.exists() else 0)
                    self.hashes.append(_hasher_for_slice(part, self.offsets[-1], 0))

    def _remaining(self, index: int) -> int:
        start, end = self.state["segments"][index]
        return end - start + 1 - self.offsets[index]

    def _with_all_parts_locked(self, fn):
        with self._checkpoint_lock:
            while True:
                count = len(self.part_locks)
                with ExitStack() as stack:
                    for i in range(count):
                        stack.enter_context(self.part_locks[i])
                    stack.enter_context(self.condition)
                    if len(self.part_locks) == count:
                        return fn()

    def attach_stream(self, index: int, stream) -> None:
        pos = None
        if self.single_file:
            try:
                pos = stream.tell()
            except OSError:
                pos = None
        with self.condition:
            self.streams[index] = stream
            if pos is not None:
                self.stream_positions[index] = pos
            else:
                self.stream_positions.pop(index, None)

    def detach_stream(self, index: int, stream) -> None:
        with self.part_locks[index]:
            with self.condition:
                if self.streams.get(index) is stream:
                    try:
                        stream.flush()
                    except OSError:
                        pass
                    del self.streams[index]
                    self.stream_positions.pop(index, None)

    def claim(self) -> int | None:
        with self.condition:
            while True:
                _stop_check(self.stop, self.abort)
                pending = [index for index in range(len(self.offsets))
                           if index not in self.active and self._remaining(index) > 0]
                if pending:
                    index = max(pending, key=self._remaining)
                    self.active.add(index)
                    return index
                if not self.active:
                    return None
                donor = max(self.active, key=self._remaining)
                remaining = self._remaining(donor)
                if remaining >= 2 * _MIN_RANGE and len(self.offsets) < _MAX_PARTS:
                    bounds = self.state["segments"][donor]
                    midpoint = bounds[1] + 1 - remaining // 2
                    self.state["segments"].append([midpoint, bounds[1]])
                    bounds[1] = midpoint - 1
                    index = len(self.offsets)
                    self.offsets.append(0)
                    self.hashes.append(hashlib.sha256())
                    self.part_locks.append(threading.Lock())
                    self.active.add(index)
                    return index
                self.condition.wait(0.1)

    def release(self, index: int) -> None:
        with self.condition:
            self.active.discard(index)
            self.condition.notify_all()

    def bounds(self, index: int) -> tuple[int, int]:
        with self.condition:
            start, end = self.state["segments"][index]
            return start + self.offsets[index], end

    def write(self, index: int, stream, block: bytes) -> int:
        with self.part_locks[index]:
            with self.condition:
                _stop_check(self.stop, self.abort)
                allowed = min(len(block), max(0, self._remaining(index)))
                if not allowed:
                    return 0
                old_offset = self.offsets[index]
                seg_start = self.state["segments"][index][0]
                self.offsets[index] = old_offset + allowed
                self.dirty.add(index)
            chunk = block if allowed == len(block) else block[:allowed]
            target_pos = seg_start + old_offset
            try:
                if self.single_file and self.stream_positions.get(index) != target_pos:
                    stream.seek(target_pos)
                stream.write(chunk)
                if self.single_file:
                    self.stream_positions[index] = target_pos + allowed
                self.hashes[index].update(chunk)
            except BaseException:
                self.stream_positions.pop(index, None)
                with self.condition:
                    self.offsets[index] -= allowed
                raise
            return allowed

    def _snapshot_checkpoints_locked(self) -> list[dict]:
        return [{"size": size, "sha256": hasher.hexdigest()}
                for size, hasher in zip(self.offsets, self.hashes)]

    def snapshot_checkpoints(self) -> list[dict]:
        return self._with_all_parts_locked(self._snapshot_checkpoints_locked)

    def checkpoint(self, force: bool = False) -> None:
        if not force and time.monotonic() - self.last_checkpoint < _CHECKPOINT_SECONDS:
            return

        def capture():
            if not force and time.monotonic() - self.last_checkpoint < _CHECKPOINT_SECONDS:
                return None
            checkpoints = self._snapshot_checkpoints_locked()
            for index in self.dirty:
                stream = self.streams.get(index)
                if stream is not None:
                    stream.flush()
            snapshot = {**self.state, "segments": [list(s) for s in self.state["segments"]], "checkpoints": checkpoints}
            self.dirty.clear()
            self.last_checkpoint = time.monotonic()
            return snapshot

        snapshot = self._with_all_parts_locked(capture)
        if snapshot is None:
            return
        with self._io_lock:
            try:
                _write_state_file(self.work, snapshot)
            except OSError as error:
                raise ValueError("The partial checkpoint could not be saved safely.") from error

    def _compute_buckets_locked(self, total: int, buckets: int) -> list[int]:
        filled = [0] * buckets
        span = total / buckets
        for (seg_start, seg_end), off in zip(self.state["segments"], self.offsets):
            if off <= 0:
                continue
            done_end = min(seg_end + 1, seg_start + off)
            first_b = max(0, min(buckets - 1, int(seg_start / span)))
            last_b = max(0, min(buckets - 1, int((done_end - 1) / span)))
            for b in range(first_b, last_b + 1):
                b_start = b * span
                b_end = (b + 1) * span
                overlap = min(done_end, b_end) - max(seg_start, b_start)
                if overlap > 0:
                    filled[b] += overlap
        return [max(0, min(100, round(val / span * 100))) for val in filled]

    def maybe_snapshot_segments(self, total: int, *, force: bool = False, buckets: int = 8) -> list[int] | None:
        if not total or total <= 0:
            return [0] * buckets if force else None
        now = time.monotonic()
        if not force and now - self.last_segment_snapshot < _SEGMENT_SNAPSHOT_SECONDS:
            return None
        with self.condition:
            if not force and now - self.last_segment_snapshot < _SEGMENT_SNAPSHOT_SECONDS:
                return None
            self.last_segment_snapshot = now
            return self._compute_buckets_locked(total, buckets)

    def snapshot_segments(self, total: int, buckets: int = 8) -> list[int]:
        if not total or total <= 0:
            return [0] * buckets
        with self.condition:
            self.last_segment_snapshot = time.monotonic()
            return self._compute_buckets_locked(total, buckets)


class _KeepAliveResponse:
    """Adapter exposing a persistent http.client response with urllib-compatible interface."""

    def __init__(self, raw: http.client.HTTPResponse, url: str, pool: _WorkerKeepAlive):
        self._raw = raw
        self._url = url
        self._pool = pool
        self.status = raw.status
        self.headers = raw.headers
        self._reusable = False

    def geturl(self) -> str:
        return self._url

    def read(self, amt: int | None = None) -> bytes:
        return self._raw.read(amt)

    def read1(self, amt: int = -1) -> bytes:
        return self._raw.read1(amt)

    def readinto(self, buffer) -> int:
        return self._raw.readinto(buffer)

    def mark_reusable(self) -> None:
        self._reusable = not getattr(self._raw, "will_close", True)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self._reusable = False
        self.close()
        return False

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            if not self._reusable:
                self._pool.close()


class _WorkerKeepAlive:
    """Per-worker persistent HTTP/1.1 connection pool for zero-handshake range reuse."""

    def __init__(self, options: DownloadOptions, *, has_system_proxy: bool | None = None):
        self.options = options
        self._conn: http.client.HTTPConnection | None = None
        self._key: tuple[str, str, int] | None = None
        self._has_system_proxy = bool(urllib.request.getproxies()) if has_system_proxy is None else has_system_proxy
        self._range_opener = None

    def range_opener(self):
        if self._range_opener is None:
            self._range_opener = _opener(self.options, segment=True)
        return self._range_opener

    def close(self) -> None:
        conn, self._conn, self._key = self._conn, None, None
        if conn is not None:
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            try:
                conn.close()
            except Exception:
                pass

    def open_range(self, url: str, headers: dict, opener, *, origin_url: str = ""):
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        from proxy_routing import TunedHTTPConnection, TunedHTTPSConnection, should_use_proxy

        if (scheme not in {"http", "https"} or not parsed.hostname
                or should_use_proxy(parsed.hostname, self.options.proxy, self.options.proxy_bypass)):
            return opener.open(_request(url, self.options, headers, origin_url=origin_url), timeout=_TIMEOUT)

        port = parsed.port or (443 if scheme == "https" else 80)
        key = (scheme, parsed.hostname.lower(), port)
        path = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        req_headers = dict(_request(url, self.options, headers, origin_url=origin_url).header_items())
        req_headers["Connection"] = "keep-alive"

        for attempt in range(2):
            reused = self._conn is not None and self._key == key
            if not reused:
                self.close()
                conn_cls = TunedHTTPSConnection if scheme == "https" else TunedHTTPConnection
                self._conn = conn_cls(parsed.hostname, port, timeout=_TIMEOUT)
                self._key = key
            try:
                self._conn.request("GET", path, headers=req_headers)
                resp = self._conn.getresponse()
            except (http.client.RemoteDisconnected, http.client.BadStatusLine,
                    BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close()
                if reused and attempt == 0:
                    continue
                raise
            if resp.status in {301, 302, 303, 307, 308}:
                resp.close()
                self.close()
                return opener.open(_request(url, self.options, headers, origin_url=origin_url), timeout=_TIMEOUT)
            if resp.status >= 400:
                status, reason, hdrs = resp.status, resp.reason, resp.headers
                try:
                    resp.read(65536)
                except Exception:
                    pass
                resp.close()
                self.close()
                raise urllib.error.HTTPError(url, status, reason, hdrs, None)
            return _KeepAliveResponse(resp, url, self)
        raise AssertionError("Unreachable keep-alive state")


def _range_part(url: str, options: DownloadOptions, info: _Info, index: int,
                scheduler: _RangeScheduler, stop: threading.Event, abort: threading.Event,
                limiter: _Limiter, progress: _Progress, keepalive: _WorkerKeepAlive | None = None,
                *, origin_url: str = "") -> None:
    part = scheduler.work / ("data.bin" if scheduler.single_file else f"part-{index:02d}.bin")
    opener = keepalive.range_opener() if keepalive is not None else _opener(options, segment=True)
    for attempt in range(options.retries + 1):
        _stop_check(stop, abort)
        start, end = scheduler.bounds(index)
        if start > end:
            return
        headers = {"Range": f"bytes={start}-{end}"}
        if info.validator:
            headers["If-Range"] = info.validator
        try:
            try:
                if keepalive is not None:
                    response = keepalive.open_range(url, headers, opener, origin_url=origin_url)
                else:
                    response = opener.open(_request(url, options, headers, origin_url=origin_url), timeout=_TIMEOUT)
            except urllib.error.HTTPError as error:
                if error.code in {412, 416}:
                    error.close()
                    raise _RestartRequired("The remote file no longer matches the requested range.") from error
                raise
            with response:
                if response.status == 200:
                    raise _RangeUnsupported("The server stopped honoring range requests.")
                if response.status != 206:
                    raise ValueError("The server returned an unexpected range response.")
                _same_response(info, response, require_validator=True, direct_source=options.direct_source)
                match = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
                expected = (start, end, info.total)
                if not match or tuple(map(int, match.groups())) != expected:
                    raise _RangeUnsupported("The server returned incorrect byte boundaries.")
                remaining = end - start + 1
                if _length(response.headers) not in {None, remaining}:
                    raise _RangeUnsupported("The server returned an incorrect range length.")
                _check_file(part)
                open_mode = "r+b" if scheduler.single_file else "ab"
                with part.open(open_mode, buffering=_FILE_BUFFER) as stream:
                    receiver = _ReceiveBuffer()
                    if scheduler.single_file:
                        stream.seek(start)
                    scheduler.attach_stream(index, stream)
                    try:
                        while remaining:
                            _stop_check(stop, abort)
                            current, current_end = scheduler.bounds(index)
                            if current > current_end:
                                return
                            chunk_size = _read_chunk_size(limiter)
                            block = receiver.read(response, min(chunk_size, remaining, current_end - current + 1))
                            if not block:
                                raise EOFError("The connection ended before the range was complete.")
                            limiter.take(len(block), abort)
                            written = scheduler.write(index, stream, block)
                            remaining -= len(block)
                            scheduler.checkpoint()
                            if written:
                                progress.add(written)
                                if options.on_segments is not None and info.total:
                                    snap = scheduler.maybe_snapshot_segments(info.total)
                                    if snap is not None:
                                        options.on_segments(snap)
                    finally:
                        scheduler.detach_stream(index, stream)
                    # A donated tail belongs to another response now. Closing
                    # this response discards it without counting it as progress.
                    if scheduler.bounds(index)[1] != end:
                        return
                    if response.read(1):
                        raise _RangeUnsupported("The server sent bytes outside the requested range.")
                    if isinstance(response, _KeepAliveResponse):
                        response.mark_reusable()
                return
        except Exception as error:
            if keepalive is not None:
                keepalive.close()
            if not _retryable(error) or attempt == options.retries:
                raise
            _retry_delay(attempt, stop, abort, error=error)


def _ranges_download(url: str, options: DownloadOptions, info: _Info, state: dict, work: Path,
                     stop: threading.Event, limiter: _Limiter, progress: _Progress,
                     *, initial_offsets: list[int] | None = None,
                     initial_hashes: list | None = None,
                     origin_url: str = "") -> list[dict]:
    abort = threading.Event()
    scheduler = _RangeScheduler(state, work, stop, abort,
                                initial_offsets=initial_offsets, initial_hashes=initial_hashes)
    errors = []
    has_system_proxy = bool(urllib.request.getproxies())
    effective_url = info.resolved_url or url

    def worker():
        keepalive = _WorkerKeepAlive(options, has_system_proxy=has_system_proxy)
        try:
            while True:
                index = scheduler.claim()
                if index is None:
                    return
                try:
                    _range_part(effective_url, options, info, index, scheduler, stop, abort,
                                limiter, progress, keepalive, origin_url=origin_url or url)
                except Exception:
                    abort.set()
                    raise
                finally:
                    if options.on_segments is not None and info.total:
                        options.on_segments(scheduler.snapshot_segments(info.total))
                    scheduler.release(index)
        finally:
            keepalive.close()
    try:
        remaining_bytes = sum(scheduler._remaining(index) for index in range(len(scheduler.offsets)))
        workers = min(options.connections, max(1, remaining_bytes // _MIN_RANGE))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers,
                                                   thread_name_prefix="wayline-range") as pool:
            futures = [pool.submit(worker) for _ in range(workers)]
            for future in concurrent.futures.as_completed(futures):
                try:
                    future.result()
                except _Aborted:
                    pass
                except Exception as error:
                    errors.append(error)
                    abort.set()
        _stop_check(stop)
        if errors:
            for error in errors:
                if isinstance(error, (_RestartRequired, _RangeUnsupported)):
                    raise error
            raise errors[0]
        return scheduler.snapshot_checkpoints()
    except BaseException:
        try:
            scheduler.checkpoint(force=True)
        except Exception:
            pass
        raise


def _make_decompressor(encoding: str):
    if encoding in {"gzip", "x-gzip"}:
        return zlib.decompressobj(16 + zlib.MAX_WBITS), False
    if encoding == "deflate":
        return zlib.decompressobj(), True
    return None, False


def _single_http(url: str, options: DownloadOptions, info: _Info, part: Path,
                 stop: threading.Event, limiter: _Limiter, progress: _Progress,
                 initial_response=None, *, origin_url: str = "") -> int:
    opener = _opener(options)
    pending_response = initial_response
    try:
        for attempt in range(options.retries + 1):
            _stop_check(stop)
            _check_file(part)
            with part.open("wb"):
                pass
            if progress.done:
                progress.reset()
            try:
                if attempt == 0 and pending_response is not None:
                    response, pending_response = pending_response, None
                else:
                    response = opener.open(_request(url, options, origin_url=origin_url), timeout=_TIMEOUT)
                with response:
                    if response.status != 200:
                        raise ValueError("The server did not return a complete download.")
                    enc = _same_response(info, response, direct_source=options.direct_source,
                                         allow_compressed=options.allow_gzip)
                    wire_length = _length(response.headers)
                    if info.total is not None and wire_length is not None and enc == "identity" and info.total != wire_length:
                        raise _RestartRequired("The remote file size changed.")
                    expected_wire = wire_length if enc != "identity" else (info.total if info.total is not None else wire_length)
                    decompressor, raw_deflate_fallback = _make_decompressor(enc)
                    wire_count = 0
                    written_count = 0
                    raw_buf = bytearray() if raw_deflate_fallback else None
                    receiver = _ReceiveBuffer()
                    with part.open("wb", buffering=_FILE_BUFFER) as stream:
                        def _emit(chunk: bytes, *, enforce_limit: bool) -> None:
                            nonlocal written_count
                            if not chunk:
                                return
                            if enforce_limit and written_count + len(chunk) > _MAX_DECOMPRESSED:
                                raise ValueError("The compressed download exceeded the maximum decompressed size limit.")
                            limiter.take(len(chunk))
                            stream.write(chunk)
                            written_count += len(chunk)
                            progress.add(len(chunk))

                        while True:
                            _stop_check(stop)
                            chunk_size = _read_chunk_size(limiter)
                            block = receiver.read(response, chunk_size)
                            if not block:
                                break
                            wire_count += len(block)
                            if expected_wire is not None and wire_count > expected_wire:
                                raise ValueError("The server sent more bytes than expected.")
                            if decompressor is not None:
                                max_out = min(_CHUNK, max(1, _MAX_DECOMPRESSED - written_count + 1))
                                if raw_buf is not None:
                                    raw_buf.extend(block)
                                    try:
                                        payload = decompressor.decompress(block, max_out)
                                        if payload or len(raw_buf) >= 64 or decompressor.eof:
                                            raw_buf = None
                                    except zlib.error:
                                        decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
                                        probe = bytes(raw_buf)
                                        raw_buf = None
                                        payload = decompressor.decompress(probe, max_out)
                                else:
                                    payload = decompressor.decompress(block, max_out)
                                while True:
                                    _emit(payload, enforce_limit=True)
                                    pending_tail = decompressor.unconsumed_tail
                                    if not pending_tail:
                                        break
                                    max_out = min(_CHUNK, max(1, _MAX_DECOMPRESSED - written_count + 1))
                                    payload = decompressor.decompress(pending_tail, max_out)
                            else:
                                _emit(block, enforce_limit=False)
                        if decompressor is not None:
                            if not decompressor.eof:
                                raise EOFError("The compressed connection ended before the file was complete.")
                            _emit(decompressor.flush(), enforce_limit=True)
                    if expected_wire is not None and wire_count != expected_wire:
                        raise EOFError("The connection ended before the file was complete.")
                    return written_count
            except Exception as error:
                if not _retryable(error) or attempt == options.retries:
                    raise
                _retry_delay(attempt, stop, error=error)
    finally:
        if pending_response is not None:
            pending_response.close()
    raise AssertionError("Unreachable retry state")


def _ftp_connection(url: str, options: DownloadOptions):
    parsed = urllib.parse.urlsplit(url)
    connection = ftplib.FTP()
    try:
        connection.connect(parsed.hostname, parsed.port or 21, timeout=_TIMEOUT)
        if options.username or options.password:
            connection.login(options.username or "anonymous", options.password)
        else:
            connection.login()
        connection.set_pasv(True)
        connection.voidcmd("TYPE I")
        return connection
    except BaseException:
        connection.close()
        raise


def _ftp_path(url: str) -> str:
    path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
    if not path or path.endswith("/") or "\r" in path or "\n" in path:
        raise ValueError("The FTP URL must identify a file.")
    return path


def _ftp_info(connection, url: str) -> _Info:
    path = _ftp_path(url)
    try:
        total = connection.size(path)
    except ftplib.error_perm:
        total = None
    try:
        modified = connection.sendcmd("MDTM " + path)
    except ftplib.error_perm:
        modified = ""
    return _Info(total, False, modified=modified, location=_digest(url))


def _probe_ftp(url: str, options: DownloadOptions) -> _Info:
    with _ftp_connection(url, options) as connection:
        return _ftp_info(connection, url)


def _single_ftp(url: str, options: DownloadOptions, info: _Info, part: Path,
                stop: threading.Event, limiter: _Limiter, progress: _Progress) -> int:
    resumable = info.total is not None and bool(info.modified)
    for attempt in range(options.retries + 1):
        _stop_check(stop)
        _check_file(part)
        offset = part.stat().st_size if resumable and part.exists() else 0
        if not offset:
            with part.open("wb"):
                pass
            if progress.done:
                progress.reset()
        try:
            with _ftp_connection(url, options) as connection:
                current = _ftp_info(connection, url)
                if current.total != info.total or current.modified != info.modified:
                    raise _RestartRequired("The remote FTP file changed.")
                if info.total is not None and offset == info.total:
                    return offset
                try:
                    data = connection.transfercmd("RETR " + _ftp_path(url), rest=offset or None)
                except ftplib.error_perm:
                    if not offset:
                        raise
                    # REST is optional. Restart safely if the server rejects it.
                    resumable = False
                    with part.open("wb"):
                        pass
                    progress.reset()
                    offset = 0
                    data = connection.transfercmd("RETR " + _ftp_path(url))
                count = offset
                from proxy_routing import tune_socket
                tune_socket(data)
                receiver = _ReceiveBuffer()
                with data, data.makefile("rb", buffering=256 * 1024) as incoming, part.open("ab", buffering=_FILE_BUFFER) as stream:
                    while True:
                        _stop_check(stop)
                        block = receiver.read(incoming, _read_chunk_size(limiter))
                        if not block:
                            break
                        if info.total is not None and count + len(block) > info.total:
                            raise _RestartRequired("The remote FTP file grew during download.")
                        limiter.take(len(block))
                        stream.write(block)
                        count += len(block)
                        progress.add(len(block))
                connection.voidresp()
                if info.total is not None and count != info.total:
                    raise EOFError("The FTP connection ended before the file was complete.")
                return count
        except Exception as error:
            if not _retryable(error) or attempt == options.retries:
                raise
            _retry_delay(attempt, stop)
    raise AssertionError("Unreachable retry state")


def _segments(total: int | None, count: int, mode: str) -> list[list[int]]:
    if mode != "range" or total is None or total == 0:
        return [[0, total - 1 if total is not None else -1]]
    count = min(count, max(1, total // _MIN_RANGE))
    return [[total * i // count, total * (i + 1) // count - 1] for i in range(count)]


def _verify_refreshed_prefix(url: str, options: DownloadOptions, work: Path, info: _Info,
                             candidate: dict, stop: threading.Event,
                             *, origin_url: str = "") -> bool:
    """Verify up to 4 KiB of existing verified bytes against a refreshed or unvalidated URL."""
    segments = candidate["segments"]
    checkpoints = candidate["checkpoints"]
    single_file = candidate.get("storage") == "single"
    data_path = work / "data.bin"
    sample = None
    for index, (bounds, checkpoint) in enumerate(zip(segments, checkpoints)):
        if checkpoint["size"] > 0:
            sample_len = min(4096, checkpoint["size"], bounds[1] - bounds[0] + 1)
            if sample_len <= 0:
                continue
            if single_file:
                if data_path.exists():
                    with data_path.open("rb") as stream:
                        stream.seek(bounds[0])
                        local = stream.read(sample_len)
                    if len(local) == sample_len:
                        sample = (bounds[0], sample_len, local)
                        break
            else:
                part = work / f"part-{index:02d}.bin"
                if part.exists():
                    with part.open("rb") as stream:
                        local = stream.read(sample_len)
                    if len(local) == sample_len:
                        sample = (bounds[0], sample_len, local)
                        break
    if sample is None:
        return True
    offset, sample_len, local = sample
    end = offset + sample_len - 1
    _stop_check(stop)
    opener = _opener(options)
    try:
        request = _request(url, options, {"Range": f"bytes={offset}-{end}"}, origin_url=origin_url or url)
        with opener.open(request, timeout=_TIMEOUT) as response:
            if response.status != 206:
                return False
            _encoding(response.headers)
            for header, expected in (("ETag", info.etag), ("Last-Modified", info.modified)):
                actual = response.headers.get(header, "")
                if expected and actual and expected != actual:
                    return False
            match = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
            if not match or tuple(map(int, match.groups()[:3])) != (offset, end, info.total):
                return False
            remote = response.read(sample_len + 1)
            return len(remote) == sample_len and hmac.compare_digest(remote, local)
    except Exception:
        return False


def _prepare(work: Path, identity: str, info: _Info, mode: str, count: int,
             url: str = "", options: DownloadOptions | None = None,
             stop: threading.Event | None = None) -> tuple[dict, list[int], list]:
    state = None
    offsets: list[int] = []
    hashes: list = []
    if work.is_symlink() or work.is_junction():
        raise ValueError("The partial download directory is a symbolic link.")
    if work.exists():
        _work_entries(work)
        try:
            metadata = work / "state.json"
            _check_file(metadata)
            if metadata.stat().st_size > 4 * 1024 * 1024:
                raise ValueError("The partial metadata is too large")
            candidate = json.loads(metadata.read_text(encoding="utf-8"))
            same_source = candidate.get("source") == identity and candidate.get("location") == info.location
            allow_refresh = (not same_source and options is not None and options.allow_refreshed_source
                             and mode == "range" and info.ranges and info.total is not None and info.total > 0
                             and bool(url) and stop is not None)
            has_validator = bool(info.validator)
            allow_unvalidated_range = (
                not has_validator and same_source and mode == "range" and info.ranges
                and info.total is not None and info.total >= _MIN_RANGE and stop is not None
            )
            if ((has_validator or allow_unvalidated_range)
                    and candidate.get("format") in ({_FORMAT} | _LEGACY_FORMATS)
                    and (same_source or allow_refresh or allow_unvalidated_range)
                    and candidate.get("mode") == mode
                    and candidate.get("total") == info.total and candidate.get("etag") == info.etag
                    and candidate.get("modified") == info.modified):
                segments = candidate["segments"]
                if (not isinstance(segments, list) or not 1 <= len(segments) <= _MAX_PARTS
                        or any(not isinstance(s, list) or len(s) != 2
                               or any(type(n) is not int for n in s) for s in segments)):
                    raise ValueError("Invalid partial geometry")
                if mode == "range":
                    ordered = sorted(segments)
                    if ordered[0][0] != 0 or ordered[-1][1] != info.total - 1:
                        raise ValueError("Invalid partial boundaries")
                    if (segments != [[0, -1]] and any(a > b for a, b in ordered)) or any(
                            ordered[i - 1][1] + 1 != ordered[i][0] for i in range(1, len(ordered))):
                        raise ValueError("Invalid partial boundaries")
                elif segments != _segments(info.total, 1, mode):
                    raise ValueError("Invalid partial geometry")
                checkpoints = candidate["checkpoints"]
                if not isinstance(checkpoints, list) or len(checkpoints) != len(segments):
                    raise ValueError("Invalid partial checkpoints")
                single_file = candidate.get("storage") == "single"
                if single_file:
                    data_path = work / "data.bin"
                    _check_file(data_path)
                    if not data_path.exists() or data_path.stat().st_size != info.total:
                        raise ValueError("The staged file size does not match.")

                    def verify_single(args):
                        bounds, ckpt = args
                        maximum = bounds[1] - bounds[0] + 1
                        if not isinstance(ckpt, dict) or type(ckpt.get("size")) is not int or not 0 <= ckpt["size"] <= maximum:
                            raise ValueError("Invalid checkpoint size")
                        hasher = _hasher_for_slice(data_path, ckpt["size"], bounds[0])
                        if ckpt.get("sha256") != hasher.hexdigest():
                            raise ValueError("The partial file failed verification")
                        return ckpt["size"], hasher

                    if len(segments) > 1 and info.total >= _MIN_RANGE:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(segments))) as pool:
                            verified = list(pool.map(verify_single, zip(segments, checkpoints)))
                    else:
                        verified = [verify_single(pair) for pair in zip(segments, checkpoints)]
                    offsets = [item[0] for item in verified]
                    hashes = [item[1] for item in verified]
                else:
                    trims = []

                    def verify_part(args):
                        idx, (bounds, ckpt) = args
                        part = work / f"part-{idx:02d}.bin"
                        _check_file(part)
                        size = part.stat().st_size if part.exists() else 0
                        maximum = bounds[1] - bounds[0] + 1 if info.total is not None else size
                        if not isinstance(ckpt, dict) or type(ckpt.get("size")) is not int or not 0 <= ckpt["size"] <= min(size, maximum):
                            raise ValueError("Invalid checkpoint size")
                        hasher = _hasher_for_slice(part, ckpt["size"], 0)
                        if ckpt.get("sha256") != hasher.hexdigest():
                            raise ValueError("The partial file failed verification")
                        return idx, part, size, ckpt["size"], hasher

                    if len(segments) > 1:
                        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(segments))) as pool:
                            verified = list(pool.map(verify_part, enumerate(zip(segments, checkpoints))))
                    else:
                        verified = [verify_part(item) for item in enumerate(zip(segments, checkpoints))]
                    for _idx, part, size, ckpt_size, hasher in verified:
                        if size != ckpt_size:
                            trims.append((part, ckpt_size))
                        offsets.append(ckpt_size)
                        hashes.append(hasher)
                    # A crash can leave bytes beyond a durable checkpoint, or an
                    # uncheckpointed donated range. Reuse only verified prefixes.
                    for part, size in trims:
                        with part.open("r+b") as stream:
                            stream.truncate(size)
                if not same_source or not has_validator:
                    probe_url = info.resolved_url or url
                    if not _verify_refreshed_prefix(probe_url, options or DownloadOptions(), work, info, candidate, stop, origin_url=url):
                        raise ValueError("Refreshed URL bytes do not match existing partial.")
                    candidate["source"] = identity
                    candidate["location"] = info.location
                if single_file:
                    for path in _work_entries(work):
                        if _PART_NAME.fullmatch(path.name):
                            path.unlink()
                else:
                    retained = {f"part-{index:02d}.bin" for index in range(len(segments))}
                    for path in _work_entries(work):
                        if _PART_NAME.fullmatch(path.name) and path.name not in retained:
                            path.unlink()
                candidate["format"] = _FORMAT
                if not same_source:
                    _save_state(work, candidate, candidate["checkpoints"],
                                open_streams={}, dirty_indices=set())
                state = candidate
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            state = None
            offsets = []
            hashes = []
        if state is None:
            _clear_work(work)
    if state is None:
        work.mkdir(parents=False, exist_ok=False)
        segments = _segments(info.total, count, mode)
        use_single = mode == "range" and info.total is not None and info.total > 0
        state = {"format": _FORMAT, "source": identity, "mode": mode, "total": info.total,
                 "etag": info.etag, "modified": info.modified, "location": info.location,
                 "segments": segments}
        if use_single:
            state["storage"] = "single"
            data_path = work / "data.bin"
            _check_file(data_path)
            with data_path.open("wb") as stream:
                stream.truncate(info.total)
            offsets = [0] * len(segments)
            hashes = [hashlib.sha256() for _ in segments]
        else:
            offsets = [0] * len(segments)
            hashes = [hashlib.sha256() for _ in segments]
        # No downloaded bytes exist yet. A crash before the first checkpoint
        # simply discards this empty/unverified state on restart. Avoid forcing
        # an extra journal flush for every new (especially tiny) download.
        state["checkpoints"] = [{"size": 0, "sha256": hashlib.sha256().hexdigest()}
                                for _ in segments]
        _write_state_file(work, state, durable=False)
    return state, offsets, hashes


def _unique_target_path(target: Path) -> Path:
    prefix, suffix = target.stem, target.suffix
    candidate = target
    for index in range(2, 1002):
        if not candidate.exists() and not candidate.is_symlink() and not candidate.is_junction():
            return candidate
        candidate = target.with_name(f"{prefix} ({index}){suffix}")
    return candidate


def _check_disk_space(directory: Path, required_bytes: int | None) -> None:
    if type(required_bytes) is not int or required_bytes <= 0:
        return
    probe_dir = directory
    while not probe_dir.exists() and probe_dir.parent != probe_dir:
        probe_dir = probe_dir.parent
    try:
        free = shutil.disk_usage(probe_dir).free
    except OSError:
        return
    if free < required_bytes:
        raise ValueError(
            f"Not enough free disk space on {probe_dir.anchor or str(probe_dir)} "
            f"(need {required_bytes:,} bytes, {free:,} bytes available)."
        )


def _publish_staged_file(staged: Path, target: Path, *, auto_rename: bool = False) -> Path:
    from windows_files import has_link_component

    candidate = target
    attempts = 500 if auto_rename else 1
    prefix, suffix = target.stem, target.suffix
    for idx in range(attempts):
        if idx > 0:
            candidate = target.with_name(f"{prefix} ({idx + 1}){suffix}")
        if has_link_component(candidate):
            raise ValueError("The download destination cannot be a symbolic link or junction.")
        if auto_rename and (candidate.exists() or candidate.is_symlink() or candidate.is_junction()):
            continue
        try:
            if os.name == "nt":
                os.rename(staged, candidate)
            else:
                os.link(staged, candidate)
                staged.unlink()
            return candidate
        except FileExistsError:
            if not auto_rename or idx == attempts - 1:
                raise
    raise FileExistsError("The download destination already exists.")


def _publish(target: Path, work: Path, state: dict, size: int, stop: threading.Event,
             before_publish: Callable[[Path], None] | None = None,
             *, source_url: str = "", referrer_url: str = "",
             auto_rename: bool = False) -> Path:
    from windows_files import has_link_component, mark_download
    if has_link_component(target.parent) or has_link_component(work):
        raise ValueError("The download folders cannot contain a symbolic link or junction.")
    if state.get("storage") == "single" and size > 0:
        data_path = work / "data.bin"
        _check_file(data_path)
        if not data_path.exists() or data_path.stat().st_size != size:
            raise ValueError("The assembled file failed its size check.")
        _stop_check(stop)
        if work.parent == target.parent:
            mark_download(data_path, host_url=source_url, referrer_url=referrer_url)
            if before_publish is not None:
                before_publish(data_path)
                _stop_check(stop)
            published = _publish_staged_file(data_path, target, auto_rename=auto_rename)
            _clear_work(work)
            return published
        staging = _assembly_dir(target)
        staging.mkdir(exist_ok=True)
        entries = _work_entries(staging)
        if any(entry.name != "complete.tmp" for entry in entries):
            raise ValueError("The destination staging directory contains unrelated files.")
        temporary = staging / "complete.tmp"
        _check_file(temporary)
        written = 0
        with data_path.open("rb", buffering=_PUBLISH_CHUNK) as stream, temporary.open("wb", buffering=_PUBLISH_CHUNK) as output:
            for block in iter(lambda: stream.read(_PUBLISH_CHUNK), b""):
                _stop_check(stop)
                output.write(block)
                written += len(block)
            output.flush()
        if written != size:
            raise ValueError("The assembled file failed its size check.")
        _stop_check(stop)
        mark_download(temporary, host_url=source_url, referrer_url=referrer_url)
        if before_publish is not None:
            before_publish(temporary)
            _stop_check(stop)
        published = _publish_staged_file(temporary, target, auto_rename=auto_rename)
        _clear_work(work)
        staging.rmdir()
        return published

    if len(state["segments"]) == 1 and work.parent == target.parent and size > 0:
        part = work / "part-00.bin"
        _check_file(part)
        if not part.exists() or part.stat().st_size != size:
            raise ValueError("The assembled file failed its size check.")
        _stop_check(stop)
        mark_download(part, host_url=source_url, referrer_url=referrer_url)
        if before_publish is not None:
            before_publish(part)
            _stop_check(stop)
        published = _publish_staged_file(part, target, auto_rename=auto_rename)
        _clear_work(work)
        return published

    staging = work
    if work.parent != target.parent:
        staging = _assembly_dir(target)
        staging.mkdir(exist_ok=True)
        entries = _work_entries(staging)
        if any(entry.name != 'complete.tmp' for entry in entries):
            raise ValueError('The destination staging directory contains unrelated files.')
    temporary = staging / "complete.tmp"
    _check_file(temporary)
    written = 0
    with temporary.open("wb", buffering=_PUBLISH_CHUNK) as output:
        for index in sorted(range(len(state["segments"])), key=lambda i: state["segments"][i][0]):
            part = work / f"part-{index:02d}.bin"
            _check_file(part)
            if not part.exists() and size == 0:
                continue
            with part.open("rb", buffering=_PUBLISH_CHUNK) as stream:
                for block in iter(lambda: stream.read(_PUBLISH_CHUNK), b""):
                    _stop_check(stop)
                    output.write(block)
                    written += len(block)
        output.flush()
    if written != size:
        raise ValueError("The assembled file failed its size check.")
    _stop_check(stop)
    mark_download(temporary, host_url=source_url, referrer_url=referrer_url)
    if before_publish is not None:
        before_publish(temporary)
        _stop_check(stop)
    published = _publish_staged_file(temporary, target, auto_rename=auto_rename)
    _clear_work(work)
    if staging != work:
        staging.rmdir()
    return published


def _browser_stream_size(source, expected=None):
    try:
        size = source.size
    except Exception:
        raise ValueError("The browser file stream is unavailable.") from None
    for value in (size, expected):
        if value is not None and (type(value) is not int or not 0 <= value <= _MAX_BROWSER_STREAM):
            raise ValueError("Browser file streams must be between 0 bytes and 8 GiB.")
    if size is not None and expected is not None and size != expected:
        raise ValueError("The browser file stream size differs from the expected download.")
    return size if size is not None else expected


def _run_browser_download(target, options, stop, progress):
    """Consume a single-use RAM source without probing or replaying its URL."""
    source = options.browser_stream
    limiter = None
    state = None
    started = False
    try:
        _stop_check(stop)
        if not 1 <= options.connections <= 32 or not 0 <= options.retries <= 10 or options.limit_kib < 0:
            raise ValueError("Use 1–32 connections, 0–10 retries, and a nonnegative speed limit.")
        if any(not callable(getattr(source, name, None)) for name in ("start", "read", "close")):
            raise ValueError("The browser file stream is unavailable.")
        total = _browser_stream_size(source, options.expected_bytes)
        target = Path(target).absolute()
        if not target.name:
            raise FileExistsError("The download destination already exists.")
        if target.exists() or target.is_symlink() or target.is_junction():
            if options.auto_rename_on_collision and not _work_dir(target, options.partial_folder).exists():
                target = _unique_target_path(target)
            else:
                raise FileExistsError("The download destination already exists.")
        from windows_files import has_link_component
        if has_link_component(target.parent):
            raise ValueError("The download destination folder cannot contain a symbolic link or junction.")
        work = _work_dir(target, options.partial_folder)
        if options.partial_folder and has_link_component(work.parent):
            raise ValueError("The temporary parts folder cannot contain a symbolic link or junction.")
        target.parent.mkdir(parents=True, exist_ok=True)
        if options.partial_folder:
            work.parent.mkdir(parents=True, exist_ok=True)
        _check_disk_space(work.parent, total)
        if work.parent != target.parent:
            _check_disk_space(target.parent, total)
        info = _Info(total, False)
        # Single-mode state is never resumed. Persist neither URLs nor browser credentials.
        state, _, _ = _prepare(work, _digest("browser-stream"), info, "single", 1)
        limiter = _Limiter(options.limit_kib, stop, options.shared_bandwidth)
        reporter = _Progress(0, total, progress)
        if options.on_metadata is not None:
            options.on_metadata({"resumable": False, "etag": "", "last_modified": "", "host": ""})
        part = work / "part-00.bin"
        _check_file(part)
        size = 0
        with part.open("wb", buffering=_FILE_BUFFER) as output:
            _stop_check(stop)
            started = True
            try:
                source.start(stop)
            except Exception:
                _stop_check(stop)
                raise ValueError("The browser file stream could not be started. Retry from its source page.") from None
            while True:
                _stop_check(stop)
                requested = min(_read_chunk_size(limiter), _MAX_BROWSER_STREAM - size + 1)
                try:
                    block = source.read(requested)
                except Exception:
                    _stop_check(stop)
                    raise ValueError("The browser file stream was interrupted. Retry from its source page.") from None
                _stop_check(stop)
                if not isinstance(block, bytes) or len(block) > requested:
                    raise ValueError("The browser file stream returned an invalid data chunk.")
                if not block:
                    break
                if size + len(block) > _MAX_BROWSER_STREAM:
                    raise ValueError("The browser file stream exceeded the 8 GiB limit.")
                if total is not None and size + len(block) > total:
                    raise ValueError("The browser file stream sent more bytes than expected.")
                limiter.take(len(block))
                if total is None:
                    _check_disk_space(work.parent, len(block))
                output.write(block)
                size += len(block)
                reporter.add(len(block))
        if total is not None and size != total:
            raise ValueError("The browser file stream ended before the file was complete.")
        if work.parent != target.parent:
            _check_disk_space(target.parent, size)
        result = _publish(target, work, state, size, stop, options.before_publish,
                          auto_rename=options.auto_rename_on_collision)
        state = None
        reporter.finish(size)
        return result
    except BaseException as error:
        if state is not None:
            _save_state(work, state)
        # This source cannot be replayed; queue retry must not turn a disk error into another fetch.
        if started and isinstance(error, OSError):
            raise ValueError("The browser file could not be saved. Check the destination and retry from its source page.") from None
        raise
    finally:
        try:
            source.close()
        except Exception:
            pass
        if limiter is not None:
            limiter.flush()


def run_download(url: str, target: str | Path, options: DownloadOptions,
                 stop: threading.Event, progress: Callable[[int, int | None], None]) -> Path:
    """Download HTTP(S) or passive FTP; pause by setting ``stop``.

    HTTP credentials are sent only over TLS or to loopback, and never forwarded
    across origins. Existing files are never overwritten. A zero bandwidth cap
    means unlimited; limits are shared by all segments of this download.
    """
    if options.browser_stream is not None:
        return _run_browser_download(target, options, stop, progress)
    if not isinstance(url, str):
        raise ValueError("Enter a download URL.")
    url = url.strip()
    if any(ord(character) < 32 or ord(character) == 127 for character in url):
        raise ValueError("The URL contains control characters.")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https", "ftp"} or not parsed.hostname:
        raise ValueError("Use an HTTP, HTTPS, or FTP file URL.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Put HTTP credentials in the authentication fields, not in the URL.")
    parsed.port  # Validate the port before opening a connection.
    url = urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.query, ""))
    if not 1 <= options.connections <= 32 or not 0 <= options.retries <= 10 or options.limit_kib < 0:
        raise ValueError("Use 1–32 connections, 0–10 retries, and a nonnegative speed limit.")
    ftp = parsed.scheme.lower() == "ftp"
    if ftp and options.proxy:
        raise ValueError("FTP uses a direct passive connection; proxies apply to HTTP(S).")
    if ftp:
        _ftp_path(url)
    target = Path(target).absolute()
    if not target.name:
        raise FileExistsError("The download destination already exists.")
    if target.exists() or target.is_symlink() or target.is_junction():
        if options.auto_rename_on_collision and not _work_dir(target, options.partial_folder).exists():
            target = _unique_target_path(target)
        else:
            raise FileExistsError("The download destination already exists.")
    from windows_files import has_link_component
    if has_link_component(target.parent):
        raise ValueError("The download destination folder cannot contain a symbolic link or junction.")
    target.parent.mkdir(parents=True, exist_ok=True)
    work = _work_dir(target, options.partial_folder)
    if options.partial_folder:
        if has_link_component(work.parent):
            raise ValueError("The temporary parts folder cannot contain a symbolic link or junction.")
        work.parent.mkdir(parents=True, exist_ok=True)
    identity = _digest(url if not (options.username or options.password) else
                       json.dumps([url, options.username, options.password], separators=(",", ":")))
    force_single = False
    limiter = _Limiter(options.limit_kib, stop, options.shared_bandwidth)
    try:
        for recovery in range(3):
            _stop_check(stop)
            probe_response = None
            for attempt in range(options.retries + 1):
                try:
                    if ftp:
                        info = _probe_ftp(url, options)
                    else:
                        info, probe_response = _probe_http(url, options, stop)
                    break
                except Exception as error:
                    if not _retryable(error) or attempt == options.retries:
                        raise
                    _retry_delay(attempt, stop, error=error)
            try:
                if (options.expected_bytes is not None and info.content_encoding == "identity"
                        and info.total is not None
                        and info.total != options.expected_bytes):
                    raise ValueError("The server file size differs from the browser download.")
                can_range = (
                    info.ranges and info.total is not None and info.total > 0 and not force_single
                    and (bool(info.validator) or info.total >= _MIN_RANGE)
                )
                mode = "ftp" if ftp else ("range" if can_range else "single")
                if info.total is not None and info.total > 0 and not (work / "data.bin").exists():
                    staged_bytes = sum(
                        entry.stat().st_size for entry in work.iterdir() if entry.is_file()
                    ) if work.exists() else 0
                    _check_disk_space(work.parent, max(0, info.total - staged_bytes))
                if options.on_metadata is not None:
                    options.on_metadata({
                        "resumable": bool(info.ranges and (ftp or info.validator or (info.total and info.total >= _MIN_RANGE))),
                        "etag": info.etag,
                        "last_modified": info.modified,
                        "host": info.host,
                    })
                connections = (_connection_count(options, parsed.hostname or "", *info.redirect_hosts, info.host)
                               if mode == "range" else 1)
                state, init_offsets, init_hashes = _prepare(work, identity, info, mode, connections, url, options, stop)
                done = sum(init_offsets) if mode == "range" else sum(
                    (work / f"part-{i:02d}.bin").stat().st_size
                    for i in range(len(state["segments"])) if (work / f"part-{i:02d}.bin").exists()
                )
                reporter = _Progress(done, info.total, progress)
                range_checkpoints = None
                restart = None
                try:
                    if info.total == 0:
                        size = 0
                    elif mode == "range":
                        if probe_response is not None:
                            probe_response.close()
                            probe_response = None
                        range_checkpoints = _ranges_download(
                            url, replace(options, connections=connections), info, state, work,
                            stop, limiter, reporter,
                            initial_offsets=init_offsets, initial_hashes=init_hashes, origin_url=url,
                        )
                        size = info.total
                    elif ftp:
                        size = _single_ftp(url, options, info, work / "part-00.bin", stop, limiter, reporter)
                    else:
                        pending = probe_response
                        probe_response = None
                        size = _single_http(info.resolved_url or url, options, info, work / "part-00.bin",
                                            stop, limiter, reporter, initial_response=pending, origin_url=url)
                except (_RestartRequired, _RangeUnsupported) as error:
                    restart = error
                except BaseException:
                    if mode != "range":
                        _save_state(work, state)
                    raise
            finally:
                if probe_response is not None:
                    probe_response.close()
                    probe_response = None
            if restart is not None:
                _stop_check(stop)
                if recovery == 2:
                    raise ValueError("The server repeatedly changed the file or returned invalid byte ranges.") from restart
                if isinstance(restart, _RangeUnsupported):
                    force_single = True
                _clear_work(work)
                progress(0, info.total)
                continue
            if options.expected_bytes is not None and info.content_encoding == "identity" and size != options.expected_bytes:
                _clear_work(work)
                raise ValueError("The downloaded file size differs from the browser download.")
            try:
                result = _publish(target, work, state, size, stop, options.before_publish,
                                  source_url=info.resolved_url or url, referrer_url=options.referer,
                                  auto_rename=options.auto_rename_on_collision)
            except BaseException:
                _save_state(work, state, range_checkpoints)
                raise
            reporter.finish(size)
            return result
        raise AssertionError("Unreachable recovery state")
    finally:
        limiter.flush()
