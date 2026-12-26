"""Scan one staged file with the installed Windows antivirus before publication."""

import ntpath
import os
from pathlib import Path
import subprocess
import time

from transfer import DownloadPaused
from windows_files import has_link_component


def _version_key(path: Path):
    parts = []
    for token in path.name.split('.'):
        parts.append((1, int(token)) if token.isdigit() else (0, token.lower()))
    return tuple(parts)


def _is_local_drive_path(raw: str) -> bool:
    if not isinstance(raw, str) or not raw or len(raw) > 8_192:
        return False
    if raw.startswith('\\\\') or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return False
    drive, _ = ntpath.splitdrive(raw)
    return ntpath.isabs(raw) and len(drive) == 2 and drive[0].isalpha() and drive[1] == ':'


def defender_executable():
    program_data = os.environ.get('ProgramData') or r'C:\ProgramData'
    program_files = os.environ.get('ProgramFiles') or r'C:\Program Files'
    platform = Path(program_data) / 'Microsoft/Windows Defender/Platform'
    try:
        releases = sorted((p for p in platform.iterdir() if p.is_dir() and not p.is_symlink() and not p.is_junction()),
                          key=_version_key, reverse=True)
    except OSError:
        releases = []
    locations = [folder / 'MpCmdRun.exe' for folder in releases]
    locations.append(Path(program_files) / 'Windows Defender/MpCmdRun.exe')
    for candidate in locations:
        if not candidate.is_symlink() and not candidate.is_junction() and candidate.is_file():
            return candidate
    raise ValueError('Microsoft Defender Antivirus is unavailable. Check Windows Security and retry.')


def _terminate_process(scan: subprocess.Popen) -> None:
    if scan.poll() is not None:
        return
    try:
        scan.terminate()
        scan.wait(timeout=3)
    except subprocess.TimeoutExpired:
        scan.kill()
        try:
            scan.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
    except OSError:
        pass


def scan_file(path, stop, executable='', arguments=''):
    if stop.is_set():
        raise DownloadPaused()
    target = Path(path)
    if target.is_symlink() or target.is_junction() or not target.is_file():
        raise ValueError('The staged download is not a regular file.')
    before = target.stat()
    if executable:
        if not _is_local_drive_path(executable):
            raise ValueError('Choose an installed scanner executable on a local drive.')
        program = Path(executable)
        if (has_link_component(program)
                or not program.is_file() or program.suffix.lower() != '.exe'):
            raise ValueError('Choose an installed scanner executable.')
        params = [value for value in arguments.splitlines() if value]
        if params.count('{file}') != 1:
            raise ValueError('Put {file} on its own scanner argument line exactly once.')
        command = [str(program), *(str(target.resolve()) if v == '{file}' else v for v in params)]
        label = program.name
    else:
        command = [str(defender_executable()), '-Scan', '-ScanType', '3', '-File', str(target.resolve())]
        label = 'Microsoft Defender'
    deadline = time.monotonic() + 600
    scan = None
    try:
        scan = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        while scan.poll() is None:
            if time.monotonic() >= deadline:
                _terminate_process(scan)
                raise ValueError(f'{label} timed out. The file was not published.')
            if stop.wait(0.2):
                _terminate_process(scan)
                raise DownloadPaused()
        if scan.returncode != 0:
            raise ValueError(f'{label} did not clear this file (code {scan.returncode}).')
        after = target.stat()
    except OSError as error:
        if scan is not None:
            _terminate_process(scan)
        raise ValueError('The antivirus check could not finish. Check Windows Security and retry.') from error
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise ValueError('The file changed during its antivirus scan. Check Windows Security.')
