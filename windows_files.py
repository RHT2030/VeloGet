"""Windows file provenance and local-path checks for shell integrations."""
import ctypes
import os
from ctypes import wintypes
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit, urlunsplit


def has_link_component(path):
    path = Path(path).absolute()
    return any(part.is_symlink() or part.is_junction() for part in (path, *path.parents))


def _safe_zone_url(value: str) -> str:
    if not isinstance(value, str):
        return ''
    text = value.strip()
    if not text or len(text) > 2048 or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return ''
    try:
        parsed = urlsplit(text)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname
                or parsed.username is not None or parsed.port == 0 or '\\' in text):
            return ''
    except ValueError:
        return ''
    # Keep provenance, without persisting signed query strings or fragments
    # in the alternate data stream that travels with the published file.
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, '', ''))


def mark_download(path, host_url: str = '', referrer_url: str = ''):
    """Apply the Internet Zone marker before publishing. Some volumes cannot store streams."""
    if os.name != 'nt':
        return
    lines = ['[ZoneTransfer]', 'ZoneId=3']
    safe_ref = _safe_zone_url(referrer_url)
    safe_host = _safe_zone_url(host_url)
    if safe_ref:
        lines.append(f'ReferrerUrl={safe_ref}')
    if safe_host:
        lines.append(f'HostUrl={safe_host}')
    payload = ('\r\n'.join(lines) + '\r\n').encode('utf-8')
    try:
        Path(str(path) + ':Zone.Identifier').write_bytes(payload)
    except OSError:
        # Distinguish a filesystem limitation from a failure on a capable volume.
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        root = ctypes.create_unicode_buffer(32768)
        flags = wintypes.DWORD()
        if (kernel.GetVolumePathNameW(str(path), root, len(root))
                and kernel.GetVolumeInformationW(root, None, 0, None, None, ctypes.byref(flags), None, 0)
                and not flags.value & 0x40000):
            return
        raise


def reveal_in_explorer(path: str | Path) -> bool:
    """Open the containing folder, highlighting the exact file in Windows Explorer when present."""
    try:
        target = Path(path).absolute()
    except (OSError, ValueError):
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in str(target)) or has_link_component(target):
        return False
    if sys.platform == 'win32' and target.is_file():
        system_root = Path(os.environ.get('SystemRoot') or r'C:\Windows')
        explorer = system_root / 'explorer.exe'
        if explorer.is_file():
            try:
                subprocess.Popen([str(explorer), '/select,', str(target.resolve())])
                return True
            except OSError:
                pass
    folder = target.parent if not target.is_dir() else target
    if not folder.is_dir():
        return False
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QDesktopServices
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
