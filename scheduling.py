"""Recurring download queue windows in the local wall clock."""

from dataclasses import dataclass
from datetime import datetime
import ntpath


EVERY_DAY = tuple(range(7))
MAX_QUEUE_CONCURRENT = 12
MAX_QUEUE_RETRIES = 10
MAX_SYNC_MINUTES = 10_080
MINUTES_PER_DAY = 24 * 60
QUEUE_COMPLETION_ACTIONS = {
    'none': 'Do nothing', 'notify': 'Show a queue alert', 'open': 'Open a file or program',
    'exit': 'Exit VeloGet', 'shutdown': 'Shut down Windows',
}


@dataclass(frozen=True)
class QueueSchedule:
    days: tuple[int, ...] = EVERY_DAY
    start: int = 0
    end: int = 0
    concurrent: int = 1
    retry_limit: int = 3
    sync_minutes: int = 0
    completion_action: str = 'none'
    completion_path: str = ''

    def __post_init__(self):
        if not self.days or any(type(day) is not int or day not in EVERY_DAY for day in self.days):
            raise ValueError('Choose at least one day of the week.')
        if any(type(minute) is not int or not 0 <= minute < MINUTES_PER_DAY
               for minute in (self.start, self.end)):
            raise ValueError('Choose valid start and end times.')
        if type(self.concurrent) is not int or not 1 <= self.concurrent <= MAX_QUEUE_CONCURRENT:
            raise ValueError(f'Choose a simultaneous download limit from 1 to {MAX_QUEUE_CONCURRENT}.')
        if type(self.retry_limit) is not int or not 0 <= self.retry_limit <= MAX_QUEUE_RETRIES:
            raise ValueError(f'Choose an automatic retry limit from 0 to {MAX_QUEUE_RETRIES}.')
        if type(self.sync_minutes) is not int or not 0 <= self.sync_minutes <= MAX_SYNC_MINUTES:
            raise ValueError(f'Choose a refresh interval from 0 to {MAX_SYNC_MINUTES} minutes.')
        if not isinstance(self.completion_action, str) or self.completion_action not in QUEUE_COMPLETION_ACTIONS:
            raise ValueError('Choose a valid queue completion action.')
        if self.completion_action == 'open':
            path = self.completion_path
            drive, _ = ntpath.splitdrive(path) if isinstance(path, str) else ('', '')
            if (not isinstance(path, str) or len(path) > 8_192 or not ntpath.isabs(path)
                    or path.startswith('\\\\')
                    or not (len(drive) == 2 and drive[0].isalpha() and drive[1] == ':')
                    or any(ord(char) < 32 or ord(char) == 127 for char in path)):
                raise ValueError('Choose a local drive path for the file or program to open.')
        else:
            object.__setattr__(self, 'completion_path', '')
        object.__setattr__(self, 'days', tuple(sorted(set(self.days))))

    def is_open(self, when: datetime) -> bool:
        day = when.weekday()
        minute = when.hour * 60 + when.minute
        if self.start < self.end:
            return day in self.days and self.start <= minute < self.end
        return ((day in self.days and minute >= self.start)
                or ((day - 1) % 7 in self.days and minute < self.end))


def load_queue_schedules(value: object) -> dict[str, QueueSchedule]:
    schedules = {}
    if isinstance(value, dict):
        for queue, rule in value.items():
            if not isinstance(queue, str) or not queue.strip():
                continue
            try:
                schedules[queue] = QueueSchedule(**{key: rule[key] for key in QueueSchedule.__dataclass_fields__
                                                    if key in rule}) if isinstance(rule, dict) else QueueSchedule(**rule)
            except (TypeError, ValueError):
                continue
    return schedules
