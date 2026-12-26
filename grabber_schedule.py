"""Persisted, nonoverlapping schedules for bounded offline site snapshots."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime
import json
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
from tempfile import NamedTemporaryFile
from threading import Event, Lock, RLock, Thread
import time

from grabber import GrabCancelled, GrabResult, MAX_DEPTH, grab_site, validate_site_url
from grabber_rules import GrabRules
from scheduling import MINUTES_PER_DAY


MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 365 * 24 * 60
_PROJECT_LOCK = RLock()
_CAPTURE_LOCK = Lock()


@dataclass(frozen=True)
class GrabberProject:
    name: str
    url: str
    depth: int
    folder: str
    due: float | None = None
    interval_minutes: int = 0
    last_run: float | None = None
    last_copy: str = ''
    last_error: str = ''
    rules: GrabRules = GrabRules()
    synchronize: bool = False
    window_start: int | None = None
    window_end: int | None = None

    def is_open(self, now):
        if self.window_start is None or self.window_start == self.window_end:
            return True
        when = datetime.fromtimestamp(now)
        minute = when.hour * 60 + when.minute
        if self.window_start < self.window_end:
            return self.window_start <= minute < self.window_end
        return minute >= self.window_start or minute < self.window_end

    def capture_options(self):
        options = {'depth': self.depth}
        if self.rules != GrabRules():
            options['rules'] = self.rules
        if self.synchronize:
            options.update(synchronize=True, previous_copy=self.last_copy or None)
        return options

    def capture_identity(self):
        return self.url, self.folder, self.depth, self.rules, self.synchronize


def _timestamp(value):
    return value is None or (type(value) in (int, float) and math.isfinite(value) and value > 0)


def _validated_project(value):
    if not isinstance(value, dict):
        raise ValueError('Invalid project data.')
    name, url, depth, folder = (value.get(key) for key in ('name', 'url', 'depth', 'folder'))
    due, interval, last_run = value.get('due'), value.get('interval_minutes', 0), value.get('last_run')
    last_copy, last_error = value.get('last_copy', ''), value.get('last_error', '')
    synchronize = value.get('synchronize', False)
    window_start, window_end = value.get('window_start'), value.get('window_end')
    if not (isinstance(name, str) and 0 < len(name.strip()) <= 64 and isinstance(url, str)
            and isinstance(folder, str) and 0 < len(folder.strip()) <= 8_192
            and not folder.strip().startswith('\\\\')
            and not any(ord(ch) < 32 or ord(ch) == 127 for ch in folder)
            and type(depth) is int and 0 <= depth <= MAX_DEPTH
            and _timestamp(due) and _timestamp(last_run) and type(interval) is int
            and (interval == 0 or MIN_INTERVAL_MINUTES <= interval <= MAX_INTERVAL_MINUTES)
            and isinstance(last_copy, str) and len(last_copy) <= 16_384
            and isinstance(last_error, str) and len(last_error) <= 400 and type(synchronize) is bool
            and ((window_start is None and window_end is None)
                 or all(type(minute) is int and 0 <= minute < MINUTES_PER_DAY
                        for minute in (window_start, window_end)))):
        raise ValueError('Invalid project data or schedule.')
    raw_rules = value.get('rules', {})
    if not isinstance(raw_rules, dict):
        raise ValueError('Invalid project filters.')
    rules = GrabRules(**{key: raw_rules[key] for key in GrabRules.__dataclass_fields__ if key in raw_rules})
    return GrabberProject(name, validate_site_url(url), depth, folder, due, interval, last_run, last_copy, last_error,
                          rules, synchronize, window_start, window_end)


def load_projects(path):
    with _PROJECT_LOCK:
        target = Path(path)
        if target.is_symlink() or target.is_junction():
            raise ValueError('Project storage cannot be a symbolic link or junction.')
        try:
            with target.open('rb') as stream:
                data = stream.read(1024 * 1024 + 1)
        except FileNotFoundError:
            return []
        if len(data) > 1024 * 1024:
            raise ValueError('Project data is too large.')
        values = json.loads(data)
        if not isinstance(values, list) or len(values) > 100:
            raise ValueError('Invalid project list.')
        projects = [_validated_project(value) for value in values]
        if len({project.name for project in projects}) != len(projects):
            raise ValueError('Project names must be unique.')
        return projects


def _write_projects(path, projects):
    if len(projects) > 100:
        raise ValueError('The project limit has been reached.')
    stored = json.dumps([asdict(_validated_project(asdict(item))) for item in projects],
                        ensure_ascii=False, indent=2)
    if len(stored.encode('utf-8')) > 1024 * 1024:
        raise ValueError('The project storage limit has been reached.')
    path = Path(path)
    if path.is_symlink() or path.is_junction() or path.parent.is_symlink() or path.parent.is_junction():
        raise ValueError('Project storage cannot be a symbolic link or junction.')
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile('w', encoding='utf-8', prefix='.wayline-projects-',
                                dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(stored + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def save_project(path, project, *, preserve_history=False):
    with _PROJECT_LOCK:
        projects = {previous.name: previous for previous in load_projects(path)}
        previous = projects.get(project.name)
        if preserve_history and previous is not None:
            project = replace(project, last_run=previous.last_run, last_copy=previous.last_copy,
                              last_error=previous.last_error)
        projects[project.name] = project
        _write_projects(path, list(projects.values()))
        return list(projects.values())


def record_manual_copy(path, project, index):
    with _PROJECT_LOCK:
        projects = load_projects(path)
        for position, current in enumerate(projects):
            if current.name == project.name and current.capture_identity() == project.capture_identity():
                projects[position] = replace(current, last_copy=str(index))
                _write_projects(path, projects)
                return projects
    return None


def try_begin_capture():
    """Reserve the single capture slot shared by manual and scheduled runs."""
    return _CAPTURE_LOCK.acquire(blocking=False)


def end_capture():
    _CAPTURE_LOCK.release()


@dataclass(frozen=True)
class GrabberRun:
    project: str
    started: float
    finished: float
    result: GrabResult | None = None
    error: str = ''
    cancelled: bool = False


class GrabberScheduler:
    def __init__(self, project_directory):
        self.path = Path(project_directory) / 'grabber-projects.json'
        self.error = ''
        self._thread = None
        self._cancel = Event()
        self._messages = SimpleQueue()
        self._closing = False
        self._next_scan = 0.0
        self._active = None
        self._window_stop = False

    @property
    def busy(self):
        return self._thread is not None

    def _capture(self, project, started):
        result, error, cancelled = None, '', False
        try:
            result = grab_site(project.url, project.folder, cancel_event=self._cancel, **project.capture_options())
        except GrabCancelled:
            cancelled = True
            error = 'Scheduled capture cancelled.'
        except Exception as exc:
            error = ' '.join(str(exc).split())[:400] or 'The scheduled offline copy could not be saved.'
        finally:
            end_capture()
            self._messages.put(GrabberRun(project.name, started, time.time(), result, error, cancelled))

    def tick(self, now=None):
        """Drain completed runs and start at most one due project, without waiting."""
        notices = []
        explicit_time = now is not None
        now = time.time() if now is None else now
        if not _timestamp(now):
            raise ValueError('Choose a valid current time.')
        if self._active is not None and not self._active.is_open(now) and not self._closing:
            self._window_stop = True
            self._cancel.set()
        while True:
            try:
                notice = self._messages.get_nowait()
            except Empty:
                break
            self._thread = None
            try:
                with _PROJECT_LOCK:
                    projects = load_projects(self.path)
                    for index, project in enumerate(projects):
                        if (project.name != notice.project or project.last_run != notice.started
                                or project.capture_identity() != self._active.capture_identity()):
                            continue
                        window_stop = self._window_stop and notice.cancelled
                        due = (now if window_stop and not project.interval_minutes and project.due is None
                               else project.due)
                        projects[index] = replace(project, due=due,
                                                  last_copy=str(notice.result.index) if notice.result else project.last_copy,
                                                  last_error='Paused at the end of the project window.' if window_stop else notice.error)
                        _write_projects(self.path, projects)
                        break
            except (OSError, ValueError) as exc:
                self.error = f'Could not record the scheduled capture result: {exc}'
            self._active = None
            self._window_stop = False
            notices.append(notice)
        if self._closing or self.busy:
            return notices
        clock = time.monotonic()
        if not explicit_time and clock < self._next_scan:
            return notices
        self._next_scan = clock + 1
        if not try_begin_capture():
            return notices
        try:
            with _PROJECT_LOCK:
                projects = load_projects(self.path)
                due = sorted((project for project in projects
                              if project.due is not None and project.due <= now and project.is_open(now)),
                             key=lambda project: (project.due, project.name.casefold()))
                if not due:
                    return notices
                project = due[0]
                # Claim before starting: once-only work cannot replay after a crash;
                # overdue repeat intervals coalesce to a single bounded run.
                claimed = replace(project, due=now + project.interval_minutes * 60 if project.interval_minutes else None,
                                  last_run=now, last_error='')
                self._cancel = Event()
                self._active = claimed
                self._thread = Thread(target=self._capture, args=(claimed, now), name='wayline-scheduled-grab', daemon=True)
                _write_projects(self.path, [claimed if item.name == project.name else item for item in projects])
                try:
                    self._thread.start()
                except RuntimeError:
                    _write_projects(self.path, projects)
                    raise
            self.error = ''
        except (OSError, ValueError, RuntimeError) as exc:
            self._thread = None
            self._active = None
            self._window_stop = False
            self.error = f'Could not start the scheduled capture: {exc}'
        finally:
            if not self.busy:
                end_capture()
        return notices

    def shutdown(self):
        """Stop accepting work and request cancellation; keep ticking until idle."""
        self._closing = True
        self._cancel.set()
