"""Public, fixed-repository update metadata and verified MSI downloads.

This module never installs an update, reads browser state, or uses credentials.
Network and validation failures propagate to the caller; cancellation raises
InterruptedError. Release URLs and local filenames cannot be supplied by a feed.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
import time
from typing import Callable
import unicodedata
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


_REPO = "RHT2030/VeloGet"
_API = f"https://api.github.com/repos/{_REPO}/releases/latest"
_WEB = f"https://github.com/{_REPO}/releases"
_MAX_METADATA = 1024 * 1024
_MAX_SIZE = 1024 * 1024 * 1024
_MIN_SIZE = 1024
_CHUNK = 64 * 1024
_TIMEOUT = 5
_METADATA_SECONDS = 20
_DOWNLOAD_SECONDS = 30 * 60
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _version(value: str) -> tuple[int, int, int]:
    if not isinstance(value, str) or len(value) > 15 or not re.fullmatch(
            r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value):
        raise ValueError("Updates require a numeric three-component version.")
    parts = tuple(map(int, value.split(".")))
    if parts[0] > 255 or parts[1] > 255 or parts[2] > 65535:
        raise ValueError("The update version exceeds Windows Installer limits.")
    return parts


def _notes(value: str | None) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("Invalid release notes.")
    text = html.unescape(value[:32000])
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"<[^>\n]{0,4096}>", "", text)
    text = re.sub(r"!?\[([^\]\n]{0,1024})\]\([^\n)]{0,4096}\)", r"\1", text)
    text = "".join(char for char in text if char in "\n\t" or
                   (not unicodedata.category(char).startswith("C") and char not in "<>"))
    text = text.replace("\t", "    ")
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:16000]


@dataclass(frozen=True)
class Release:
    version: str
    size: int
    sha256: str
    notes: str

    def __post_init__(self):
        _version(self.version)
        if type(self.size) is not int or not _MIN_SIZE <= self.size <= _MAX_SIZE:
            raise ValueError("The installer size is outside the allowed range.")
        if not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("The installer requires a SHA-256 digest.")
        object.__setattr__(self, "notes", _notes(self.notes))

    @property
    def filename(self) -> str:
        return f"VeloGet-Setup-{self.version}-x64.msi"

    @property
    def url(self) -> str:
        return f"{_WEB}/download/v{self.version}/{self.filename}"

    @property
    def page(self) -> str:
        return f"{_WEB}/tag/v{self.version}"


def _validated(release: Release) -> Release:
    if type(release) is not Release:
        raise ValueError("Expected validated VeloGet release metadata.")
    return Release(release.version, release.size, release.sha256, release.notes)


def _allowed_download(url: str, release: Release) -> bool:
    if not isinstance(url, str) or len(url) > 16384 or any(
            ord(char) <= 32 or ord(char) == 127 or char == "\\" for char in url):
        return False
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or parsed.fragment):
            return False
        return url == release.url or parsed.hostname == "release-assets.githubusercontent.com"
    except ValueError:
        return False


def _check_stop(stop: threading.Event | None, deadline: float | None = None):
    if stop is not None and stop.is_set():
        raise InterruptedError("Update download cancelled.")
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("The update request timed out.")


class _Redirects(HTTPRedirectHandler):
    max_redirections = 5
    max_repeats = 2

    def __init__(self, release=None, stop=None, deadline=None):
        self.release, self.stop, self.deadline = release, stop, deadline

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_stop(self.stop, self.deadline)
        if self.release is None or not _allowed_download(newurl, self.release):
            raise ValueError("The update server returned an untrusted redirect.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(release=None, stop=None, deadline=None):
    # No CookieJar, authentication handler, or browser integration is installed.
    return build_opener(_Redirects(release, stop, deadline))


def _response(response, expected_url, release=None):
    if response.status != 200:
        raise ValueError("The update server did not return a complete response.")
    url = response.geturl()
    if (release is None and url != expected_url) or (release is not None and not _allowed_download(url, release)):
        raise ValueError("The update response came from an untrusted URL.")
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ValueError("Encoded update responses are not accepted.")
    length = response.headers.get("Content-Length")
    if length is not None and (not re.fullmatch(r"[0-9]{1,12}", length) or int(length) >
                               (_MAX_METADATA if release is None else release.size)):
        raise ValueError("Invalid update response length.")
    if release is not None and length is not None and int(length) != release.size:
        raise ValueError("The installer size differs from the release metadata.")


def _read(response, count):
    # read1 performs at most one underlying read, so trickling data cannot hide
    # cancellation inside read(n) while it waits to fill an entire large block.
    return getattr(response, "read1", response.read)(count)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate update metadata fields.")
        result[key] = value
    return result


def check_latest(current: str) -> Release | None:
    """Return a newer stable MSI from the fixed public repository, or None."""
    installed = _version(current.removeprefix("v") if isinstance(current, str) else current)
    deadline = time.monotonic() + _METADATA_SECONDS
    request = Request(_API, headers={"Accept": "application/vnd.github+json", "Accept-Encoding": "identity",
                                    "User-Agent": "VeloGet-Updater"})
    with _opener(deadline=deadline).open(request, timeout=_TIMEOUT) as response:
        _response(response, _API)
        if response.headers.get("Content-Type", "").split(";", 1)[0].lower() not in (
                "application/json", "application/vnd.github+json"):
            raise ValueError("The update feed is not JSON.")
        body = bytearray()
        while True:
            _check_stop(None, deadline)
            chunk = _read(response, min(_CHUNK, _MAX_METADATA + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
            if len(body) > _MAX_METADATA:
                raise ValueError("The update feed is too large.")
    data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(data, dict) or type(data.get("draft")) is not bool or type(data.get("prerelease")) is not bool:
        raise ValueError("Invalid GitHub release metadata.")
    if data["draft"] or data["prerelease"]:
        return None
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v"):
        raise ValueError("Invalid VeloGet release tag.")
    version = tag[1:]
    parsed = _version(version)
    if data.get("html_url") != f"{_WEB}/tag/{tag}":
        raise ValueError("The release does not belong to the VeloGet repository.")
    api_url = data.get("url")
    if api_url is not None and (not isinstance(api_url, str) or not re.fullmatch(
            rf"https://api\.github\.com/repos/{re.escape(_REPO)}/releases/[1-9][0-9]*", api_url)):
        raise ValueError("The release API URL does not belong to VeloGet.")
    if parsed <= installed:
        return None
    assets = data.get("assets")
    if not isinstance(assets, list) or len(assets) > 100:
        raise ValueError("Invalid release assets.")
    filename = f"VeloGet-Setup-{version}-x64.msi"
    matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == filename]
    if len(matches) != 1:
        raise ValueError("The release must contain exactly one matching MSI installer.")
    asset = matches[0]
    digest = asset.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("GitHub did not provide a valid installer SHA-256 digest.")
    release = Release(version, asset.get("size"), digest[7:], data.get("body"))
    if asset.get("browser_download_url") != release.url or asset.get("state") != "uploaded":
        raise ValueError("The release installer URL or upload state is invalid.")
    asset_url = asset.get("url")
    if asset_url is not None and (not isinstance(asset_url, str) or not re.fullmatch(
            rf"https://api\.github\.com/repos/{re.escape(_REPO)}/releases/assets/[1-9][0-9]*", asset_url)):
        raise ValueError("The installer asset does not belong to VeloGet.")
    return release


def _safe_path(path: Path) -> Path:
    path = Path(path)
    if ".." in path.parts or (path.drive and not path.is_absolute()) or str(path).startswith("\\\\"):
        raise ValueError("The update path must be a local path without traversal.")
    path = path.absolute()
    for part in (path, *path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE:
            raise ValueError("Update paths cannot contain links or reparse points.")
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError("An update path parent is not a directory.")
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise ValueError("Update files cannot have hard links.")
    return path


@contextmanager
def _folder_guard(folder: Path):
    """Pin Windows directory ancestry; anchor POSIX publication to a directory FD."""
    handles = []
    directory_fd = None
    kernel = None
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            create = kernel.CreateFileW
            create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                               wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
            create.restype = wintypes.HANDLE
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            for part in (*reversed(folder.parents), folder):
                handle = create(str(part), 0x80, 0x3, None, 3, 0x02200000, None)
                if handle == ctypes.c_void_p(-1).value:
                    raise ctypes.WinError(ctypes.get_last_error())
                handles.append(handle)
                _safe_path(part)
        else:
            directory_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
        _safe_path(folder)
        yield directory_fd
    finally:
        if directory_fd is not None:
            os.close(directory_fd)
        if kernel is not None:
            for handle in reversed(handles):
                kernel.CloseHandle(handle)


def _digest_file(path: Path, size: int, stop=None) -> str:
    path = _safe_path(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_size != size:
        raise ValueError("The cached installer has an invalid size or file type.")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        def identity(info):
            # Windows path and descriptor APIs can disagree on whether ctime
            # means birth time or change time, even for the same unchanged file.
            fields = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            return fields if os.name == 'nt' else (*fields, info.st_ctime_ns)
        if identity(opened) != identity(before) or opened.st_nlink != 1:
            raise ValueError("The installer changed while it was opened.")
        digest = hashlib.sha256()
        total = 0
        while True:
            _check_stop(stop)
            data = stream.read(_CHUNK)
            if not data:
                break
            total += len(data)
            if total > size:
                raise ValueError("The installer changed while it was verified.")
            digest.update(data)
        after = _safe_path(path).lstat()
        if total != size or identity(after) != identity(opened) or identity(os.fstat(stream.fileno())) != identity(opened):
            raise ValueError("The installer changed while it was verified.")
        return digest.hexdigest()


def verify_update(release: Release, path: Path):
    """Recheck exact filename, regular unlinked file, size, and SHA-256; raise on failure."""
    release = _validated(release)
    path = _safe_path(path)
    if path.name != release.filename:
        raise ValueError("The installer filename does not match this release.")
    if not hmac.compare_digest(_digest_file(path, release.size), release.sha256):
        raise ValueError("The installer SHA-256 verification failed.")


def _mark_download(path: Path, release: Release):
    try:
        from windows_files import mark_download
    except ImportError:
        return
    mark_download(path, release.url, release.page)


def download_update(release: Release, folder: Path, stop: threading.Event,
                    progress: Callable[[int], None]) -> Path:
    """Download and atomically publish a verified MSI, or reuse a verified cache."""
    release = _validated(release)
    _check_stop(stop)
    folder = _safe_path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    _safe_path(folder)
    target = folder / release.filename
    with _folder_guard(folder) as directory_fd:
        _safe_path(target)
        if target.exists():
            try:
                if hmac.compare_digest(_digest_file(target, release.size, stop), release.sha256):
                    _check_stop(stop)
                    _mark_download(target, release)
                    progress(release.size)
                    _check_stop(stop)
                    return target
            except ValueError:
                pass  # Replace a corrupt regular cache only after a verified download.
        temporary = f".{release.filename}.{secrets.token_hex(12)}.part"
        staged = folder / temporary
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(staged if directory_fd is None else temporary, flags, 0o600,
                     **({} if directory_fd is None else {"dir_fd": directory_fd}))
        try:
            progress(0)
            deadline = time.monotonic() + _DOWNLOAD_SECONDS
            request = Request(release.url, headers={"Accept": "application/octet-stream", "Accept-Encoding": "identity",
                                                    "User-Agent": "VeloGet-Updater"})
            with os.fdopen(fd, "wb") as stream:
                fd = None
                _check_stop(stop, deadline)
                with _opener(release, stop, deadline).open(request, timeout=_TIMEOUT) as response:
                    _response(response, release.url, release)
                    total = 0
                    digest = hashlib.sha256()
                    while True:
                        _check_stop(stop, deadline)
                        data = _read(response, min(_CHUNK, release.size + 1 - total))
                        _check_stop(stop, deadline)
                        if not data:
                            break
                        total += len(data)
                        if total > release.size:
                            raise ValueError("The installer exceeds its declared size.")
                        stream.write(data)
                        digest.update(data)
                        progress(total)
                    if total != release.size or not hmac.compare_digest(digest.hexdigest(), release.sha256):
                        raise ValueError("The installer size or SHA-256 verification failed.")
                stream.flush()
                os.fsync(stream.fileno())
            _check_stop(stop, deadline)
            _safe_path(staged)
            _mark_download(staged, release)
            _check_stop(stop, deadline)
            _safe_path(folder)
            _safe_path(target)
            if directory_fd is None:
                os.replace(staged, target)
            else:
                os.replace(temporary, release.filename, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            verify_update(release, target)
            _check_stop(stop)
            return target
        finally:
            if fd is not None:
                os.close(fd)
            try:
                if directory_fd is None:
                    _safe_path(staged)
                    staged.unlink(missing_ok=True)
                else:
                    os.unlink(temporary, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
