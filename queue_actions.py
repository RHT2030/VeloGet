"""Per-queue completion actions and safe cancellable shutdown countdown."""

from __future__ import annotations

import ntpath
import os
from pathlib import Path
import subprocess
import sys
from typing import Callable

from manager import ACTIVE
from windows_files import has_link_component


_PENDING_STATES = ACTIVE | {'Queued', 'Scheduled'}


def _validate_local_file(path: str) -> Path:
    if not isinstance(path, str) or not path or len(path) > 8_192:
        raise FileNotFoundError('Completion target does not exist.')
    drive, _ = ntpath.splitdrive(path)
    if (not ntpath.isabs(path) or path.startswith('\\\\')
            or not (len(drive) == 2 and drive[0].isalpha() and drive[1] == ':')
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in path)):
        raise ValueError('Completion target must be on a local drive.')
    target = Path(path)
    if has_link_component(target):
        raise ValueError('Completion target cannot be a symbolic link or junction.')
    if not target.exists():
        raise FileNotFoundError(f'Completion target does not exist: {path}')
    if not target.is_file():
        raise ValueError('Completion target must be a regular file.')
    return target


def drained_queues(completed_jobs, all_jobs, schedules) -> list[tuple[str, str, str]]:
    """Return [(queue_name, action, path)] for queues that just finished all pending work.

    A queue is considered drained only when at least one of its jobs just completed,
    zero active/queued/scheduled/failed jobs remain in that queue, and the queue has
    a non-'none' completion action configured.
    """
    touched = {job.queue for job in completed_jobs}
    triggered: list[tuple[str, str, str]] = []
    for queue_name in sorted(touched, key=str.casefold):
        rule = schedules.get(queue_name)
        if rule is None or rule.completion_action == 'none':
            continue
        blocked = any(
            job.queue == queue_name
            and (job.status in _PENDING_STATES or job.status == 'Failed' or job.retry_at is not None)
            for job in all_jobs
        )
        if not blocked:
            triggered.append((queue_name, rule.completion_action, rule.completion_path))
    return triggered


def run_completion_action(
    action: str,
    path: str = '',
    *,
    queue_name: str = 'Main',
    on_notify: Callable[[str], None] | None = None,
    on_open: Callable[[str], None] | None = None,
    on_exit: Callable[[], None] | None = None,
    on_shutdown: Callable[[], None] | None = None,
) -> str:
    """Execute a validated per-queue completion action with injectable hooks."""
    if action == 'none':
        return 'No action'
    if action == 'notify':
        message = f'Queue "{queue_name}" completed all downloads.'
        if on_notify is not None:
            on_notify(message)
        return message
    if action == 'open':
        target = _validate_local_file(path)
        if on_open is not None:
            on_open(str(target))
        elif sys.platform == 'win32':
            os.startfile(str(target))
        return f'Opened {target.name}'
    if action == 'exit':
        if on_exit is not None:
            on_exit()
        return 'Exiting VeloGet'
    if action == 'shutdown':
        if on_shutdown is not None:
            on_shutdown()
        elif sys.platform == 'win32':
            system_root = Path(os.environ.get('SystemRoot') or r'C:\Windows')
            shutdown_exe = system_root / 'System32' / 'shutdown.exe'
            subprocess.run(
                [str(shutdown_exe), '/s', '/t', '0'],
                check=False,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
        return 'Shutting down Windows'
    raise ValueError(f'Unknown queue completion action: {action}')
