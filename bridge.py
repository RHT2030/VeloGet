"""Token-authenticated browser handoff over IPv4 loopback."""

from __future__ import annotations

import hmac
import inspect
import json
import re
import secrets
import threading
import time
from http.client import HTTPException
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from drive_stream import DriveSessions


MAX_BODY = 65_536
MAX_URLS = 100
MAX_URL_LENGTH = 8_192
TOKEN_HEADER = "X-Wayline-Token"
_ENDPOINTS = {"/v1/urls", "/v1/takeover", "/v1/ping", "/v1/pair", "/v1/status", "/v1/drive", "/v1/magnet"}
_PREPARE_TIMEOUT = 20
_LEASE_TIMEOUT = 120
_BROWSER_CANCELLED_TTL = 600.0
_MAX_RECEIPTS = 64
_RECEIPT = re.compile(r"[0-9a-f]{32}")
_BLOCKED_AUTO_SUFFIXES = frozenset(
    "application bat chm cmd com cpl hta htm html inf ins jnlp js jse lnk mht mhtml msc pif ps1 psd1 psm1 "
    "py reg scf scr sh url vb vbe vbs wsc wsf wsh xhtml xll".split()
)
_CONFIRM_REQUIRED_SUFFIXES = frozenset(
    "apk appimage appx appxbundle bin deb dll dmg exe img ipa iso jar msi msix msixbundle pkg rpm toast vhd vhdx wim".split()
)
_AUTOMATIC_SUFFIXES = re.compile(
    r"\.(?:7z|aac|apk|appimage|ass|avif|azw3|bin|bmp|bz2|cab|crx|csv|deb|dfxp|djvu|dmg|docx?|"
    r"epub|exe|flac|flv|gif|gz|hei[cf]|ico|idx|img|ipa|iso|jar|jpe?g|json|lrc|lz4|m2ts|"
    r"m4[av]|md|mkv|mobi|mov|mp[34]|mpe?g|msi|msix(?:bundle)?|od[pst]|ogg|ogv|opus|otf|"
    r"parquet|pdf|pkg|png|pptx?|psd|rar|rpm|rtf|sbv|smi|sql(?:ite)?|srt|ssa|sub|sup|svg|"
    r"tar|tbz2|tgz|tiff?|toast|torrent|ts|ttf|ttml|txt|vhdx?|vsix|vtt|wasm|wav|webm|webp|"
    r"whl|wim|wma|wmv|woff2?|xlsx?|xml|xpi|xz|ya?ml|zip|zst)$",
    re.I,
)
_EXTENSION_ORIGIN = re.compile(
    r"chrome-extension://[a-p]{32}|moz-extension://[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
)
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 VeloGet/2.0"
)


def _allowed_filename(name: str, custom: object, *, capture_all: bool = False) -> bool:
    lower = name.lower()
    suffix_parts = lower.rsplit(".", 1)[-1].split(".") if "." in lower else []
    if any(part in _BLOCKED_AUTO_SUFFIXES for part in suffix_parts):
        return False
    if isinstance(custom, str) and custom:
        if (not re.fullmatch(r"[a-z0-9][a-z0-9_+-]{0,15}(?:\.[a-z0-9][a-z0-9_+-]{0,15}){0,3}", custom)
                or any(part in _BLOCKED_AUTO_SUFFIXES for part in custom.split("."))
                or not lower.endswith("." + custom)):
            return False
        return True
    if capture_all:
        return True
    return bool(_AUTOMATIC_SUFFIXES.search(name))


def _requires_confirm(name: str, custom: object) -> bool:
    lower = name.lower()
    leaf = lower.rsplit(".", 1)[-1] if "." in lower else ""
    if leaf in _CONFIRM_REQUIRED_SUFFIXES:
        return True
    if isinstance(custom, str) and custom:
        return any(part in _CONFIRM_REQUIRED_SUFFIXES for part in custom.split("."))
    return False


def _clean_ascii_header(value: object, limit: int = 512) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    if not cleaned or len(cleaned) > limit or any(ord(ch) < 32 or ord(ch) >= 127 for ch in cleaned):
        return ""
    return cleaned


def _validated_url(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_URL_LENGTH:
        raise ValueError("Each URL must be a nonempty HTTP(S) URL.")
    if any(ord(char) <= 32 or ord(char) == 127 for char in value) or "\\" in value:
        raise ValueError("URLs cannot contain whitespace or control characters.")
    try:
        parts = urlsplit(value)
        if (
            parts.scheme.lower() not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
        ):
            raise ValueError("Only HTTP(S) URLs without embedded credentials are supported.")
        if parts.port == 0:
            raise ValueError("Invalid HTTP(S) port.")
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Invalid HTTP(S) URL.") from exc
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, parts.query, ""))


@dataclass
class _Takeover:
    url: str
    filename: str
    expected: int | None
    expires: float
    state: str = "prepared"
    confirm: bool = False
    exclusive: bool = False
    referer: str = ""
    user_agent: str = ""
    cookies: str = ""


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port or (
        443 if parts.scheme.lower() == "https" else 80
    )


def _drive_transfer(url: str) -> bool:
    """Recognize Drive download endpoints without treating a viewer page as a file."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host in {"drive.google.com", "docs.google.com", "drive.usercontent.google.com"}:
        return parts.path.rstrip("/") in {"/uc", "/download"}
    return host.endswith(".googleusercontent.com") and parts.path.startswith("/docs/securesc/")


class _SafeRedirects(HTTPRedirectHandler):
    max_repeats = 4
    max_redirections = 10

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            clean = _validated_url(newurl)
        except ValueError:
            return None
        result = super().redirect_request(req, fp, code, msg, headers, clean)
        if result is not None:
            result.remove_header("Proxy-authorization")
            if _origin(req.full_url) != _origin(clean):
                result.remove_header("Authorization")
                result.remove_header("Cookie")
                result.remove_header("Referer")
        return result


def verify_direct_download(url, expected, proxy="", proxy_bypass="",
                           *, referer: str = "", user_agent: str = "", cookies: str = ""):
    """Check that a direct file is reachable (following safe redirects) and is not an HTML page."""
    from proxy_routing import build_proxy_handlers

    opener = build_opener(*build_proxy_handlers(proxy, proxy_bypass), _SafeRedirects())
    ua = _clean_ascii_header(user_agent, 512) or _DEFAULT_UA
    base_headers = {"User-Agent": ua, "Accept": "*/*"}
    ref = _clean_ascii_header(referer, 8192)
    if ref and ref.lower().startswith(("http://", "https://")):
        base_headers["Referer"] = ref
    cookie_hdr = _clean_ascii_header(cookies, 16384)
    if cookie_hdr:
        base_headers["Cookie"] = cookie_hdr

    def check_response(response, *, ranged: bool) -> bool:
        content_type = response.headers.get_content_type()
        encoding = response.headers.get("Content-Encoding", "identity").strip().lower() or "identity"
        if content_type in {"text/html", "application/xhtml+xml"}:
            return False
        if encoding not in {"identity", "gzip", "x-gzip", "deflate"}:
            return False
        length = response.headers.get_all("Content-Length", [])
        if response.status == 200:
            if encoding == "identity" and expected is not None and length:
                if length != [str(expected)]:
                    return False
            return bool(response.read(1)) if expected != 0 else True
        if ranged and response.status == 206:
            if encoding != "identity":
                return False
            cr = response.headers.get("Content-Range", "")
            match = re.fullmatch(r"bytes 0-0/(\d+|\*)", cr.strip(), re.I)
            if not match:
                return False
            if match[1] == "*":
                if expected is not None:
                    return False
            elif expected is not None and int(match[1]) != expected:
                return False
            return length in ([], ["1"]) and len(response.read(2)) == 1
        return False

    try:
        ranged_headers = {**base_headers, "Range": "bytes=0-0", "Accept-Encoding": "identity"}
        with opener.open(Request(url, headers=ranged_headers), timeout=6) as response:
            return check_response(response, ranged=True)
    except HTTPError as error:
        status = error.code
        cr = error.headers.get("Content-Range", "").lower() if error.headers else ""
        error.close()
        if status == 416 and cr == "bytes */0":
            return expected in (None, 0)
        if status not in {400, 403, 405, 406, 416, 500, 501}:
            return False
    except (OSError, ValueError, HTTPException):
        return False

    # Fallback single GET only when Range: bytes=0-0 was rejected by the server/WAF.
    try:
        plain_headers = {**base_headers, "Accept-Encoding": "gzip, deflate, identity"}
        with opener.open(Request(url, headers=plain_headers), timeout=6) as response:
            return check_response(response, ranged=False)
    except HTTPError as error:
        error.close()
        return False
    except (OSError, ValueError, HTTPException):
        return False


def _accepts_kwarg(fn: Callable, name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD or p.name == name
        for p in sig.parameters.values()
    )


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 16

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]):
        self._slots = threading.BoundedSemaphore(16)
        super().__init__(address, handler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(3)
        return connection, address

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # A malformed or abandoned local request must not print submitted URLs.
        pass


class BrowserBridge:
    """Accept authenticated explicit URLs and opted-in download takeovers.

    Callbacks run on bridge threads and must be quick. GUI callers can use a
    thread-safe queue. The desktop reports results via ``finish_takeover``.
    """

    def __init__(self, token: str, on_url: Callable[[str], None], port: int = 8769, *,
                 on_takeover: Callable[..., None] | None = None,
                 on_abandon: Callable[[str], None] | None = None,
                 on_url_context: Callable[[str, str], None] | None = None,
                 verify_takeover: Callable[..., bool] | None = None,
                 on_activate: Callable[[str], None] | None = None,
                 on_claimed_ack: Callable[[str], None] | None = None,
                 on_blocked: Callable[[], None] | None = None,
                 on_drive: Callable | None = None,
                 on_magnet: Callable | None = None,
                 status_provider: Callable[[], dict] | None = None):
        if (
            not isinstance(token, str)
            or not 1 <= len(token) <= 512
            or any(not 33 <= ord(char) <= 126 for char in token)
        ):
            raise ValueError("The browser token must contain 1–512 printable ASCII characters.")
        if not callable(on_url):
            raise TypeError("on_url must be callable.")
        if any(callback is not None and not callable(callback) for callback in
               (on_takeover, on_abandon, on_url_context, verify_takeover, on_activate,
                on_claimed_ack, on_blocked, on_drive, on_magnet, status_provider)):
            raise TypeError("Bridge callbacks must be callable.")
        if not isinstance(port, int) or isinstance(port, bool) or not 0 <= port <= 65535:
            raise ValueError("Invalid bridge port.")
        self.port = port
        self._token = token
        self._on_url = on_url
        self._on_magnet = on_magnet
        self._on_takeover = on_takeover
        self._on_abandon = on_abandon
        self._on_url_context = on_url_context
        self._verify_takeover = verify_takeover
        self._on_activate = on_activate
        self._on_claimed_ack = on_claimed_ack
        self._on_blocked = on_blocked
        self._drive = DriveSessions(on_drive)
        self._status_provider = status_provider
        self._probe_slots = threading.BoundedSemaphore(6)
        self._takeovers: dict[str, _Takeover] = {}
        self._browser_cancelled: dict[str, float] = {}
        self._takeover_lock = threading.Lock()
        self._takeovers_open = False
        self._extension_paired = False
        self._pairing_lock = threading.Lock()
        self._pairing_until = 0.0
        self._server: _LoopbackServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def extension_paired(self) -> bool:
        return self._extension_paired

    def _record_extension_contact(self) -> None:
        self._extension_paired = True

    def set_pairing_enabled(self, enabled: bool) -> None:
        """Allow one new extension to pair during a short desktop setup session."""
        with self._pairing_lock:
            self._pairing_until = time.monotonic() + 300 if enabled else 0.0

    def _claim_pairing(self) -> bool:
        with self._pairing_lock:
            if time.monotonic() >= self._pairing_until:
                return False
            self._pairing_until = 0.0
            return True

    def _prune_browser_cancelled(self, now: float) -> None:
        for receipt, expiry in list(self._browser_cancelled.items()):
            if expiry <= now:
                self._browser_cancelled.pop(receipt, None)

    def is_browser_cancelled(self, receipt: str) -> bool:
        now = time.monotonic()
        with self._takeover_lock:
            self._prune_browser_cancelled(now)
            expiry = self._browser_cancelled.get(receipt)
            return expiry is not None and expiry > now

    def consume_browser_cancelled(self, receipt: str) -> bool:
        now = time.monotonic()
        with self._takeover_lock:
            self._prune_browser_cancelled(now)
            expiry = self._browser_cancelled.pop(receipt, None)
            return expiry is not None and expiry > now

    def _abandon_takeover(self, receipt: str):
        current = self._takeovers.pop(receipt, None)
        if current is not None and current.state in ("queued", "claimed") and self._on_abandon is not None:
            self._on_abandon(receipt)

    def _sweep_takeovers(self):
        now = time.monotonic()
        with self._takeover_lock:
            self._prune_browser_cancelled(now)
            for receipt, item in list(self._takeovers.items()):
                if item.expires <= now:
                    self._abandon_takeover(receipt)

    def restore_takeover(self, receipt, url, filename, expected, *, activated):
        """Restore ownership from a job that the download queue persisted."""
        with self._takeover_lock:
            self._takeovers[receipt] = _Takeover(
                url, filename, expected, float("inf"),
                state="active" if activated else "ready", exclusive=True,
            )

    def mark_ready(self, receipt):
        with self._takeover_lock:
            item = self._takeovers.get(receipt)
            if item is None or not item.exclusive or item.state not in ("queued", "claimed") or item.expires <= time.monotonic():
                return False
            item.state = "ready"
            item.expires = float("inf")
            return True

    def mark_active(self, receipt):
        with self._takeover_lock:
            item = self._takeovers.get(receipt)
            if item is not None and item.exclusive and item.state in ("activating", "active"):
                item.state = "active"

    def finish_discard(self, receipt):
        with self._takeover_lock:
            item = self._takeovers.get(receipt)
            if item is not None and item.exclusive and item.state == "discarding":
                self._takeovers.pop(receipt)

    def finish_takeover(self, receipt: str, completed_bytes: int | None) -> bool:
        """Record the committed file size, or None if VeloGet could not finish."""
        with self._takeover_lock:
            item = self._takeovers.get(receipt)
            if item is None or item.state not in ("queued", "claimed") or item.expires <= time.monotonic():
                return False
            if item.expected is None:
                ok = type(completed_bytes) is int and completed_bytes >= 0
            else:
                ok = type(completed_bytes) is int and completed_bytes == item.expected
            item.state = "complete" if ok else "failed"
            item.expires = time.monotonic() + _LEASE_TIMEOUT
            return True

    def claim_for_prompt(self, receipt: str) -> bool:
        """Mark a queued handoff as owned by VeloGet while its desktop confirmation prompt is shown."""
        with self._takeover_lock:
            item = self._takeovers.get(receipt)
            if item is None or item.state != "queued" or item.expires <= time.monotonic():
                return False
            item.state = "claimed"
            item.expires = time.monotonic() + _LEASE_TIMEOUT
            return True

    def cancel_takeover(self, receipt: str) -> bool:
        """Mark a takeover as cancelled in VeloGet so the browser cancels instead of resuming."""
        with self._takeover_lock:
            item = self._takeovers.get(receipt)
            if item is None or item.state not in ("prepared", "queued", "claimed", "ready") or item.expires <= time.monotonic():
                return False
            item.state = "cancelled"
            item.expires = time.monotonic() + _LEASE_TIMEOUT
            return True

    def mark_held(self, receipt):
        with self._takeover_lock:
            item = self._takeovers.get(receipt)
            if item is None or item.state not in ("queued", "claimed") or item.expires <= time.monotonic():
                return False
            item.state = "later"
            item.expires = time.monotonic() + _LEASE_TIMEOUT
            return True

    def _invoke_verify(self, url: str, expected: int | None, referer: str, user_agent: str, cookies: str) -> bool:
        assert self._verify_takeover is not None
        if _accepts_kwarg(self._verify_takeover, "referer"):
            return self._verify_takeover(
                url, expected, referer=referer, user_agent=user_agent, cookies=cookies
            )
        return self._verify_takeover(url, expected)

    def _invoke_takeover(self, receipt: str, item: _Takeover) -> None:
        assert self._on_takeover is not None
        kwargs = {}
        if _accepts_kwarg(self._on_takeover, "referer"):
            kwargs = {"referer": item.referer, "user_agent": item.user_agent, "cookies": item.cookies}
        if item.exclusive:
            self._on_takeover(receipt, item.url, item.filename, item.expected, item.confirm, True, **kwargs)
        elif item.confirm:
            self._on_takeover(receipt, item.url, item.filename, item.expected, True, **kwargs)
        else:
            self._on_takeover(receipt, item.url, item.filename, item.expected, **kwargs)

    def _takeover_request(self, data: dict) -> tuple[int, dict]:
        operation = data.get("op")
        if operation == "blocked":
            # No browser-provided URL, filename or error goes into desktop
            # notifications. The extension owns the paused transfer and retry UI.
            if self._on_blocked is not None:
                self._on_blocked()
            return 200, {"state": "blocked"}
        if operation == "prepare":
            url = _validated_url(data.get("url"))
            filename = data.get("filename")
            raw_expected = data.get("bytes")
            confirm = data.get("confirm", False)
            strict = data.get("strict", False)
            if type(strict) is not bool:
                raise ValueError("Invalid handoff preference.")
            capture_all = data.get("captureAll", False)
            mode = data.get("mode")
            if mode not in (None, "exclusive"):
                raise ValueError("Invalid handoff mode.")
            exclusive = mode == "exclusive"
            if type(confirm) is not bool:
                raise ValueError("Invalid confirmation preference.")
            if type(capture_all) is not bool:
                raise ValueError("Invalid capture preference.")
            if (not isinstance(filename, str) or not filename or len(filename) > 180
                    or filename.startswith(".") or filename.endswith((".", " "))
                    or any(ord(char) < 32 or char in '/\\<>:"|?*\x7f' for char in filename)
                    or not _allowed_filename(filename, data.get("customSuffix"), capture_all=capture_all)):
                raise ValueError("Unsupported automatic download filename.")
            if raw_expected is None or raw_expected == -1:
                expected = None
            elif type(raw_expected) is int and 0 < raw_expected < 2 ** 53:
                expected = raw_expected
            else:
                raise ValueError("Invalid download size.")
            drive = _drive_transfer(url)
            confirm = strict or confirm or drive or _requires_confirm(filename, data.get("customSuffix"))
            raw_referer = data.get("referer")
            referer = ""
            if isinstance(raw_referer, str) and raw_referer.strip():
                try:
                    referer = _validated_url(raw_referer)
                except ValueError:
                    referer = ""
            user_agent = _clean_ascii_header(data.get("userAgent"), 512)
            cookies = _clean_ascii_header(data.get("cookies"), 16_384)

            if exclusive or drive or strict:
                if self._verify_takeover is None or (exclusive and (
                        self._on_activate is None or self._on_abandon is None)):
                    return 503, {"error": "Exclusive handoff is unavailable."}
                if not self._probe_slots.acquire(blocking=False):
                    return 503, {"error": "Exclusive handoff is busy."}
                try:
                    if not self._invoke_verify(url, expected, referer, user_agent, cookies):
                        return 409, {"error": "This download needs to stay in the browser."}
                finally:
                    self._probe_slots.release()
            now = time.monotonic()
            with self._takeover_lock:
                self._prune_browser_cancelled(now)
                for old_receipt, old_item in list(self._takeovers.items()):
                    if old_item.expires <= now:
                        self._abandon_takeover(old_receipt)
                if not self._takeovers_open or sum(item.state != "active" for item in self._takeovers.values()) >= _MAX_RECEIPTS:
                    return 503, {"error": "Automatic handoff is unavailable."}
                receipt = secrets.token_hex(16)
                self._takeovers[receipt] = _Takeover(
                    url, filename, expected, now + _PREPARE_TIMEOUT, confirm=confirm, exclusive=exclusive,
                    referer=referer, user_agent=user_agent, cookies=cookies,
                )
            result: dict[str, object] = {"receipt": receipt}
            if confirm:
                result["confirm"] = True
            if exclusive:
                result["mode"] = mode
            return 200, result

        receipt = data.get("receipt")
        if operation not in ("commit", "status", "abandon", "ack", "activate") or not isinstance(receipt, str) or not _RECEIPT.fullmatch(receipt):
            raise ValueError("Invalid automatic handoff operation or receipt.")
        with self._takeover_lock:
            item = self._takeovers.get(receipt)
            now = time.monotonic()
            if item is None or item.expires <= now:
                self._abandon_takeover(receipt)
                if data.get("mode") == "exclusive":
                    return 200, {"state": "missing"}
                return 404, {"error": "Handoff receipt expired."}
            if operation == "commit" and item.state == "prepared":
                try:
                    self._invoke_takeover(receipt, item)
                except Exception:
                    self._takeovers.pop(receipt)
                    return 503, {"error": "Could not queue the browser download."}
                item.state = "queued"
                item.expires = now + _LEASE_TIMEOUT
            if operation == "ack" and item.state == "claimed":
                self._browser_cancelled[receipt] = now + _BROWSER_CANCELLED_TTL
                self._takeovers.pop(receipt, None)
                if self._on_claimed_ack is not None:
                    self._on_claimed_ack(receipt)
                return 200, {"state": "closed"}
            if operation == "ack" and item.state == "cancelled":
                self._takeovers.pop(receipt, None)
                return 200, {"state": "closed"}
            if item.exclusive:
                if operation == "activate" and item.state in ("ready", "activating"):
                    item.state = "activating"
                    self._on_activate(receipt)
                if operation == "abandon" and item.state in ("queued", "ready", "discarding"):
                    item.state = "discarding"
                    item.expires = float("inf")
                    self._on_abandon(receipt)
                    return 200, {"state": "discarding"}
                if operation == "ack" and item.state == "active":
                    self._takeovers.pop(receipt)
                    return 200, {"state": "closed"}
            if operation == "abandon" and item.state == "claimed":
                self._takeovers.pop(receipt, None)
                if self._on_abandon is not None:
                    self._on_abandon(receipt)
                return 200, {"state": "closed"}
            if operation == "abandon" and item.state == "cancelled":
                self._takeovers.pop(receipt, None)
                return 200, {"state": "closed"}
            if operation == "abandon" or (operation == "ack" and item.state in ("complete", "failed", "later")):
                if item.exclusive and item.state in ("activating", "active"):
                    return 200, {"state": item.state}
                self._abandon_takeover(receipt)
                return 200, {"state": "closed"}
            if item.state == "queued":
                item.expires = now + _LEASE_TIMEOUT
            result = {"state": item.state}
            if item.state == "complete" and item.expected is not None:
                result["bytes"] = item.expected
            return 200, result

    def start(self) -> int:
        with self._lock:
            if self._server is not None:
                return self.port
            owner = self

            class Handler(BaseHTTPRequestHandler):
                server_version = "Wayline"
                sys_version = ""

                def log_message(self, format, *args):
                    pass

                def _reply(self, status: int, payload: dict, cors: bool = False):
                    body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Connection", "close")
                    if cors and self.headers.get("Origin"):
                        self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
                        self.send_header("Vary", "Origin")
                    self.end_headers()
                    self.close_connection = True
                    self.wfile.write(body)

                def _trusted_request(self) -> bool:
                    # Prevent DNS rebinding and disallow browser-page origins even
                    # if a user accidentally pastes the token into a web page.
                    if self.headers.get_all("Host", []) != [f"127.0.0.1:{owner.port}"]:
                        return False
                    origins = self.headers.get_all("Origin", [])
                    if len(origins) > 1:
                        return False
                    if origins and not _EXTENSION_ORIGIN.fullmatch(origins[0]):
                        return False
                    if not origins and self.headers.get("Sec-Fetch-Site", "none") not in {
                        "none", "same-origin"
                    }:
                        return False
                    return True

                def _reject_post(self, status: int, message: str, cors: bool = False):
                    lengths = self.headers.get_all("Content-Length", [])
                    if (not self.headers.get("Transfer-Encoding") and len(lengths) == 1
                            and re.fullmatch(r"[0-9]{1,4}", lengths[0])):
                        self.connection.settimeout(0.2)
                        try:
                            self.rfile.read1(int(lengths[0]))
                        except OSError:
                            pass
                        finally:
                            self.connection.settimeout(3)
                    self._reply(status, {"error": message}, cors)

                def do_OPTIONS(self):
                    requested = {
                        part.strip().lower()
                        for part in self.headers.get("Access-Control-Request-Headers", "").split(",")
                        if part.strip()
                    }
                    if (
                        self.path not in _ENDPOINTS
                        or not self._trusted_request()
                        or not self.headers.get("Origin")
                        or self.headers.get("Access-Control-Request-Method") != "POST"
                        or not requested <= {"content-type", "x-wayline-token", "x-wayline-client"}
                    ):
                        self._reply(403, {"error": "Request origin is not permitted."})
                        return
                    self.send_response(204)
                    self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
                    self.send_header("Access-Control-Allow-Methods", "POST")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Wayline-Token, X-Wayline-Client")
                    self.send_header("Vary", "Origin")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True

                def do_POST(self):
                    if not self._trusted_request():
                        self._reject_post(403, "Request origin is not permitted.")
                        return
                    if self.path == "/v1/pair":
                        if not self.headers.get_all("Origin", []) or self.headers.get("X-Wayline-Client") != "veloget-extension":
                            self._reject_post(403, "Auto-pairing requires a VeloGet browser extension.")
                            return
                        if not owner._claim_pairing():
                            self._reject_post(403, "Open the desktop Setup guide to pair a browser.", cors=True)
                            return
                        lengths = self.headers.get_all("Content-Length", [])
                        if len(lengths) == 1 and re.fullmatch(r"[0-9]{1,4}", lengths[0]) and int(lengths[0]) > 0:
                            try:
                                self.rfile.read(int(lengths[0]))
                            except OSError:
                                pass
                        owner._record_extension_contact()
                        self._reply(
                            200,
                            {
                                "ok": True,
                                "token": owner._token,
                                "version": "3.0.0",
                                "port": owner.port,
                                "takeover": owner._on_takeover is not None,
                            },
                            cors=True,
                        )
                        return
                    supplied = self.headers.get_all(TOKEN_HEADER, [])
                    if len(supplied) != 1 or not hmac.compare_digest(
                        supplied[0].encode("utf-8"), owner._token.encode("ascii")
                    ):
                        self._reject_post(401, "Browser token does not match.", cors=True)
                        return
                    if self.path not in _ENDPOINTS:
                        self._reject_post(404, "Unknown endpoint.", cors=True)
                        return
                    owner._record_extension_contact()
                    if self.path == "/v1/ping":
                        lengths = self.headers.get_all("Content-Length", [])
                        if len(lengths) == 1 and re.fullmatch(r"[0-9]{1,4}", lengths[0]) and int(lengths[0]) > 0:
                            try:
                                self.rfile.read(int(lengths[0]))
                            except OSError:
                                pass
                        self._reply(200, {"ok": True, "version": "3.0.0", "takeover": owner._on_takeover is not None}, cors=True)
                        return
                    if self.path == "/v1/status":
                        lengths = self.headers.get_all("Content-Length", [])
                        if len(lengths) == 1 and re.fullmatch(r"[0-9]{1,4}", lengths[0]) and int(lengths[0]) > 0:
                            try:
                                self.rfile.read(int(lengths[0]))
                            except OSError:
                                pass
                        summary = owner._status_provider() if owner._status_provider is not None else {}
                        self._reply(200, {"ok": True, **summary}, cors=True)
                        return
                    if self.path == "/v1/takeover" and owner._on_takeover is None:
                        self._reject_post(503, "Automatic handoff is unavailable.", cors=True)
                        return
                    lengths = self.headers.get_all("Content-Length", [])
                    if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
                        self._reply(400, {"error": "A bounded Content-Length is required."}, cors=True)
                        return
                    try:
                        length = int(lengths[0])
                    except ValueError:
                        length = -1
                    if not 1 <= length <= (400_000 if self.path == '/v1/drive' else MAX_BODY):
                        self._reply(413, {"error": "Browser handoff is too large."}, cors=True)
                        return
                    if self.headers.get_content_type() != "application/json":
                        self._reject_post(415, "Use application/json.", cors=True)
                        return
                    try:
                        raw = self.rfile.read(length)
                        if len(raw) != length:
                            raise ValueError("Incomplete request body.")
                        data = json.loads(raw.decode("utf-8"))
                        if not isinstance(data, dict):
                            raise ValueError("Supply a JSON object.")
                        if self.path == "/v1/magnet":
                            from torrent_links import validate_magnet
                            magnet = validate_magnet(data.get("magnet"))
                            if owner._on_magnet is None:
                                self._reply(409, {"error": "Torrent review is unavailable."}, cors=True)
                                return
                            owner._on_magnet(magnet)
                            self._reply(200, {"ok": True, "accepted": 1}, cors=True)
                            return
                        if self.path == "/v1/drive":
                            status, payload = owner._drive.handle(data, self.headers.get("Origin"))
                            self._reply(status, payload, cors=True)
                            return
                        if self.path == "/v1/takeover":
                            status, payload = owner._takeover_request(data)
                            self._reply(status, payload, cors=True)
                            return
                        if not isinstance(data.get("urls"), list) or not 1 <= len(data["urls"]) <= MAX_URLS:
                            raise ValueError("Supply between 1 and 100 URLs.")
                        urls = list(dict.fromkeys(_validated_url(value) for value in data["urls"]))
                        raw_page = data.get("pageUrl")
                        page_url = _validated_url(raw_page) if isinstance(raw_page, str) and raw_page.strip() else ""
                    except (ValueError, UnicodeError, RecursionError) as exc:
                        self._reply(400, {"error": str(exc)[:180]}, cors=True)
                        return
                    accepted = 0
                    try:
                        for url in urls:
                            if owner._on_url_context is not None:
                                owner._on_url_context(url, page_url)
                            else:
                                owner._on_url(url)
                            accepted += 1
                    except Exception:
                        self._reply(503, {"error": "Could not queue a URL.", "accepted": accepted}, cors=True)
                        return
                    self._reply(200, {"accepted": accepted}, cors=True)

                def do_GET(self):
                    self._reply(405, {"error": "Use the browser extension to send URLs."})

            class Server(_LoopbackServer):
                def service_actions(self):
                    owner._sweep_takeovers()
                    owner._drive.sweep()

            server = Server(("127.0.0.1", self.port), Handler)
            self.port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, name="wayline-browser", daemon=True)
            self._server, self._thread = server, thread
            with self._takeover_lock:
                self._takeovers_open = self._on_takeover is not None
            thread.start()
            return self.port

    def close(self):
        with self._lock:
            self._drive.sweep(shutdown=True)
            server, thread = self._server, self._thread
            self._server = self._thread = None
            with self._takeover_lock:
                self._takeovers_open = False
                for receipt in list(self._takeovers):
                    self._abandon_takeover(receipt)
            if server is not None:
                server.shutdown()
                server.server_close()
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2)
