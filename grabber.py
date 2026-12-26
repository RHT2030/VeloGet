"""Save a bounded, read-only snapshot of a public website."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from html import escape
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPException
import ipaddress
from pathlib import Path
import posixpath
from queue import Empty, SimpleQueue
import re
import socket
import ssl
from tempfile import TemporaryDirectory
from threading import Event, Thread, Timer
from time import monotonic
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from uuid import uuid4

import tinycss2
from tinycss2.serializer import serialize_string_value

from grabber_cache import CACHE_NAME, GrabCache, GrabResponse, validator
from grabber_rules import GrabRules
from sources import _origin, _url


MAX_DEPTH = 3
_HTML_TYPES = {'text/html', 'application/xhtml+xml'}
_ASSET_EXTENSIONS = {
    'text/css': 'css',
    'image/jpeg': 'jpg', 'image/png': 'png', 'image/gif': 'gif',
    'image/webp': 'webp', 'image/avif': 'avif', 'image/bmp': 'bmp',
    'image/x-icon': 'ico', 'image/vnd.microsoft.icon': 'ico',
    'font/woff': 'woff', 'font/woff2': 'woff2',
    'application/font-woff': 'woff', 'application/font-woff2': 'woff2',
}
_CONTENT_POLICY = (
    "default-src 'none'; style-src file: 'unsafe-inline'; img-src file:; font-src file:; "
    "base-uri 'none'; form-action 'none'; object-src 'none'"
)
_BLOCKED_TAGS = set('script iframe object embed form template svg math title noscript textarea'.split())
_VOID_TAGS = set('area base br col embed hr img input link meta param source track wbr'.split())
_SAFE_TAGS = set(
    'a abbr address article aside b bdi bdo blockquote br caption cite code col colgroup dd del '
    'details dfn div dl dt em figcaption figure footer h1 h2 h3 h4 h5 h6 header hr i img ins kbd '
    'li main mark nav ol p picture pre q rp rt ruby s samp section small span strong sub summary '
    'sup table tbody td tfoot th thead time tr u ul var wbr'.split()
)
_TEXT_ATTRIBUTES = set(
    'alt aria-label class colspan datetime dir height id lang open reversed role rowspan scope '
    'span start title width'.split()
)
_CSS_RULES = set(
    'import media supports layer container scope font-face keyframes -webkit-keyframes '
    'page counter-style starting-style'.split()
)
_CSS_IMAGE_FUNCTIONS = {'image', 'image-set', '-webkit-image-set', 'src'}


@dataclass(frozen=True)
class GrabLimits:
    pages: int = 24
    assets: int = 120
    page_bytes: int = 2 * 1024 * 1024
    asset_bytes: int = 4 * 1024 * 1024
    download_bytes: int = 32 * 1024 * 1024
    output_bytes: int = 48 * 1024 * 1024
    seconds: float = 60
    request_seconds: float = 8
    files: int = 250


@dataclass(frozen=True)
class GrabProgress:
    pages: int
    assets: int
    skipped: int
    url: str


@dataclass(frozen=True)
class GrabResult:
    directory: Path
    index: Path
    pages: int
    assets: int
    skipped: int
    limited: bool
    bytes_written: int
    files: tuple[str, ...] = ()
    files_limited: bool = False


class GrabCancelled(Exception):
    """The current snapshot was cancelled before publication."""


class _LimitReached(Exception):
    pass


class _UnavailableResource(ValueError):
    """A missing, unsupported, or out-of-scope part of a site."""


def _site_url(value, base=''):
    candidate = _url(value, base)
    if not candidate:
        return None
    try:
        parts = urlsplit(candidate)
        raw_host = parts.hostname
        if ':' in raw_host:
            if '%' in raw_host:
                return None
            host = f'[{ipaddress.IPv6Address(raw_host)}]'
        else:
            host = raw_host.rstrip('.').encode('idna').decode('ascii').lower()
            if not re.fullmatch(r'[a-z0-9.-]+', host):
                return None
        port = parts.port
        default_port = 443 if parts.scheme == 'https' else 80
        netloc = f'{host}:{port}' if port and port != default_port else host
        safe = "/!$&'()*+,-.:;=@_~%"
        return urlunsplit((parts.scheme, netloc, quote(parts.path, safe=safe),
                           quote(parts.query, safe=safe + '?'), ''))
    except (ValueError, UnicodeError):
        return None


def validate_site_url(value: str) -> str:
    url = _site_url(value)
    if not url:
        raise ValueError('Enter a public HTTP(S) URL without embedded credentials.')
    return url


def _check_cancel(cancel):
    if cancel.is_set():
        raise GrabCancelled()


def _is_public_address(value):
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address.sixtofour or address.teredo or address in ipaddress.ip_network('64:ff9b::/96'):
            return False
    return address.is_global and not address.is_multicast and not address.is_reserved


def _resolve_public(origin, deadline, cancel):
    _, host, port = origin
    resolved = SimpleQueue()

    def lookup():
        try:
            resolved.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP))
        except OSError as error:
            resolved.put(error)

    Thread(target=lookup, name='wayline-grabber-dns', daemon=True).start()
    while monotonic() < deadline:
        _check_cancel(cancel)
        try:
            answers = resolved.get(timeout=min(0.1, max(0, deadline - monotonic())))
            break
        except Empty:
            continue
    else:
        raise ValueError('The site address could not be resolved in time.')
    if isinstance(answers, OSError) or not answers:
        raise ValueError('The site address could not be resolved.')
    if any(not _is_public_address(answer[4][0]) for answer in answers):
        raise ValueError('Site Grabber requires a public internet address.')
    endpoints = {(answer[0], answer[4]): None for answer in answers}
    return sorted(endpoints, key=lambda endpoint: endpoint[0] != socket.AF_INET)


class _PinnedConnection(HTTPConnection):
    def __init__(self, origin, endpoints, context, deadline):
        scheme, host, port = origin
        super().__init__(host, port)
        self.scheme = scheme
        self.endpoints = endpoints
        self.context = context
        self.deadline = deadline
        self.active_socket = None

    def connect(self):
        for family, address in self.endpoints:
            timeout = min(4, self.deadline - monotonic())
            if timeout <= 0:
                break
            raw = socket.socket(family, socket.SOCK_STREAM)
            self.active_socket = raw
            raw.settimeout(timeout)
            try:
                raw.connect(address)
            except OSError:
                raw.close()
                continue
            try:
                if self.scheme == 'https':
                    self.active_socket = self.context.wrap_socket(
                        raw, server_hostname=self.host, do_handshake_on_connect=False,
                    )
                    self.active_socket.do_handshake()
                self.sock = self.active_socket
                return
            except OSError:
                self.active_socket.close()
                raise
        raise OSError('Could not connect to the site.')

    def interrupt(self):
        if self.active_socket:
            try:
                self.active_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class _Fetcher:
    def __init__(self, start, limits, cancel, rules, cache):
        self.start = start
        self.origin = _origin(start)
        self.limits = limits
        self.cancel = cancel
        self.rules = rules
        self.cache = cache
        self.deadline = monotonic() + limits.seconds
        self.endpoints = _resolve_public(self.origin, min(self.deadline, monotonic() + 8), cancel)
        self.context = ssl.create_default_context() if self.origin[0] == 'https' else None
        self.bytes_read = 0
        self.bytes_kept = 0
        self.requests = 0

    def request(self, url, *, page, known):
        kinds = _HTML_TYPES if page else _ASSET_EXTENSIONS
        limit = self.limits.page_bytes if page else self.limits.asset_bytes
        for _ in range(6):
            _check_cancel(self.cancel)
            if _origin(url) != self.origin:
                raise _UnavailableResource('The site redirected to a different origin.')
            if not self.rules.allows(url, self.start, page=page, seed=page and url == self.start):
                raise _UnavailableResource('The site redirected outside the capture filters or folder.')
            if url in known:
                return url, None
            if (monotonic() >= self.deadline or self.bytes_read >= self.limits.download_bytes
                    or self.bytes_kept >= self.limits.download_bytes
                    or self.requests >= self.limits.pages + self.limits.assets + 12):
                raise _LimitReached()
            self.requests += 1
            deadline = min(self.deadline, monotonic() + self.limits.request_seconds)
            connection = _PinnedConnection(self.origin, self.endpoints, self.context, deadline)
            timer = Timer(max(0, deadline - monotonic()), connection.interrupt)
            timer.daemon = True
            timer.start()
            try:
                parts = urlsplit(url)
                target = parts.path + ('?' + parts.query if parts.query else '')
                allowed = min(limit, self.limits.download_bytes - self.bytes_read,
                              self.limits.download_bytes - self.bytes_kept)
                cached = self.cache.lookup(url, kinds, allowed) if self.cache else None
                headers = {
                    'Host': parts.netloc, 'User-Agent': 'Wayline-Downloads/1.0 (offline-snapshot)',
                    'Accept': 'text/html,application/xhtml+xml' if page else 'text/css,image/*,font/*',
                    'Accept-Encoding': 'identity', 'Connection': 'close',
                }
                if cached and cached.etag:
                    headers['If-None-Match'] = cached.etag
                if cached and cached.modified:
                    headers['If-Modified-Since'] = cached.modified
                connection.request('GET', target, headers=headers)
                with connection.getresponse() as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        url = _site_url(response.getheader('Location', ''), url)
                        if not url:
                            raise ValueError('The site returned an invalid redirect.')
                        continue
                    if response.status == 304 and cached:
                        self.bytes_kept += len(cached.data)
                        return url, cached
                    if response.status in {404, 410}:
                        raise _UnavailableResource(f'The server returned HTTP {response.status}.')
                    if response.status < 200 or response.status >= 300:
                        raise ValueError(f'The server returned HTTP {response.status}.')
                    kind = response.headers.get_content_type()
                    if kind not in kinds:
                        raise _UnavailableResource('The address did not return a supported HTML page or static asset.')
                    if response.getheader('Content-Encoding', 'identity').lower() not in {'', 'identity'}:
                        raise ValueError('The server returned an unsupported content encoding.')
                    if kind == 'text/css':
                        allowed = min(allowed, 512 * 1024)
                    if response.length is not None and response.length > allowed:
                        raise ValueError('The response exceeded the download size limit.')
                    data = bytearray()
                    while True:
                        _check_cancel(self.cancel)
                        if monotonic() >= self.deadline:
                            raise _LimitReached()
                        if monotonic() >= deadline:
                            raise ValueError('The server took too long to respond.')
                        chunk = response.read1(min(65_536, allowed + 1 - len(data)))
                        self.bytes_read += len(chunk)
                        data.extend(chunk)
                        if len(data) > allowed:
                            raise ValueError('The response exceeded the download size limit.')
                        if not chunk:
                            _check_cancel(self.cancel)
                            if monotonic() >= deadline:
                                if monotonic() >= self.deadline:
                                    raise _LimitReached()
                                raise ValueError('The server took too long to respond.')
                            if response.length not in (None, 0):
                                raise ValueError('The server closed the response early.')
                            self.bytes_kept += len(data)
                            return url, GrabResponse(url, kind, bytes(data), response.headers.get_content_charset(),
                                                     validator(response.getheader('ETag')),
                                                     validator(response.getheader('Last-Modified')))
            except (OSError, HTTPException) as error:
                _check_cancel(self.cancel)
                if monotonic() >= self.deadline:
                    raise _LimitReached() from error
                raise ValueError('Could not read the site. Check the URL and connection.') from error
            finally:
                timer.cancel()
                connection.close()
        raise ValueError('The site returned too many redirects.')


def _text(data, charset):
    try:
        return data.decode(charset or 'utf-8-sig', errors='replace')
    except (LookupError, UnicodeError):
        return data.decode('utf-8-sig', errors='replace')


def _css(tokens, replace, level=0, strings_are_urls=False):
    if level >= 24:
        return []
    cleaned = []
    for token in tokens:
        if token.type in {'error', 'comment'}:
            continue
        url = None
        if token.type == 'url' or (strings_are_urls and token.type == 'string'):
            url = token.value
        elif token.type == 'function' and token.lower_name == 'url':
            args = [arg for arg in token.arguments if arg.type not in {'whitespace', 'comment'}]
            url = args[0].value if len(args) == 1 and args[0].type == 'string' else ''
        if url is not None:
            local = replace(url) or 'data:,'
            value = '"' + serialize_string_value(local) + '"'
            cleaned.extend(tinycss2.parse_component_value_list(
                value if token.type == 'string' else f'url({value})',
            ))
            continue
        if token.type == 'function':
            image_function = token.lower_name in _CSS_IMAGE_FUNCTIONS
            if image_function and any(item.type == 'function' and item.lower_name in {'attr', 'env', 'var'}
                                      for item in token.arguments):
                continue
            token.arguments = _css(token.arguments, replace, level + 1, image_function)
        elif token.type in {'{} block', '[] block', '() block'}:
            token.content = _css(token.content, replace, level + 1)
        cleaned.append(token)
    return cleaned


def _stylesheet(text, replace):
    rules = []
    for rule in tinycss2.parse_stylesheet(text, skip_comments=True, skip_whitespace=True):
        if rule.type == 'at-rule':
            if rule.lower_at_keyword not in _CSS_RULES:
                continue
            if rule.lower_at_keyword == 'import':
                first = next((item for item in rule.prelude if item.type not in {'whitespace', 'comment'}), None)
                if first is None or (first.type not in {'string', 'url'} and
                                     (first.type != 'function' or first.lower_name != 'url')):
                    continue
                replacement = _css([first], replace, strings_are_urls=True)
                if 'data:,' in tinycss2.serialize(replacement):
                    continue
                location = rule.prelude.index(first)
                rule.prelude = rule.prelude[:location] + replacement + _css(rule.prelude[location + 1:], replace)
            else:
                rule.prelude = _css(rule.prelude, replace)
        elif rule.type == 'qualified-rule':
            rule.prelude = _css(rule.prelude, replace)
        else:
            continue
        if rule.content is not None:
            rule.content = _css(rule.content, replace)
        rules.append(rule)
    return tinycss2.serialize(rules)


class _Page(HTMLParser):
    def __init__(self, page_url, page_link, asset_link, write=None, file_link=None):
        super().__init__(convert_charrefs=True)
        self.base = page_url
        self.has_base = False
        self.page_link = page_link
        self.asset_link = asset_link
        self.file_link = file_link
        self.write = write
        self.blocked = []
        self.styles = None

    def handle_starttag(self, tag, attrs):
        if self.blocked:
            if tag in _BLOCKED_TAGS and tag not in _VOID_TAGS:
                self.blocked.append(tag)
            return
        if tag in _BLOCKED_TAGS:
            if tag not in _VOID_TAGS:
                self.blocked.append(tag)
            return
        attrs = dict(attrs)
        if tag == 'base' and not self.has_base and attrs.get('href'):
            self.base = _site_url(attrs['href'], self.base) or self.base
            self.has_base = True
            return
        if tag == 'style':
            self.styles = []
            return
        if tag == 'link' and 'stylesheet' in (attrs.get('rel') or '').lower().split():
            local = self.asset_link(attrs.get('href'), self.base)
            if local and self.write:
                self.write(f'<link rel="stylesheet" href="{escape(local, quote=True)}">')
            return
        if tag not in _SAFE_TAGS:
            return
        kept = {name: value[:4096] for name, value in attrs.items()
                if name in _TEXT_ATTRIBUTES and value is not None}
        if tag == 'a':
            href = attrs.get('href')
            link = None if self.file_link and self.file_link(href, self.base, 'download' in attrs) else self.page_link(href, self.base)
            if link:
                kept['href'] = link
        elif tag == 'img':
            source = attrs.get('src')
            if not source and attrs.get('srcset'):
                candidates = attrs['srcset'].split(',', 1)[0].split()
                source = candidates[0] if candidates else None
            link = self.asset_link(source, self.base)
            if link:
                kept['src'] = link
        if attrs.get('style'):
            replace = lambda value: self.asset_link(value, self.base)
            style = tinycss2.serialize(_css(tinycss2.parse_component_value_list(attrs['style']), replace))
            if style:
                kept['style'] = style
        if self.write:
            attributes = ''.join(f' {name}="{escape(value, quote=True)}"' for name, value in kept.items())
            self.write(f'<{tag}{attributes}>')

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.blocked:
            if tag == self.blocked[-1]:
                self.blocked.pop()
            return
        if tag == 'style' and self.styles is not None:
            css = _stylesheet(''.join(self.styles), lambda value: self.asset_link(value, self.base))
            self.styles = None
            if self.write:
                safe_css = re.sub(r'</style', lambda match: r'\3c ' + match[0][1:], css, flags=re.IGNORECASE)
                self.write(f'<style>{safe_css}</style>')
        elif self.write and tag in _SAFE_TAGS and tag not in _VOID_TAGS:
            self.write(f'</{tag}>')

    def handle_data(self, data):
        if self.blocked:
            return
        if self.styles is not None:
            self.styles.append(data)
        elif self.write:
            self.write(escape(data, quote=False))


@dataclass(frozen=True)
class _Capture:
    response: GrabResponse
    path: str


def _slug(value):
    return re.sub(r'[^a-zA-Z0-9_-]+', '-', value).strip('-_')[:40] or 'site'


def _path(url, kind):
    name = posixpath.splitext(unquote(urlsplit(url).path).rsplit('/', 1)[-1])[0]
    digest = sha256(url.encode('utf-8')).hexdigest()[:24]
    folder, extension = ('pages', 'html') if kind in _HTML_TYPES else ('assets', _ASSET_EXTENSIONS[kind])
    return f'{folder}/item-{_slug(name)}-{digest}.{extension}'


class _Crawl:
    def __init__(self, start, depth, limits, cancel, on_progress, rules, cache):
        self.fetcher = _Fetcher(start, limits, cancel, rules, cache)
        self.start = start
        self.rules = rules
        self.synchronize = cache is not None
        self.depth = depth
        self.limits = limits
        self.cancel = cancel
        self.on_progress = on_progress
        self.pending_pages = deque([(start, 0)])
        self.pending_assets = deque()
        self.page_urls = {start}
        self.asset_urls = set()
        self.pages = {}
        self.assets = {}
        self.skipped = 0
        self.page_captures = []
        self.asset_captures = []
        self.limited = False
        self.files = {}
        self.files_limited = False

    def _remember_file(self, url):
        if url not in self.files:
            if len(self.files) < self.limits.files:
                self.files[url] = None
            else:
                self.files_limited = True

    def linked_file(self, value, base, download):
        url = _site_url(value, base)
        if not url or not (download or self.rules.is_linked_file(url)):
            return False
        if _origin(url) == self.fetcher.origin and self.rules.allows(url, self.start, page=False):
            self._remember_file(url)
        return True

    def queue(self, value, base, *, level=None):
        url = _site_url(value, base)
        if not url or _origin(url) != self.fetcher.origin:
            return None
        if not self.rules.allows(url, self.start, page=level is not None):
            return None
        if level is not None:
            if level <= self.depth and url not in self.page_urls:
                if len(self.page_urls) < self.limits.pages:
                    self.page_urls.add(url)
                    self.pending_pages.append((url, level))
                else:
                    self.limited = True
        elif url not in self.asset_urls:
            if len(self.asset_urls) < self.limits.assets:
                self.asset_urls.add(url)
                self.pending_assets.append(url)
            else:
                self.limited = True
        return None

    def collect(self):
        while self.pending_pages or self.pending_assets:
            _check_cancel(self.cancel)
            is_page = bool(self.pending_pages)
            url, level = self.pending_pages.popleft() if is_page else (self.pending_assets.popleft(), None)
            collection = self.pages if is_page else self.assets
            if url in collection:
                continue
            try:
                target, response = self.fetcher.request(url, page=is_page, known=collection)
            except _LimitReached:
                if not self.page_captures:
                    raise ValueError('The snapshot exceeded its time or size limit.') from None
                self.limited = True
                break
            except _UnavailableResource:
                if not self.page_captures:
                    raise
                self.skipped += 1
            except ValueError:
                if not self.page_captures or self.synchronize:
                    raise
                self.skipped += 1
            else:
                if response is not None:
                    path = 'index.html' if not self.page_captures else _path(target, response.kind)
                    capture = _Capture(response, path)
                    if is_page:
                        page = _Page(target, lambda value, base: self.queue(value, base, level=level + 1),
                                     self.queue, file_link=self.linked_file)
                        page.feed(_text(response.data, response.charset))
                        page.close()
                        self.page_captures.append(capture)
                    else:
                        if response.kind == 'text/css':
                            _stylesheet(_text(response.data, response.charset), lambda value: self.queue(value, target))
                        if self.rules.is_linked_file(target):
                            self._remember_file(target)
                        self.asset_captures.append(capture)
                    collection[target] = capture.path
                collection[url] = collection[target]
            if self.on_progress:
                self.on_progress(GrabProgress(len(self.page_captures), len(self.asset_captures), self.skipped, url))

    def local_link(self, value, base, owner, *, asset):
        url = _site_url(value, base)
        paths = self.assets if asset else self.pages
        if url not in paths:
            return None
        relative = posixpath.relpath(paths[url], posixpath.dirname(owner) or '.')
        fragment = quote(urlsplit(value).fragment, safe='%')
        return relative + ('#' + fragment if fragment else '')

    def write(self, staging):
        total = 0
        (staging / 'pages').mkdir()
        (staging / 'assets').mkdir()
        for capture in self.page_captures + self.asset_captures:
            _check_cancel(self.cancel)
            response = capture.response
            with (staging / capture.path).open('xb') as output:
                def write(data):
                    nonlocal total
                    if isinstance(data, str):
                        data = data.encode('utf-8')
                    total += len(data)
                    if total > self.limits.output_bytes:
                        raise ValueError('The offline copy exceeded its output size limit.')
                    output.write(data)

                def asset_link(value, base):
                    return self.local_link(value, base, capture.path, asset=True)

                if response.kind in _HTML_TYPES:
                    write(f'<!doctype html><html><head><meta charset="utf-8">'
                          f'<meta http-equiv="Content-Security-Policy" content="{_CONTENT_POLICY}">'
                          f'<meta name="referrer" content="no-referrer">'
                          f'<meta name="viewport" content="width=device-width, initial-scale=1">'
                          f'<title>{escape(urlsplit(response.url).hostname)} — Offline</title></head><body>')
                    page = _Page(response.url, lambda value, base: self.local_link(
                        value, base, capture.path, asset=False,
                    ), asset_link, write)
                    page.feed(_text(response.data, response.charset))
                    page.close()
                    write('</body></html>')
                elif response.kind == 'text/css':
                    write(_stylesheet(_text(response.data, response.charset),
                                      lambda value: asset_link(value, response.url)))
                else:
                    write(response.data)
        return total


def grab_site(url, folder, *, depth=1, cancel_event=None, on_progress=None, limits=GrabLimits(),
              rules=GrabRules(), synchronize=False, previous_copy=None):
    """Fetch a public HTTP(S) site and publish one offline folder under ``folder``."""
    start = validate_site_url(url)
    if not isinstance(depth, int) or not 0 <= depth <= MAX_DEPTH:
        raise ValueError(f'Choose a link depth from 0 to {MAX_DEPTH}.')
    folder_text = str(folder).strip()
    if not folder_text or folder_text.startswith('\\\\') or any(ord(ch) < 32 or ord(ch) == 127 for ch in folder_text):
        raise ValueError('Choose a local download folder.')
    cancel = cancel_event if cancel_event is not None else Event()
    _check_cancel(cancel)
    cache = GrabCache(previous_copy, start) if synchronize else None
    try:
        crawl = _Crawl(start, depth, limits, cancel, on_progress, rules, cache)
        crawl.collect()
    finally:
        if cache is not None:
            cache.close()
    if synchronize and crawl.limited and previous_copy:
        raise ValueError('The refresh reached a capture limit. The previous offline copy was kept.')
    raw_dest = Path(folder_text).expanduser()
    if raw_dest.is_symlink() or raw_dest.is_junction():
        raise ValueError('The download folder cannot be a symbolic link or junction.')
    destination = raw_dest.resolve()
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.wayline-grab-', dir=destination) as temporary:
        staging = Path(temporary) / 'snapshot'
        site = staging / 'site'
        site.mkdir(parents=True)
        total = crawl.write(site)
        if synchronize:
            captures = crawl.page_captures + crawl.asset_captures
            GrabCache.write(staging / CACHE_NAME, start, (capture.response for capture in captures),
                            lambda: _check_cancel(cancel))
        _check_cancel(cancel)
        prefix = _slug(urlsplit(start).hostname) + '-offline-'
        published = destination / (prefix + uuid4().hex[:12])
        staging.rename(published)
    return GrabResult(published, published / 'site' / 'index.html', len(crawl.page_captures),
                      len(crawl.asset_captures), crawl.skipped, crawl.limited, total, tuple(crawl.files),
                      crawl.files_limited)
