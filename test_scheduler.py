"""Queue scheduler boundary and transfer-state regressions."""

from datetime import datetime
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import URLError

from manager import Manager, Worker
from scheduling import QueueSchedule, load_queue_schedules
from test_manager import ControlledDownloads


class QueueWindowTests(unittest.TestCase):
    def test_weekday_start_is_inclusive_and_end_is_exclusive(self):
        window = QueueSchedule((0,), 9 * 60, 10 * 60)
        self.assertFalse(window.is_open(datetime(2026, 11, 23, 8, 59, 59)))
        self.assertTrue(window.is_open(datetime(2026, 11, 23, 9)))
        self.assertTrue(window.is_open(datetime(2026, 11, 23, 9, 59, 59)))
        self.assertFalse(window.is_open(datetime(2026, 11, 23, 10)))
        self.assertFalse(window.is_open(datetime(2026, 11, 24, 9)))

    def test_overnight_uses_the_start_weekday_and_wraps_the_week(self):
        window = QueueSchedule((6,), 22 * 60, 15)
        self.assertFalse(window.is_open(datetime(2026, 11, 22, 21, 59)))
        self.assertTrue(window.is_open(datetime(2026, 11, 22, 22)))
        self.assertTrue(window.is_open(datetime(2026, 11, 23, 0)))
        self.assertFalse(window.is_open(datetime(2026, 11, 23, 0, 15)))
        self.assertFalse(window.is_open(datetime(2026, 11, 24, 0)))

    def test_midnight_end_and_matching_times(self):
        sunday = datetime(2026, 11, 22, 23, 59)
        monday = datetime(2026, 11, 23, 0)
        for start in (0, 22 * 60):
            window = QueueSchedule((6,), start, 0)
            self.assertTrue(window.is_open(sunday))
            self.assertFalse(window.is_open(monday))
        self.assertTrue(QueueSchedule().is_open(monday))

    def test_invalid_rules_leave_valid_rules_available(self):
        schedules = load_queue_schedules({
            'Night': {'days': [6, 0], 'start': 1320, 'end': 360, 'concurrent': 2},
            'Missing days': {'days': []},
            'Bad limit': {'concurrent': 0},
            'Bad retry limit': {'retry_limit': 11},
        })
        self.assertEqual(schedules, {'Night': QueueSchedule((0, 6), 1320, 360, 2)})

    def test_retry_limits_are_bounded_and_legacy_rules_get_the_default(self):
        for limit in (-1, 11, True, 1.5):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                QueueSchedule(retry_limit=limit)
        self.assertEqual(load_queue_schedules({'Legacy': {'concurrent': 2}})['Legacy'].retry_limit, 3)
        self.assertEqual(QueueSchedule(retry_limit=0).retry_limit, 0)


class QueueSchedulerTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix='.scheduler-test-', dir=Path(__file__).parent))
        self.state = Path(directory) / 'state'
        self.manager = Manager(self.state)
        self.manager.settings.folder = str(Path(directory) / 'downloads')
        self.manager.settings.queue_schedules['Night'] = QueueSchedule(start=9 * 60, end=10 * 60)
        self.downloads = ControlledDownloads()
        self.enterContext(patch('manager.run_download', side_effect=self.downloads))
        self.enterContext(patch('manager.time.time', side_effect=lambda: self.now))
        self.set_clock(8)

    def tearDown(self):
        try:
            if self.manager.busy:
                self.manager.begin_close()
                self.tick_until(lambda: not self.manager.busy)
        finally:
            self.manager.close()

    def set_clock(self, hour, minute=0, *, day=23):
        self.now = datetime(2026, 11, day, hour, minute).timestamp()

    def add(self, filename, queue='Night', **kwargs):
        return self.manager.add(['https://example.invalid/' + filename], queue=queue, **kwargs)[0]

    def expect_attempt(self, job):
        attempt = self.downloads.attempts.get(timeout=5)
        self.assertEqual(attempt.target, Path(job.target))
        return attempt

    def tick_until(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.manager.tick()
            if predicate():
                return
            time.sleep(0.01)
        self.fail(f'Queue did not reach the expected state: '
                  f'{[(job.name, job.status) for job in self.manager.jobs.values()]}')

    def partial(self, job):
        target = Path(job.target)
        file = target.with_name(f'.{target.name}.wayline-part') / 'part-00.bin'
        file.parent.mkdir()
        file.write_bytes(b'partial bytes')
        return file

    def test_window_respects_caps_and_preserves_partial_until_next_start(self):
        self.manager.settings.concurrent = 2
        first = self.add('first.bin')
        second = self.add('second.bin')
        other = self.add('other.bin', queue='Main')
        extra = self.add('extra.bin', queue='Main')
        partial = self.partial(first)
        self.manager.tick()
        attempts = [self.downloads.attempts.get(timeout=5) for _ in range(2)]
        by_target = {attempt.target: attempt for attempt in attempts}
        self.assertEqual(set(by_target), {Path(other.target), Path(extra.target)})
        self.assertEqual(first.status, 'Queued')

        self.set_clock(9)
        by_target[Path(other.target)].release.set()
        self.tick_until(lambda: first.status == 'Downloading')
        self.expect_attempt(first)
        self.assertEqual(second.status, 'Queued')

        self.set_clock(10)
        self.tick_until(lambda: first.status == 'Queued')
        self.assertEqual(partial.read_bytes(), b'partial bytes')
        self.assertEqual(extra.status, 'Downloading')

        self.set_clock(9, day=24)
        self.manager.tick()
        self.expect_attempt(first)
        self.assertEqual(second.status, 'Queued')

    def test_queue_hold_and_individual_due_time_gate_window_starts(self):
        self.manager.toggle_queue('Night')
        self.set_clock(9, 5)
        job = self.add('held-then-due.bin', due=self.now + 20 * 60)
        self.manager.tick()
        self.assertEqual(job.status, 'Scheduled')
        self.set_clock(9, 25)
        self.manager.tick()
        self.assertEqual(job.status, 'Queued')
        self.assertFalse(self.manager.busy)
        self.manager.toggle_queue('Night')
        self.manager.tick()
        self.expect_attempt(job)

    def test_user_pause_and_cancel_win_over_window_stop(self):
        self.manager.settings.queue_schedules['Night'] = QueueSchedule(start=9 * 60, end=10 * 60, concurrent=2)
        first = self.add('first.bin')
        second = self.add('second.bin')
        kept, discarded = self.partial(first), self.partial(second)
        self.set_clock(9)
        self.manager.tick()
        targets = {self.downloads.attempts.get(timeout=5).target for _ in range(2)}
        self.assertEqual(targets, {Path(first.target), Path(second.target)})

        self.set_clock(10)
        self.manager.tick()
        self.assertEqual((first.status, second.status), ('Pausing', 'Pausing'))
        self.manager.pause([first])
        self.manager.cancel([second])
        self.tick_until(lambda: not self.manager.busy)
        self.assertEqual((first.status, second.status), ('Paused', 'Cancelled'))
        self.assertTrue(kept.is_file())
        self.assertFalse(discarded.exists())
        self.set_clock(9, day=24)
        self.manager.tick()
        self.assertFalse(self.manager.busy)

    def test_interrupted_window_stop_reloads_to_resume_when_open(self):
        job = self.add('restart.bin')
        self.set_clock(9)
        self.manager.tick()
        self.expect_attempt(job)
        self.set_clock(10)
        self.manager.tick()
        self.assertTrue(job.window_paused)
        self.manager.close()

        self.manager = Manager(self.state)
        restored = self.manager.jobs[job.id]
        self.assertEqual(restored.status, 'Queued')
        self.assertFalse(restored.window_paused)
        self.assertEqual(self.manager.settings.queue_schedules, {'Night': QueueSchedule(start=9 * 60, end=10 * 60)})
        self.manager.tick()
        self.assertFalse(self.manager.busy)
        self.set_clock(9, day=24)
        self.manager.tick()
        self.expect_attempt(restored)

    def test_queue_retry_limit_and_closed_window_gate_retry_dispatch(self):
        from threading import Event
        self.manager.settings.queue_schedules['Night'] = QueueSchedule(start=9 * 60, end=10 * 60, retry_limit=1)
        self.set_clock(9, 59)
        job = self.add('retry-window.bin')
        self.manager._workers[job.id] = Worker(Event(), time.monotonic())
        self.manager._events.put((job.id, 'Failed', str(URLError('outage')), True))
        self.manager.tick()
        self.assertEqual((job.status, job.retry_count, job.due), ('Scheduled', 1, self.now + 30))
        self.set_clock(10)
        self.manager.tick()
        self.assertEqual(job.status, 'Queued')
        self.assertFalse(self.manager.busy)
        self.set_clock(9, day=24)
        self.manager.tick()
        self.expect_attempt(job)
        self.manager.pause([job])
        self.tick_until(lambda: job.status == 'Paused')
        self.manager._workers[job.id] = Worker(Event(), time.monotonic())
        self.manager._events.put((job.id, 'Failed', 'outage persists', True))
        self.manager.tick()
        self.assertEqual((job.status, job.retry_count), ('Failed', 1))
        self.manager.settings.queue_schedules['Night'] = QueueSchedule(retry_limit=0)
        no_retry = self.add('no-retry.bin')
        self.manager._workers[no_retry.id] = Worker(Event(), time.monotonic())
        self.manager._events.put((no_retry.id, 'Failed', 'outage', True))
        self.manager.tick()
        self.assertEqual((no_retry.status, no_retry.retry_count), ('Failed', 0))


if __name__ == '__main__':
    unittest.main()
