"""Small, public-page link discovery; no login, browser state, or stream capture."""

from __future__ import annotations

from collections import deque
from html.parser import HTMLParser
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import zlib


DEFAULT_EXTENSIONS = frozenset(
    "zip 7z rar tar gz bz2 xz tgz tbz2 txz zst lz4 cab exe msi msix msixbundle appx appxbundle "
    "iso img wim vhd vhdx dmg toast pkg deb rpm appimage apk ipa jar whl vsix crx xpi wasm "
    "pdf epub mobi azw3 djvu rtf txt md csv tsv json xml yaml yml doc docx xls xlsx ppt pptx odt ods odp "
    "mp4 m4v mov webm mkv avi wmv flv m2ts 3gp mpg mpeg m3u8 ts ogv mp3 m4a aac ogg opus wav flac wma "
    "srt vtt ass ssa sub idx sup smi sbv lrc ttml dfxp "
    "jpg jpeg png gif webp avif svg ico tif tiff bmp heic heif psd ai ttf otf woff woff2 "
    "sql sqlite db parquet log torrent".split()
)
_TEXT_URL = re.compile(r"(?:https?|ftp)://[^\s<>\"'()\[\]{}]+", re.I)


def extract_links_from_text(text: str, extensions: str = "") -> list[str]:
    """Extract and deduplicate direct HTTP(S)/FTP URLs from arbitrary pasted text."""
    if not isinstance(text, str) or not text.strip():
        return []
    allowed = _extensions(extensions) if extensions.strip() else None
    found: dict[str, None] = {}
    for match in _TEXT_URL.finditer(text):
        raw = match.group(0).rstrip(".,;:!?")
        if not raw or len(raw) > 8_192 or "\\" in raw or any(ord(ch) <= 32 or ord(ch) == 127 for ch in raw):
            continue
        try:
            parts = urlsplit(raw)
            if parts.scheme.lower() not in {"http", "https", "ftp"} or not parts.hostname:
                continue
            if parts.username is not None or parts.password is not None or parts.port == 0:
                continue
            clean = urlunsplit((parts.scheme.lower(), parts.netloc, parts.path or "/", parts.query, ""))
        except ValueError:
            continue
        if allowed is not None and _suffix(clean) not in allowed:
            continue
        found[clean] = None
        if len(found) >= 500:
            break
    return list(found)
_PAGE_EXTENSIONS = frozenset({"", "html", "htm", "xhtml", "php", "asp", "aspx", "jsp"})
_MAX_BYTES = 2 * 1024 * 1024
_MAX_CANDIDATES = 2_000
_TIME_LIMIT = 20.0


def _url(value: str, base: str = "") -> str | None:
    try:
        if not isinstance(value, str):
            return None
        value = value.strip()
        if not value or len(value) > 8_192 or "\\" in value:
            return None
        if any(ord(char) <= 32 or ord(char) == 127 for char in value):
            return None
        parts = urlsplit(urljoin(base, value))
        if (
            parts.scheme.lower() not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
        ):
            return None
        if parts.port == 0:
            return None
        return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path or "/", parts.query, ""))
    except (ValueError, UnicodeError):
        return None


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname.lower(), parts.port or (443 if parts.scheme == "https" else 80)


def _suffix(url: str) -> str:
    name = unquote(urlsplit(url).path).rsplit("/", 1)[-1]
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _extensions(value: str) -> frozenset[str]:
    if not value.strip():
        return DEFAULT_EXTENSIONS
    tokens = re.split(r"[,;\s]+", value.strip().lower())
    result = frozenset(token.lstrip("*.") for token in tokens if token)
    if len(result) > 100 or any(not re.fullmatch(r"[a-z0-9]{1,16}", token) for token in result):
        raise ValueError("Use file extensions separated by commas or spaces, such as zip, pdf, mp4.")
    return result


class _Page(HTMLParser):
    def __init__(self, page_url: str):
        super().__init__(convert_charrefs=True)
        self.base = page_url
        self.links: list[tuple[str, bool, bool]] = []
        self._has_base = False

    def handle_starttag(self, tag, attrs):
        if len(self.links) >= _MAX_CANDIDATES:
            return
        attributes = dict(attrs)
        if tag == "base" and not self._has_base and attributes.get("href"):
            base = _url(attributes["href"], self.base)
            if base:
                self.base = base
                self._has_base = True
            return
        value = None
        explicit = False
        crawlable = False
        if tag == "a":
            value = attributes.get("href")
            explicit = "download" in attributes
            crawlable = not explicit
        elif tag in {"video", "audio", "source", "track", "img", "embed"}:
            value = attributes.get("src")
            explicit = tag in {"video", "audio", "source", "track"}
        elif tag == "object":
            value = attributes.get("data")
        elif tag == "link":
            value = attributes.get("href")
        if value:
            resolved = _url(value, self.base)
            if resolved:
                self.links.append((resolved, explicit, crawlable))

    handle_startendtag = handle_starttag


class _SameOriginRedirects(HTTPRedirectHandler):
    def __init__(self, origin: tuple[str, str, int]):
        self.origin = origin

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = _url(newurl, req.full_url)
        if target is None or _origin(target) != self.origin:
            raise HTTPError(req.full_url, code, "Cross-origin redirect was not followed", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, target)


def discover(
    url: str,
    extensions: str = "",
    depth: int = 0,
    max_pages: int = 12,
    max_results: int = 200,
) -> list[str]:
    """Find linked files on one public page, optionally following its page links.

    Depth is limited to 3, pages to 50, results to 500, each page to 2 MiB,
    and the operation to approximately 20 seconds (socket timeout <=4s).
    Crawls and redirects stay on the exact starting origin. External file
    links can be returned but are never fetched. Nonempty ``extensions`` is
    a strict path-suffix filter. Invalid input raises ValueError; inaccessible
    pages are skipped. A failed first page raises a readable ValueError.
    """
    start = _url(url)
    if start is None:
        raise ValueError("Enter an HTTP(S) page URL without embedded credentials.")
    if not isinstance(extensions, str):
        raise ValueError("Extensions must be text.")
    allowed = _extensions(extensions)
    try:
        depth = max(0, min(3, int(depth)))
        max_pages = max(1, min(50, int(max_pages)))
        max_results = max(1, min(500, int(max_results)))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Discovery limits must be whole numbers.") from exc
    if _suffix(start) in allowed:
        return [start]

    origin = _origin(start)
    # No browser credentials, cookie jar, environment proxy credentials, or
    # cross-origin redirect requests are added to public-page discovery.
    opener = build_opener(ProxyHandler({}), _SameOriginRedirects(origin))
    pending = deque([(start, 0)])
    scheduled = {start}
    results: dict[str, None] = {}
    deadline = time.monotonic() + _TIME_LIMIT
    attempted = 0
    explicit_sources = not extensions.strip()

    while pending and attempted < max_pages and len(results) < max_results:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        page_url, level = pending.popleft()
        attempted += 1
        try:
            request = Request(page_url, headers={
                "User-Agent": "Wayline-Downloads/1.0 (public-link-discovery)",
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
                "Accept-Encoding": "gzip, deflate, identity",
            })
            with opener.open(request, timeout=min(4.0, remaining)) as response:
                content_type = response.headers.get_content_type()
                if content_type not in {"text/html", "application/xhtml+xml"}:
                    is_file = (
                        response.headers.get_content_disposition() == "attachment"
                        or content_type.startswith(("audio/", "video/", "image/"))
                        or content_type in {"application/octet-stream", "application/pdf", "application/zip",
                                            "text/vtt", "application/x-subrip"}
                    )
                    if is_file and (explicit_sources or _suffix(page_url) in allowed):
                        results[page_url] = None
                    continue
                encoding = response.headers.get("Content-Encoding", "identity").strip().lower() or "identity"
                if encoding not in {"identity", "gzip", "x-gzip", "deflate"}:
                    continue
                length = response.headers.get("Content-Length", "")
                if length.isdigit() and int(length) > _MAX_BYTES:
                    continue
                chunks = []
                size = 0
                while size <= _MAX_BYTES and time.monotonic() < deadline:
                    # read1 avoids waiting for the entire buffer on slow pages.
                    chunk = response.read1(min(65_536, _MAX_BYTES + 1 - size))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                if size > _MAX_BYTES or time.monotonic() >= deadline:
                    continue
                raw_bytes = b"".join(chunks)
                if encoding in {"gzip", "x-gzip"}:
                    raw_bytes = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw_bytes, _MAX_BYTES)
                elif encoding == "deflate":
                    try:
                        raw_bytes = zlib.decompressobj().decompress(raw_bytes, _MAX_BYTES)
                    except zlib.error:
                        raw_bytes = zlib.decompressobj(-zlib.MAX_WBITS).decompress(raw_bytes, _MAX_BYTES)
                charset = response.headers.get_content_charset() or "utf-8"
                try:
                    html = raw_bytes.decode(charset, errors="replace")
                except LookupError:
                    html = raw_bytes.decode("utf-8", errors="replace")
                parser = _Page(response.geturl())
                parser.feed(html)
                parser.close()
        except (OSError, URLError, ValueError, zlib.error) as exc:
            if attempted == 1:
                raise ValueError("Could not read that public page. Check the URL and connection.") from exc
            continue
        for candidate, explicit, crawlable in parser.links:
            suffix = _suffix(candidate)
            if suffix in allowed or (explicit_sources and explicit):
                results[candidate] = None
                if len(results) >= max_results:
                    break
            elif (
                crawlable
                and level < depth
                and _origin(candidate) == origin
                and suffix in _PAGE_EXTENSIONS
                and candidate not in scheduled
                and len(scheduled) < max_pages
            ):
                scheduled.add(candidate)
                pending.append((candidate, level + 1))
    return list(results)
