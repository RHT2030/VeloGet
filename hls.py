"""Download finite, unencrypted HLS playlists (MPEG-TS & fMP4) in parallel with resume."""

from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import threading
import time
from threading import Event
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import build_opener

from proxy_routing import TunedHTTPConnection, TunedHTTPSConnection, build_proxy_handlers, should_use_proxy
from transfer import (DownloadOptions, DownloadPaused, _Aborted, _CHUNK, _CONTENT_RANGE, _Limiter, _PUBLISH_CHUNK, _Progress,
                      _Redirects, _TIMEOUT, _assembly_dir, _check_file, _clear_work, _digest,
                      _encoding, _length, _origin, _publish_staged_file, _request, _retry_delay,
                      _retryable, _stop_check, _unique_target_path, _work_dir, _work_entries,
                      _ReceiveBuffer, _read_chunk_size)


_PACKET = 188
_MAX_PLAYLIST = 2 * 1024 * 1024
_MAX_SEGMENT = 128 * 1024 * 1024
_MAX_OUTPUT = 16 * 1024 * 1024 * 1024
_MAX_SEGMENTS = 10_000
_MAX_VARIANTS = 32
_ATTRIBUTE = re.compile(r'([A-Z0-9-]+)=("[^"\r\n]*"|[^",\s]+)(,|$)')
_DURATION = re.compile(r'[0-9]+(?:\.[0-9]+)?')
_BYTERANGE = re.compile(r'^([0-9]+)(?:@([0-9]+))?$')
_UNSUPPORTED_TAGS = {
    '#EXT-X-GAP': 'HLS playlists with missing segments',
    '#EXT-X-I-FRAMES-ONLY': 'I-frame-only HLS',
    '#EXT-X-PART': 'Partial HLS segments',
    '#EXT-X-PRELOAD-HINT': 'Low-latency HLS preload hints',
    '#EXT-X-SKIP': 'Delta HLS playlists',
}
_MASTER_TAGS = {'#EXT-X-STREAM-INF', '#EXT-X-MEDIA', '#EXT-X-I-FRAME-STREAM-INF'}
_MEDIA_TAGS = {'#EXTINF', '#EXT-X-TARGETDURATION', '#EXT-X-MEDIA-SEQUENCE', '#EXT-X-ENDLIST',
               '#EXT-X-PLAYLIST-TYPE', '#EXT-X-KEY', '#EXT-X-MAP', '#EXT-X-BYTERANGE',
               '#EXT-X-DISCONTINUITY'} | _UNSUPPORTED_TAGS.keys()
_MP4_BOX_TYPES = {b'ftyp', b'moov', b'styp', b'sidx', b'moof', b'mdat', b'free', b'skip', b'emsg', b'prft'}


@dataclass(frozen=True)
class HlsVariant:
    url: str
    bandwidth: int
    resolution: str = ''
    label: str = ''


@dataclass(frozen=True)
class _SegmentSpec:
    url: str
    byte_range: tuple[int, int] | None = None
    is_init: bool = False


class _UnsupportedPlaylist(ValueError):
    pass


def _http_url(url: str) -> str:
    if (not url or len(url) > 16_384 or '\\' in url or '{$' in url
            or any(ord(char) <= 32 or ord(char) == 127 for char in url)):
        raise ValueError('The HLS URL contains invalid characters or is too long.')
    parsed = urlsplit(url)
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
        raise ValueError('HLS requires HTTP or HTTPS URLs.')
    if parsed.username is not None or parsed.password is not None:
        raise ValueError('HLS URLs cannot include credentials.')
    if parsed.port == 0:
        raise ValueError('The HLS URL contains an invalid port.')
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ''))


def _resource(base: str, reference: str) -> str:
    if any(ord(char) <= 32 or ord(char) == 127 for char in reference):
        raise ValueError('The HLS playlist contains an invalid resource URL.')
    return _http_url(urljoin(base, reference))


class _HlsRedirects(_Redirects):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        request = super().redirect_request(req, fp, code, msg, headers, _http_url(newurl))
        if request is not None:
            request.remove_header('Proxy-authorization')
        return request


class _Http:
    def __init__(self, url: str, options: DownloadOptions, stop: Event):
        handlers = build_proxy_handlers(options.proxy, options.proxy_bypass)
        handlers.append(_HlsRedirects())
        self.opener = build_opener(*handlers)
        self.auth_origin = _origin(url)
        self.options = options
        self.limiter = _Limiter(options.limit_kib, stop, options.shared_bandwidth)
        self.stop = stop
        self._local = threading.local()
        self._connections_lock = threading.Lock()
        self._connections: set[http.client.HTTPConnection] = set()

    def close_all(self) -> None:
        with self._connections_lock:
            conns, self._connections = self._connections, set()
        for conn in conns:
            sock = getattr(conn, 'sock', None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            try:
                conn.close()
            except Exception:
                pass

    def _close_thread_conn(self) -> None:
        conn = getattr(self._local, 'conn', None)
        self._local.conn = None
        self._local.key = None
        if conn is not None:
            with self._connections_lock:
                self._connections.discard(conn)
            try:
                conn.close()
            except Exception:
                pass

    def _open_keepalive(self, url: str, request_options: DownloadOptions, extra_headers: dict | None,
                       abort: Event | None):
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        if (scheme not in {'http', 'https'} or not parsed.hostname
                or should_use_proxy(parsed.hostname, request_options.proxy, request_options.proxy_bypass)):
            return None
        port = parsed.port or (443 if scheme == 'https' else 80)
        key = (scheme, parsed.hostname.lower(), port)
        path = urlunsplit(('', '', parsed.path or '/', parsed.query, ''))
        req = _request(url, request_options, extra_headers)
        headers = dict(req.header_items())
        headers['Connection'] = 'keep-alive'
        for attempt in range(2):
            _stop_check(self.stop, abort)
            reused = getattr(self._local, 'conn', None) is not None and getattr(self._local, 'key', None) == key
            if not reused:
                self._close_thread_conn()
                cls = TunedHTTPSConnection if scheme == 'https' else TunedHTTPConnection
                conn = cls(parsed.hostname, port, timeout=_TIMEOUT)
                self._local.conn = conn
                self._local.key = key
                with self._connections_lock:
                    self._connections.add(conn)
            else:
                conn = self._local.conn
            try:
                conn.request('GET', path, headers=headers)
                resp = conn.getresponse()
            except (http.client.RemoteDisconnected, http.client.BadStatusLine,
                    BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self._close_thread_conn()
                if reused and attempt == 0:
                    continue
                raise
            if resp.status in {301, 302, 303, 307, 308}:
                resp.close()
                self._close_thread_conn()
                return None
            if resp.status >= 400:
                status, reason, hdrs = resp.status, resp.reason, resp.headers
                try:
                    resp.read(65536)
                except Exception:
                    pass
                resp.close()
                self._close_thread_conn()
                raise HTTPError(url, status, reason, hdrs, None)
            return resp, url
        return None

    def _blocks(self, response, maximum: int, abort: Event | None = None, byte_range=None):
        expected = _length(response.headers)
        content_range = response.headers.get('Content-Range')
        if byte_range is None:
            if content_range is not None:
                raise ValueError('The server returned an unexpected partial HLS resource.')
        else:
            match = _CONTENT_RANGE.fullmatch(content_range or '')
            first, last = byte_range
            if (not match or tuple(map(int, match.groups()[:2])) != byte_range
                    or int(match[3]) <= last or expected not in (None, last - first + 1)):
                raise ValueError('The server returned the wrong HLS byte range.')
            expected = last - first + 1
        if expected is not None and expected > maximum:
            raise ValueError('An HLS resource exceeds the download size limit.')
        received = 0
        receiver = _ReceiveBuffer()
        while True:
            if expected is not None and received == expected:
                break
            _stop_check(self.stop, abort)
            to_read = min(_read_chunk_size(self.limiter), maximum - received + 1)
            if expected is not None:
                to_read = min(to_read, expected - received)
            block = receiver.read(response, to_read)
            if not block:
                break
            received += len(block)
            if received > maximum:
                raise ValueError('An HLS resource exceeds the download size limit.')
            self.limiter.take(len(block), abort)
            yield block
        if expected is not None and received != expected:
            raise EOFError('The server sent an incomplete HLS resource.')

    def get(self, url: str, parent: str, maximum: int, consume,
            *, byte_range: tuple[int, int] | None = None, abort: Event | None = None):
        authenticated = _origin(url) == _origin(parent) == self.auth_origin
        if authenticated:
            request_options = DownloadOptions(
                proxy=self.options.proxy, proxy_bypass=self.options.proxy_bypass,
                username=self.options.username, password=self.options.password,
                referer=self.options.referer, user_agent=self.options.user_agent,
                cookies=self.options.cookies, allow_gzip=False,
            )
        else:
            request_options = DownloadOptions(
                proxy=self.options.proxy, proxy_bypass=self.options.proxy_bypass,
                user_agent=self.options.user_agent,
                allow_gzip=False,
            )
        extra = {'Range': f'bytes={byte_range[0]}-{byte_range[1]}'} if byte_range is not None else None
        expected_status = 206 if byte_range is not None else 200
        for attempt in range(self.options.retries + 1):
            _stop_check(self.stop, abort)
            try:
                ka = self._open_keepalive(url, request_options, extra, abort)
                if ka is not None:
                    response, final_url = ka
                    reusable = False
                    try:
                        if response.status != expected_status:
                            if byte_range is not None and response.status == 200:
                                raise ValueError('The server ignored an HLS byte-range request.')
                            raise ValueError('The server did not return a complete HLS resource.')
                        _encoding(response.headers)
                        result = consume(self._blocks(response, maximum, abort, byte_range))
                        reusable = response.isclosed() and not response.will_close
                        return result, final_url
                    finally:
                        response.close()
                        if not reusable:
                            self._close_thread_conn()
                request = _request(url, request_options, extra)
                with self.opener.open(request, timeout=_TIMEOUT) as response:
                    if response.status != expected_status or (byte_range is None and response.headers.get('Content-Range') is not None):
                        raise ValueError('The server did not return a complete HLS resource.')
                    _encoding(response.headers)
                    final_url = _http_url(response.geturl())
                    return consume(self._blocks(response, maximum, abort, byte_range)), final_url
            except Exception as error:
                self._close_thread_conn()
                if isinstance(error, HTTPError):
                    error.close()
                _stop_check(self.stop, abort)
                if attempt == self.options.retries or not _retryable(error):
                    raise
                _retry_delay(attempt, self.stop, abort)


def _attributes(value: str) -> dict[str, str]:
    result = {}
    position = 0
    while position < len(value):
        match = _ATTRIBUTE.match(value, position)
        if not match or match[1] in result or (match[3] and match.end() == len(value)):
            raise ValueError('The HLS playlist contains invalid attributes.')
        raw_val = match[2]
        result[match[1]] = raw_val[1:-1] if raw_val.startswith('"') and raw_val.endswith('"') else raw_val
        position = match.end()
    return result


def _parse_byterange(value: str, last_end_by_uri: dict[str, int], next_uri_hint: str | None = None) -> tuple[int, int]:
    match = _BYTERANGE.fullmatch(value.strip())
    if not match:
        raise ValueError('Invalid HLS byte range.')
    length = int(match[1])
    if length <= 0:
        raise ValueError('Invalid HLS byte range length.')
    if match[2] is not None:
        start = int(match[2])
    else:
        start = last_end_by_uri.get(next_uri_hint or '', 0)
    return start, start + length - 1


def _playlist(http: _Http, url: str, parent: str):
    body, base = http.get(url, parent, _MAX_PLAYLIST, b''.join)
    try:
        source = body.decode('utf-8-sig')
    except UnicodeDecodeError as error:
        raise ValueError('The HLS playlist is not valid UTF-8.') from error
    lines = [line.removesuffix('\r') for line in source.split('\n')]
    if not lines or lines[0] != '#EXTM3U':
        raise ValueError('The URL did not return an HLS playlist.')
    if any(ord(char) < 32 or 127 <= ord(char) <= 159 for line in lines for char in line):
        raise ValueError('The HLS playlist contains control characters.')
    return lines[1:], base


def _entries(lines: list[str], base: str):
    master = any(line.partition(':')[0] in _MASTER_TAGS for line in lines)
    entries = []
    waiting = None
    pending_range: str | None = None
    last_end_by_uri: dict[str, int] = {}
    current_map: _SegmentSpec | None = None
    ended = False
    for line in lines:
        if not line:
            continue
        if not line.startswith('#'):
            if waiting is None:
                raise ValueError('An HLS resource URL is missing its playlist tag.')
            target_url = _resource(base, line)
            if master:
                entries.append((waiting, target_url))
            else:
                byte_range = None
                if pending_range is not None:
                    byte_range = _parse_byterange(pending_range, last_end_by_uri, target_url)
                    last_end_by_uri[target_url] = byte_range[1] + 1
                    pending_range = None
                entries.append((waiting, _SegmentSpec(target_url, byte_range=byte_range)))
            if len(entries) > (_MAX_VARIANTS if master else _MAX_SEGMENTS):
                raise ValueError('The HLS playlist contains too many resources.')
            waiting = None
            continue
        tag, _, value = line.partition(':')
        if (tag == '#EXT-X-SESSION-KEY'
                or (tag == '#EXT-X-KEY' and _attributes(value) != {'METHOD': 'NONE'})):
            raise _UnsupportedPlaylist('Encrypted HLS playlists are unsupported.')
        if master and tag in _MEDIA_TAGS:
            raise ValueError('The HLS playlist mixes variants and media segments.')
        if tag in _UNSUPPORTED_TAGS:
            raise _UnsupportedPlaylist(f'{_UNSUPPORTED_TAGS[tag]} are unsupported.')
        if line == '#EXT-X-ENDLIST':
            ended = True
            continue
        if tag == '#EXT-X-DISCONTINUITY':
            continue
        if tag == '#EXT-X-MAP':
            attrs = _attributes(value)
            map_uri = attrs.get('URI')
            if not map_uri:
                raise ValueError('An HLS initialization map is missing its URI.')
            map_url = _resource(base, map_uri)
            map_range = None
            if 'BYTERANGE' in attrs:
                map_range = _parse_byterange(attrs['BYTERANGE'], {}, map_url)
            spec = _SegmentSpec(map_url, byte_range=map_range, is_init=True)
            if spec != current_map:
                current_map = spec
                entries.append((0, spec))
            continue
        if tag == '#EXT-X-BYTERANGE':
            if waiting is None:
                raise ValueError('An HLS byte-range tag appeared before EXTINF.')
            pending_range = value
            continue
        if tag not in {'#EXT-X-STREAM-INF', '#EXTINF'}:
            continue
        if waiting is not None:
            raise ValueError('An HLS playlist tag is missing its resource URL.')
        if master:
            attributes = _attributes(value)
            bandwidth = attributes.get('BANDWIDTH', '')
            if (len(bandwidth) > 20 or not bandwidth.isascii() or not bandwidth.isdigit()
                    or not 0 < int(bandwidth) < 2**64):
                raise ValueError('An HLS variant has an invalid bandwidth.')
            waiting = 0 if {'AUDIO', 'VIDEO'} & attributes.keys() else int(bandwidth)
        else:
            duration, separator, _ = value.partition(',')
            if not separator or not _DURATION.fullmatch(duration) or not any(c in '123456789' for c in duration):
                raise ValueError('An HLS segment has an invalid duration.')
            waiting = 0
    if waiting is not None or pending_range is not None:
        raise ValueError('An HLS playlist tag is missing its resource URL.')
    if not master and not ended:
        raise _UnsupportedPlaylist('HLS requires a finished playlist with EXT-X-ENDLIST.')
    if not entries and not master:
        raise ValueError('The HLS playlist contains no segments.')
    return master, entries


def _segments(http: _Http, url: str) -> tuple[list[_SegmentSpec], str, bool]:
    lines, base = _playlist(http, url, url)
    master, entries = _entries(lines, base)
    if not master:
        specs = [seg for _, seg in entries]
        has_map = any(seg.is_init for seg in specs)
        return specs, base, has_map
    unsupported = None
    for bandwidth, variant in sorted(entries, key=lambda entry: entry[0], reverse=True):
        if bandwidth == 0:
            continue
        lines, variant_base = _playlist(http, variant, base)
        try:
            nested, segments = _entries(lines, variant_base)
            if nested:
                raise _UnsupportedPlaylist('Nested HLS variant playlists are unsupported.')
            specs = [seg for _, seg in segments]
            has_map = any(seg.is_init for seg in specs)
            if has_map:
                # Verify the first init map is reachable before committing to an fMP4 variant.
                init_spec = next(seg for seg in specs if seg.is_init)
                try:
                    http.get(init_spec.url, variant_base, 1024 * 1024,
                             lambda blocks: b''.join(blocks), byte_range=init_spec.byte_range)
                except HTTPError as err:
                    if err.code in {403, 404, 410}:
                        unsupported = _UnsupportedPlaylist('fMP4 initialization segment is unavailable.')
                        continue
                    raise
        except _UnsupportedPlaylist as error:
            unsupported = error
            continue
        return specs, variant_base, has_map
    if unsupported is not None:
        raise unsupported
    raise ValueError('The HLS master playlist has no self-contained variants.')


def _resolution_height(resolution: str) -> int:
    width, sep, height = resolution.partition('x')
    if sep and width.isdigit() and height.isdigit():
        return int(height)
    return 0


def _format_variant_label(bandwidth: int, resolution: str, index: int) -> str:
    height = _resolution_height(resolution)
    kbps = max(1, round(bandwidth / 1000)) if bandwidth > 0 else 0
    quality = f'{height}p' if height > 0 else (resolution or f'Stream {index + 1}')
    return f'{quality} ({kbps} kbps)' if kbps else quality


def probe_hls_variants(url: str, options: DownloadOptions | None = None,
                       stop: Event | None = None) -> list[HlsVariant]:
    """Return available quality variants for an unencrypted HLS playlist, highest first."""
    clean = _http_url(url)
    opts = options or DownloadOptions()
    ev = stop or Event()
    http = _Http(clean, opts, ev)
    try:
        lines, base = _playlist(http, clean, clean)
        master = any(line.partition(':')[0] in _MASTER_TAGS for line in lines)
        if not master:
            _entries(lines, base)
            return [HlsVariant(url=base, bandwidth=0, resolution='', label='Single HLS stream')]

        variants: list[HlsVariant] = []
        seen_urls: set[str] = set()
        waiting: dict[str, str] | None = None
        for line in lines:
            if not line:
                continue
            if not line.startswith('#'):
                if waiting is None:
                    raise ValueError('An HLS resource URL is missing its playlist tag.')
                variant_url = _resource(base, line)
                bandwidth = int(waiting['BANDWIDTH'])
                is_split = bool({'AUDIO', 'VIDEO'} & waiting.keys())
                if not is_split and bandwidth > 0 and variant_url not in seen_urls and len(variants) < _MAX_VARIANTS:
                    seen_urls.add(variant_url)
                    res = waiting.get('RESOLUTION', '').strip('"')
                    variants.append(HlsVariant(url=variant_url, bandwidth=bandwidth, resolution=res))
                waiting = None
                continue
            tag, _, value = line.partition(':')
            if (tag == '#EXT-X-SESSION-KEY'
                    or (tag == '#EXT-X-KEY' and _attributes(value) != {'METHOD': 'NONE'})):
                raise _UnsupportedPlaylist('Encrypted HLS playlists are unsupported.')
            if tag in _MEDIA_TAGS:
                raise ValueError('The HLS playlist mixes variants and media segments.')
            if tag in _UNSUPPORTED_TAGS:
                raise _UnsupportedPlaylist(f'{_UNSUPPORTED_TAGS[tag]} are unsupported.')
            if tag == '#EXT-X-STREAM-INF':
                if waiting is not None:
                    raise ValueError('An HLS playlist tag is missing its resource URL.')
                attributes = _attributes(value)
                bw = attributes.get('BANDWIDTH', '')
                if (len(bw) > 20 or not bw.isascii() or not bw.isdigit()
                        or not 0 < int(bw) < 2**64):
                    raise ValueError('An HLS variant has an invalid bandwidth.')
                waiting = attributes
        if waiting is not None:
            raise ValueError('An HLS playlist tag is missing its resource URL.')
        variants.sort(key=lambda item: (_resolution_height(item.resolution), item.bandwidth), reverse=True)
        return [
            HlsVariant(
                url=item.url,
                bandwidth=item.bandwidth,
                resolution=item.resolution,
                label=_format_variant_label(item.bandwidth, item.resolution, idx),
            )
            for idx, item in enumerate(variants)
        ]
    finally:
        http.close_all()


def _validate_fmp4_prefix(header: bytes) -> None:
    if len(header) < 8 or header[4:8] not in _MP4_BOX_TYPES:
        raise ValueError('An HLS segment is not valid fragmented MP4 media.')


def _download_segment(http: _Http, spec: _SegmentSpec, base: str, part: Path,
                      has_map: bool, abort: Event, on_bytes: Callable[[int], None]) -> tuple[int, str]:
    tmp = part.with_suffix('.tmp')
    tmp.unlink(missing_ok=True)
    reported = 0
    try:
        def consume(blocks):
            # Retried requests rewrite this segment from byte zero. Count each
            # position once, even if the previous response ended partway.
            def report_progress():
                nonlocal reported
                if written > reported:
                    on_bytes(written - reported)
                    reported = written

            digest = hashlib.sha256()
            pending = b''
            written = 0
            checked_mp4 = False
            with tmp.open('wb', buffering=256 * 1024) as out:
                if has_map:
                    for block in blocks:
                        if not checked_mp4:
                            pending += bytes(block)
                            if len(pending) >= 8:
                                _validate_fmp4_prefix(pending[:8])
                                checked_mp4 = True
                                out.write(pending)
                                digest.update(pending)
                                written += len(pending)
                                report_progress()
                                pending = b''
                        else:
                            out.write(block)
                            digest.update(block)
                            written += len(block)
                            report_progress()
                    if pending:
                        _validate_fmp4_prefix(pending)
                        out.write(pending)
                        digest.update(pending)
                        written += len(pending)
                        report_progress()
                    if not written:
                        raise ValueError('An HLS fMP4 segment was empty.')
                else:
                    for block in blocks:
                        # Most reads end on complete packets. Keep the receive
                        # view in that common case instead of copying the block.
                        data = pending + bytes(block) if pending else block
                        end = len(data) // _PACKET * _PACKET
                        pending = bytes(data[end:])
                        sync = data[:end:_PACKET]
                        if bytes(sync).count(0x47) != len(sync):
                            raise ValueError('An HLS segment is not MPEG-TS media.')
                        if max(data[3:end:_PACKET], default=0) >= 0x40:
                            raise ValueError('An HLS segment contains scrambled MPEG-TS packets.')
                        if end:
                            out.write(memoryview(data)[:end])
                            digest.update(memoryview(data)[:end])
                            written += end
                            report_progress()
                    if pending or not written:
                        raise ValueError('An HLS segment does not contain complete MPEG-TS packets.')
                out.flush()
            return written, digest.hexdigest()

        (written, sha), _ = http.get(spec.url, base, _MAX_SEGMENT, consume,
                                     byte_range=spec.byte_range, abort=abort)
        os.replace(tmp, part)
        return written, sha
    finally:
        tmp.unlink(missing_ok=True)


def _load_hls_resume(work: Path, identity: str, count: int) -> dict[int, tuple[int, str]]:
    state_file = work / 'hls-state.json'
    if not state_file.exists():
        return {}
    try:
        _work_entries(work)
        data = json.loads(state_file.read_text(encoding='utf-8'))
        if data.get('format') != 'wayline-hls-v1' or data.get('identity') != identity or data.get('count') != count:
            return {}
        done_raw = data.get('done', {})
        verified: dict[int, tuple[int, str]] = {}
        for key, entry in done_raw.items():
            idx = int(key)
            if not 0 <= idx < count or not isinstance(entry, dict):
                continue
            part = work / f'seg-{idx:05d}.bin'
            _check_file(part)
            size, sha = entry.get('size'), entry.get('sha256')
            if type(size) is int and size > 0 and isinstance(sha, str) and part.exists() and part.stat().st_size == size:
                digest = hashlib.sha256()
                with part.open('rb') as stream:
                    for block in iter(lambda: stream.read(1024 * 1024), b''):
                        digest.update(block)
                if digest.hexdigest() == sha:
                    verified[idx] = (size, sha)
        return verified
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def _save_hls_state(work: Path, identity: str, count: int, done_map: dict[int, tuple[int, str]]) -> None:
    tmp = work / 'hls-state.tmp'
    _check_file(tmp)
    _check_file(work / 'hls-state.json')
    payload = {
        'format': 'wayline-hls-v1',
        'identity': identity,
        'count': count,
        'done': {str(idx): {'size': size, 'sha256': sha} for idx, (size, sha) in done_map.items()},
    }
    with tmp.open('w', encoding='utf-8') as stream:
        json.dump(payload, stream, separators=(',', ':'))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, work / 'hls-state.json')


def run_hls(url: str, target: str | Path, options: DownloadOptions,
            stop: Event, progress: Callable[[int, int | None], None]) -> Path:
    """Fetch one MPEG-TS or fMP4 HLS rendition in parallel with pause/resume support."""
    if not isinstance(url, str):
        raise ValueError('Enter an HLS playlist URL.')
    url = _http_url(url.strip())
    if not 1 <= options.connections <= 32 or not 0 <= options.retries <= 10 or options.limit_kib < 0:
        raise ValueError('Use 1–32 connections, 0–10 retries, and a nonnegative speed limit.')
    target = Path(target).absolute()
    if target.exists() or target.is_symlink() or target.is_junction():
        if options.auto_rename_on_collision and not _work_dir(target, options.partial_folder).exists():
            target = _unique_target_path(target)
        else:
            raise FileExistsError('The download destination already exists.')
    from windows_files import has_link_component, mark_download
    if has_link_component(target.parent):
        raise ValueError('The download destination folder cannot contain a symbolic link or junction.')
    _stop_check(stop)
    http = _Http(url, options, stop)
    try:
        reporter = _Progress(0, None, progress)
        segments, base, has_map = _segments(http, url)
        target.parent.mkdir(parents=True, exist_ok=True)
        work = _work_dir(target, options.partial_folder)
        if options.partial_folder:
            if has_link_component(work.parent):
                raise ValueError('The temporary parts folder cannot contain a symbolic link or junction.')
            work.parent.mkdir(parents=True, exist_ok=True)
        identity = _digest(json.dumps([url, [(s.url, s.byte_range) for s in segments]], separators=(',', ':')))
        if work.exists():
            done_map = _load_hls_resume(work, identity, len(segments))
            if not done_map:
                _clear_work(work)
                work.mkdir(parents=False, exist_ok=False)
        else:
            work.mkdir(parents=False, exist_ok=False)
            done_map = {}

        done_bytes = sum(sz for sz, _ in done_map.values())
        if done_bytes:
            est_total = int(done_bytes / len(done_map) * len(segments)) if len(done_map) < len(segments) else done_bytes
            reporter.total = est_total
            reporter.reset(done_bytes)

        pending_indices = [idx for idx in range(len(segments)) if idx not in done_map]
        state_lock = threading.Lock()
        last_state_save = time.monotonic()
        last_seg_emit = 0.0
        abort = Event()
        completed_flags = [idx in done_map for idx in range(len(segments))]

        def compute_buckets() -> list[int]:
            total_segs = len(segments)
            buckets = [0] * 8
            for b in range(8):
                lo = int(b * total_segs / 8)
                hi = int((b + 1) * total_segs / 8)
                if hi <= lo:
                    buckets[b] = 100 if completed_flags[min(lo, total_segs - 1)] else 0
                else:
                    buckets[b] = round(sum(1 for i in range(lo, hi) if completed_flags[i]) / (hi - lo) * 100)
            return buckets

        if options.on_segments is not None and done_map:
            options.on_segments(compute_buckets())

        def run_segment(idx: int) -> None:
            nonlocal last_state_save, last_seg_emit, done_bytes
            _stop_check(stop, abort)
            part = work / f'seg-{idx:05d}.bin'

            def on_bytes(count: int) -> None:
                with reporter.lock:
                    reporter.done += count
                    if reporter.total is not None and reporter.done > reporter.total:
                        reporter.total = reporter.done
                    reporter.callback(reporter.done, reporter.total)

            size, sha = _download_segment(http, segments[idx], base, part, has_map, abort, on_bytes)
            with state_lock:
                done_map[idx] = (size, sha)
                completed_flags[idx] = True
                done_bytes += size
                if done_bytes > _MAX_OUTPUT:
                    raise ValueError('The HLS download exceeded the output size limit.')
                if len(done_map) == len(segments):
                    est = done_bytes
                else:
                    est = max(reporter.done, int(done_bytes / len(done_map) * len(segments)))
                with reporter.lock:
                    reporter.total = est
                    reporter.callback(reporter.done, reporter.total)
                now = time.monotonic()
                if now - last_state_save >= 2.0:
                    _save_hls_state(work, identity, len(segments), done_map)
                    last_state_save = now
                if options.on_segments is not None and now - last_seg_emit >= 0.10:
                    last_seg_emit = now
                    options.on_segments(compute_buckets())

        workers = min(max(1, options.connections), 16, max(1, len(pending_indices)))
        pending = iter(pending_indices)

        def run_worker():
            while not abort.is_set():
                with state_lock:
                    idx = next(pending, None)
                if idx is None:
                    return
                try:
                    run_segment(idx)
                except Exception:
                    abort.set()
                    raise

        errors: list[Exception] = []
        try:
            if pending_indices:
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix='veloget-hls') as pool:
                    futures = [pool.submit(run_worker) for _ in range(workers)]
                    for future in concurrent.futures.as_completed(futures):
                        try:
                            future.result()
                        except _Aborted:
                            pass
                        except Exception as exc:
                            errors.append(exc)
                            abort.set()
            _stop_check(stop)
            if errors:
                raise errors[0]
        except DownloadPaused:
            _save_hls_state(work, identity, len(segments), done_map)
            raise
        except Exception as exc:
            if done_map and _retryable(exc):
                try:
                    _save_hls_state(work, identity, len(segments), done_map)
                except Exception:
                    pass
            else:
                _clear_work(work)
            raise

        _stop_check(stop)
        if options.on_segments is not None:
            options.on_segments([100] * 8)

        staging = work if work.parent == target.parent else _assembly_dir(target)
        if staging != work:
            staging.mkdir(exist_ok=True)
            if any(entry.name != 'complete.tmp' for entry in _work_entries(staging)):
                raise ValueError('The destination staging directory contains unrelated files.')
        temporary = staging / 'complete.tmp'
        _check_file(temporary)
        total_size = 0
        try:
            with temporary.open('wb', buffering=_PUBLISH_CHUNK) as output:
                for idx in range(len(segments)):
                    part = work / f'seg-{idx:05d}.bin'
                    _check_file(part)
                    with part.open('rb', buffering=_PUBLISH_CHUNK) as stream:
                        for block in iter(lambda: stream.read(_PUBLISH_CHUNK), b''):
                            _stop_check(stop)
                            output.write(block)
                            total_size += len(block)
                            if total_size > _MAX_OUTPUT:
                                raise ValueError('The HLS download exceeded the output size limit.')
                output.flush()
                os.fsync(output.fileno())
            _stop_check(stop)
            mark_download(temporary, host_url=url, referrer_url=options.referer)
            if options.before_publish:
                options.before_publish(temporary)
                _stop_check(stop)
            published = _publish_staged_file(temporary, target, auto_rename=options.auto_rename_on_collision)
        except DownloadPaused:
            temporary.unlink(missing_ok=True)
            _save_hls_state(work, identity, len(segments), done_map)
            raise
        except Exception:
            temporary.unlink(missing_ok=True)
            _clear_work(work)
            if staging != work:
                try:
                    staging.rmdir()
                except OSError:
                    pass
            raise
        _clear_work(work)
        if staging != work:
            staging.rmdir()
        reporter.finish(total_size)
        return published
    finally:
        http.close_all()
        http.limiter.flush()
