"""Offline project schedule persistence, lifecycle, and capture exclusion."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import patch

from grabber import GrabCancelled, GrabResult
from grabber_schedule import (
    GrabberProject, GrabberScheduler, end_capture, load_projects, save_project, try_begin_capture,
)


NOW = 2_000_000_000


class GrabberSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory(prefix='.grab-schedule-', dir=Path(__file__).parent)))
        self.path = self.directory / 'grabber-projects.json'
        self.scheduler = GrabberScheduler(self.directory)
        self.started = Event()
        self.release = Event()
        self.calls = []
        self.enterContext(patch('grabber_schedule.grab_site', side_effect=self.capture))

    def tearDown(self):
        self.scheduler.shutdown()
        self.release.set()
        self.finish()

    def capture(self, url, folder, *, depth, cancel_event):
        self.calls.append((url, folder, depth))
        self.started.set()
        while not self.release.wait(0.005):
            if cancel_event.is_set():
                raise GrabCancelled()
        if cancel_event.is_set():
            raise GrabCancelled()
        destination = Path(folder) / f'copy-{len(self.calls)}'
        destination.mkdir(parents=True)
        index = destination / 'index.html'
        index.write_text('<p>Complete offline copy</p>', encoding='utf-8')
        return GrabResult(destination, index, 1, 0, 0, False, index.stat().st_size)

    def project(self, name='Docs', **changes):
        values = dict(name=name, url='https://example.com/docs', depth=1,
                      folder=str(self.directory / 'copies'), due=NOW)
        values.update(changes)
        project = GrabberProject(**values)
        save_project(self.path, project)
        return project

    def finish(self):
        notices = []
        deadline = time.monotonic() + 3
        while self.scheduler.busy and time.monotonic() < deadline:
            notices.extend(self.scheduler.tick(now=NOW))
            time.sleep(0.005)
        self.assertFalse(self.scheduler.busy)
        return notices

    def test_legacy_projects_load_without_a_schedule(self):
        legacy = dict(name='Legacy', url='https://example.com/', depth=0, folder=str(self.directory))
        self.path.write_text(json.dumps([legacy]), encoding='utf-8')
        (project,) = load_projects(self.path)
        self.assertEqual((project.due, project.interval_minutes, project.last_run, project.last_copy),
                         (None, 0, None, ''))
        self.scheduler.tick(now=NOW)
        self.assertFalse(self.scheduler.busy)

    def test_once_run_claims_before_start_and_keeps_the_completed_copy(self):
        self.project()
        self.scheduler.tick(now=NOW - 1)
        self.assertFalse(self.scheduler.busy)
        self.scheduler.tick(now=NOW)
        self.assertTrue(self.started.wait(2))
        (claimed,) = load_projects(self.path)
        self.assertEqual((claimed.due, claimed.last_run), (None, NOW))
        self.assertEqual(self.calls, [('https://example.com/docs', str(self.directory / 'copies'), 1)])
        self.release.set()
        (notice,) = self.finish()
        (completed,) = load_projects(self.path)
        self.assertFalse(notice.error)
        self.assertTrue(Path(completed.last_copy).is_file())
        self.scheduler = GrabberScheduler(self.directory)
        self.scheduler.tick(now=NOW + 86_400)
        self.assertFalse(self.scheduler.busy)
        self.assertEqual(len(self.calls), 1)

    def test_overdue_repeat_coalesces_missed_runs_and_preserves_previous_copies(self):
        self.project(due=NOW - 86_400, interval_minutes=5)
        previous = self.directory / 'copies' / 'previous.html'
        previous.parent.mkdir()
        previous.write_text('keep the good copy', encoding='utf-8')
        self.scheduler.tick(now=NOW)
        self.assertTrue(self.started.wait(2))
        self.scheduler.tick(now=NOW + 1)
        self.assertEqual(len(self.calls), 1)
        (claimed,) = load_projects(self.path)
        self.assertEqual(claimed.due, NOW + 300)
        self.release.set()
        self.finish()
        self.scheduler.tick(now=NOW + 299)
        self.assertEqual(len(self.calls), 1)
        self.scheduler.tick(now=NOW + 300)
        self.finish()
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(previous.read_text(encoding='utf-8'), 'keep the good copy')
        self.assertTrue((previous.parent / 'copy-1' / 'index.html').is_file())
        self.assertTrue((previous.parent / 'copy-2' / 'index.html').is_file())

    def test_manual_capture_gate_defers_without_consuming_the_schedule(self):
        self.project()
        self.assertTrue(try_begin_capture())
        try:
            self.scheduler.tick(now=NOW)
            self.assertFalse(self.scheduler.busy)
            self.assertEqual(load_projects(self.path)[0].due, NOW)
        finally:
            end_capture()
        self.scheduler.tick(now=NOW)
        self.assertTrue(self.started.wait(2))
        self.assertFalse(try_begin_capture())
        self.release.set()
        self.finish()
        self.assertTrue(try_begin_capture())
        end_capture()

    def test_shutdown_cancels_without_starting_another_due_project(self):
        self.project('First', interval_minutes=5)
        self.project('Second')
        self.scheduler.tick(now=NOW)
        self.assertTrue(self.started.wait(2))
        self.scheduler.shutdown()
        (notice,) = self.finish()
        self.assertTrue(notice.cancelled)
        self.assertFalse((self.directory / 'copies').exists())
        projects = {item.name: item for item in load_projects(self.path)}
        self.assertEqual(projects['Second'].due, NOW)
        self.assertIn('cancelled', projects['First'].last_error)
        self.scheduler.tick(now=NOW + 1000)
        self.assertEqual(len(self.calls), 1)

    def test_failure_keeps_previous_copy_and_waits_until_next_interval(self):
        previous = self.directory / 'previous.html'
        previous.write_text('preserved', encoding='utf-8')
        self.project(interval_minutes=5, last_copy=str(previous))
        with patch('grabber_schedule.grab_site', side_effect=ValueError('Site is unavailable.')):
            self.scheduler.tick(now=NOW)
            (notice,) = self.finish()
        (project,) = load_projects(self.path)
        self.assertEqual((project.due, project.last_copy, project.last_error),
                         (NOW + 300, str(previous), 'Site is unavailable.'))
        self.assertEqual(previous.read_text(encoding='utf-8'), 'preserved')
        self.assertEqual(notice.error, 'Site is unavailable.')

    def test_completion_preserves_schedule_edits_made_during_capture(self):
        project = self.project()
        self.scheduler.tick(now=NOW)
        self.assertTrue(self.started.wait(2))
        save_project(self.path, replace(project, due=NOW + 3600, interval_minutes=60), preserve_history=True)
        self.release.set()
        self.finish()
        (updated,) = load_projects(self.path)
        self.assertEqual((updated.due, updated.interval_minutes, updated.last_run), (NOW + 3600, 60, NOW))
        self.assertTrue(Path(updated.last_copy).is_file())

    def test_corrupt_schedule_and_storage_failure_never_start_a_capture(self):
        original = b'[{"invalid": true}]'
        self.path.write_bytes(original)
        self.scheduler.tick(now=NOW)
        self.assertFalse(self.scheduler.busy)
        self.assertTrue(self.scheduler.error)
        self.assertEqual(self.path.read_bytes(), original)
        self.path.unlink()
        self.project()
        with patch('grabber_schedule._write_projects', side_effect=OSError('read only')):
            self.scheduler.tick(now=NOW)
        self.assertFalse(self.scheduler.busy)
        self.assertEqual(load_projects(self.path)[0].due, NOW)
        self.assertEqual(self.calls, [])
        self.assertTrue(try_begin_capture())
        end_capture()

    def test_schedule_validation_rejects_unbounded_or_invalid_values(self):
        project = self.project(due=None)
        for changes in ({'due': float('nan')}, {'interval_minutes': 1}, {'interval_minutes': True},
                        {'last_run': -1}, {'depth': 4}, {'url': 'file:///private'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                save_project(self.path, replace(project, **changes))
        self.assertEqual(load_projects(self.path), [project])

    def test_worker_start_failure_preserves_the_due_schedule(self):
        project = self.project()
        with patch('grabber_schedule.Thread.start', side_effect=RuntimeError('worker unavailable')):
            self.scheduler.tick(now=NOW)
        self.assertFalse(self.scheduler.busy)
        self.assertEqual(load_projects(self.path), [project])
        self.assertIn('worker unavailable', self.scheduler.error)
        self.assertTrue(try_begin_capture())
        end_capture()


if __name__ == '__main__':
    unittest.main()
