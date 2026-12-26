"""Conditional HTTP refresh of an existing completed download.

The queue must serialize refreshes for a destination, just as ordinary transfers
are serialized. Validator files contain no source URLs, credentials, or paths.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from typing import Callable
import urllib.error
import urllib.parse
import urllib.request

from transfer import (DownloadOptions, _CHUNK, _Limiter, _Progress, _Redirects,
                      _TIMEOUT, _encoding, _length, _request, _retry_delay,
                      _retryable, _stop_check)


@dataclass(frozen=True)
class _Snapshot:
    identity: tuple
    size: int
    sha256: str


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _regular(path: Path) -> None:
    if path.is_symlink() or path.is_junction() or (path.exists() and not path.is_file()):
        raise ValueError("The refresh path must be a regular file.")


def _identity(info) -> tuple:
    # Windows path stat and handle fstat can expose different ctime values
    # after rename. File ID, size, mtime and the content hash remain stable.
    changed = info.st_ctime_ns if os.name != "nt" else 0
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed


def _snapshot(path: Path, stop: threading.Event) -> _Snapshot:
    _stop_check(stop)
    _regular(path)
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("The completed download is not a regular file.")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if _identity(opened) != _identity(before):
            raise ValueError("The local file changed during refresh; the existing file was kept.")
        for block in iter(lambda: stream.read(_CHUNK), b""):
            _stop_check(stop)
            digest.update(block)
        after = os.fstat(stream.fileno())
    _regular(path)
    if _identity(before) != _identity(after) or _identity(before) != _identity(path.stat()):
        raise ValueError("The local file changed during refresh; the existing file was kept.")
    return _Snapshot(_identity(before), before.st_size, digest.hexdigest())


def _validator(value) -> str:
    return (value if isinstance(value, str) and len(value) <= 16_384
            and all(32 <= ord(char) < 127 for char in value) else "")


def _load_metadata(path: Path, source: str, target: str, current: _Snapshot) -> dict | None:
    _regular(path)
    if not path.exists():
        return None
    try:
        if path.stat().st_size > 64 * 1024:
            return None
        state = json.loads(path.read_text(encoding="utf-8"))
        if (state["format"] != "wayline-refresh-v1" or state["source"] != source
                or state["target"] != target or type(state["size"]) is not int
                or state["size"] != current.size or state["sha256"] != current.sha256
                or not isinstance(state["location"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", state["location"])):
            return None
        state["etag"], state["modified"] = _validator(state["etag"]), _validator(state["modified"])
        return state
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        # Untrusted or missing validators require a full comparison download.
        return None


def _save_metadata(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink() or path.parent.is_junction() or not path.parent.is_dir():
        raise ValueError("The refresh metadata directory is not a regular directory.")
    _regular(path)
    descriptor, name = tempfile.mkstemp(prefix=".refresh-state-", suffix=".tmp", dir=path.parent)
    pending = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(state, stream, separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


class _RefreshRedirects(_Redirects):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        result = super().redirect_request(req, fp, code, msg, headers, newurl)
        if result is not None:
            # A validator belongs to one resource. A redirected refresh safely
            # fetches and compares again instead of trusting another endpoint.
            for header in ("If-none-match", "If-modified-since", "Proxy-authorization"):
                result.remove_header(header)
        return result


def _opener(options: DownloadOptions):
    from proxy_routing import build_proxy_handlers

    handlers = build_proxy_handlers(options.proxy, options.proxy_bypass)
    handlers.append(_RefreshRedirects())
    return urllib.request.build_opener(*handlers)


def _receive(response, target: Path, options: DownloadOptions, stop: threading.Event,
             progress: Callable[[int, int | None], None]) -> tuple[Path, int, str]:
    if response.status != 200 or response.headers.get("Content-Range") is not None:
        raise ValueError("The refresh server did not return a complete file.")
    _encoding(response.headers)
    expected = _length(response.headers)
    reporter = _Progress(0, expected, progress)
    limiter = _Limiter(options.limit_kib, stop, options.shared_bandwidth)
    descriptor, name = tempfile.mkstemp(prefix=".wayline-refresh-", suffix=".tmp", dir=target.parent)
    staging = Path(name)
    count, digest = 0, hashlib.sha256()
    try:
        with os.fdopen(descriptor, "wb") as stream:
            while True:
                _stop_check(stop)
                read_limit = _CHUNK if expected is None else min(_CHUNK, max(0, expected - count))
                if read_limit == 0:
                    extra = response.read1(1)
                    if extra:
                        raise ValueError("The refresh server sent more bytes than expected.")
                    break
                block = response.read1(read_limit)
                if not block:
                    break
                limiter.take(len(block))
                count += len(block)
                if expected is not None and count > expected:
                    raise ValueError("The refresh server sent more bytes than expected.")
                stream.write(block)
                digest.update(block)
                reporter.add(len(block))
            if expected is not None and count != expected:
                raise EOFError("The refresh connection ended before the file was complete.")
            stream.flush()
            os.fsync(stream.fileno())
        # Report completion before publication so a callback that pauses or
        # fails cannot replace the previous file and then report a failure.
        reporter.finish(count)
        _stop_check(stop)
        return staging, count, digest.hexdigest()
    except BaseException:
        staging.unlink(missing_ok=True)
        raise
    finally:
        limiter.flush()


def run_refresh(url: str, target: str | Path, options: DownloadOptions,
                stop: threading.Event, progress: Callable[[int, int | None], None], *,
                metadata_dir: str | Path, job_id: str) -> Path:
    """Refresh one existing HTTP(S) file, preserving it on interruption or error.

    A first run fetches and compares the whole representation. Later runs use
    saved ETag/Last-Modified validators only while local bytes still match the
    baseline. Redirects strip credentials across origins and drop validators.
    Refreshes use a single GET, sharing the ordinary speed/quota pool; browser
    ``expected_bytes`` from an earlier version does not constrain new versions.
    The caller must serialize operations for this target and job ID.
    """
    if (not isinstance(url, str) or not isinstance(job_id, str) or not job_id
            or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
        raise ValueError("Enter a complete HTTP or HTTPS refresh URL and a job ID.")
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None or parsed.port == 0):
        raise ValueError("Refresh requires an HTTP or HTTPS URL without embedded credentials.")
    if not 0 <= options.retries <= 10 or options.limit_kib < 0:
        raise ValueError("Use 0–10 retries and a nonnegative speed limit.")
    url = urllib.parse.urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path, parsed.query, ""))
    target = Path(target).absolute()
    current = _snapshot(target, stop)
    source_key, target_key = _digest(url), _digest(os.path.normcase(str(target)))
    metadata = Path(metadata_dir) / (_digest(job_id) + ".json")
    baseline = _load_metadata(metadata, source_key, target_key, current)
    headers = {}
    if baseline is not None:
        if baseline["etag"]:
            headers["If-None-Match"] = baseline["etag"]
        elif baseline["modified"]:
            headers["If-Modified-Since"] = baseline["modified"]
    opener = _opener(options)
    for attempt in range(options.retries + 1):
        staging = None
        try:
            _stop_check(stop)
            try:
                req_headers = {"Accept-Encoding": "identity", **headers}
                response = opener.open(_request(url, options, req_headers), timeout=_TIMEOUT)
            except urllib.error.HTTPError as error:
                if error.code != 304:
                    error.close()
                    raise
                with error:
                    if (not headers or baseline is None or baseline["location"] != source_key
                            or _digest(error.geturl()) != baseline["location"]):
                        raise ValueError("The refresh server returned an unverified unchanged response.")
                    progress(current.size, current.size)
                    if _snapshot(target, stop) != current:
                        raise ValueError("The local file changed during refresh; the existing file was kept.")
                    _stop_check(stop)
                    return target
            with response:
                final_url = response.geturl()
                staging, size, digest = _receive(response, target, options, stop, progress)
                state = {"format": "wayline-refresh-v1", "source": source_key, "target": target_key,
                         "size": size, "sha256": digest, "location": _digest(final_url),
                         "etag": _validator(response.headers.get("ETag", "")),
                         "modified": _validator(response.headers.get("Last-Modified", ""))}
            if _snapshot(target, stop) != current:
                raise ValueError("The local file changed during refresh; the existing file was kept.")
            # Save first: a metadata error must leave the previous file intact.
            # If publication subsequently fails, the mismatched baseline simply
            # causes a complete comparison on the next run.
            changed = (size, digest) != (current.size, current.sha256)
            if changed:
                from windows_files import mark_download
                mark_download(staging, host_url=final_url, referrer_url=options.referer)
            if changed and options.before_publish:
                options.before_publish(staging)
                _stop_check(stop)
            _save_metadata(metadata, state)
            if _snapshot(target, stop) != current:
                raise ValueError("The local file changed during refresh; the existing file was kept.")
            _stop_check(stop)
            if changed:
                os.replace(staging, target)
            return target
        except Exception as error:
            if attempt == options.retries or not _retryable(error):
                raise
            _retry_delay(attempt, stop, error=error)
        finally:
            if staging is not None:
                staging.unlink(missing_ok=True)
    raise AssertionError("Unreachable refresh retry state")
