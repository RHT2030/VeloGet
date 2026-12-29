"""Queue and transfer integration tests using deterministic workers and loopback."""

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import ntpath
import os
from pathlib import Path
from queue import Queue
import tempfile
from threading import Event, Thread, current_thread
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from categories import CategoryRule
from manager import AWAITING_BROWSER, DuplicateDownload, Manager, Worker, filename_for
from scheduling import QueueSchedule
from transfer import DownloadOptions, DownloadPaused


PAYLOAD = b"Wayline manager integration fixture\n" * 1024
BASE_URL = "https://example.invalid/"


@dataclass
class TransferAttempt:
    target: Path
    options: DownloadOptions
    release: Event = field(default_factory=Event)


class ControlledDownloads:
    def __init__(self):
        self.attempts = Queue()

    def __call__(self, _url, target, options, stop, progress):
        attempt = TransferAttempt(target, options)
        progress(32, len(PAYLOAD))
        self.attempts.put(attempt)
        while not attempt.release.wait(0.01):
            if stop.is_set():
                raise DownloadPaused()
        if stop.is_set():
            raise DownloadPaused()
        target.write_bytes(PAYLOAD)
        progress(len(PAYLOAD), len(PAYLOAD))


class DownloadHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.end_headers()
        self.wfile.write(PAYLOAD)


class ManagerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix=".manager-test-", dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "state"
        self.destination = Path(temp.name) / "downloads"
        self.manager = Manager(self.directory)
        self.manager.settings.folder = str(self.destination)

    def tearDown(self):
        try:
            if self.manager.busy:
                self.manager.begin_close()
                self.tick_until(lambda: not self.manager.busy)
        finally:
            self.manager.close()

    def tick_until(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            completed = self.manager.tick()
            if predicate():
                return completed
            time.sleep(0.01)
        self.fail(f"Queue did not reach the expected state: "
                  f"{[(job.name, job.status) for job in self.manager.jobs.values()]}")

    def add(self, name, **kwargs):
        return self.manager.add([BASE_URL + name], **kwargs)[0]

    def reopen(self):
        self.manager.close()
        self.manager = Manager(self.directory)

    def test_newer_forced_save_supersedes_waiting_background_save(self):
        waiting, release, finished = Event(), Event(), Event()
        lock = self.manager._write_lock
        owner = current_thread()

        class DelayedWriter:
            def __enter__(self):
                if current_thread() is not owner:
                    waiting.set()
                    release.wait(5)
                lock.acquire()

            def __exit__(self, *_):
                lock.release()
                if current_thread() is not owner:
                    finished.set()

        self.manager._write_lock = DelayedWriter()
        self.manager._dirty = True
        self.manager.save()
        try:
            self.assertTrue(waiting.wait(3))
            job = self.add('newer.zip', hold=True)
        finally:
            release.set()
        self.assertTrue(finished.wait(3))
        self.reopen()
        self.assertIn(job.id, self.manager.jobs)

    def test_batch_reserves_existing_and_duplicate_targets(self):
        from queue_io import QueueEntry
        self.add('data.zip', hold=True)
        (self.destination / 'data (2).zip').touch()
        jobs = self.manager.add([BASE_URL + f'{i}/data.zip' for i in range(3)], hold=True)
        self.assertEqual([j.name for j in jobs], ['data (3).zip', 'data (4).zip', 'data (5).zip'])
        jobs = self.manager.import_entries([QueueEntry(BASE_URL + str(i), 'data.zip', hold=True) for i in range(2)])
        self.assertEqual([j.name for j in jobs], ['data (6).zip', 'data (7).zip'])

    def test_individual_limits_and_replacement_url_survive_restart(self):
        job = self.add('old.bin', hold=True, username='alice', password='secret')
        other = self.add('other.bin', hold=True)
        self.manager.settings.limit_kib = 85
        job.speed_limit_kib = 12
        self.manager.change_address(job, BASE_URL + 'new.bin')
        self.assertNotIn(job.id, self.manager._credentials)
        self.assertEqual(job.name, 'old.bin')
        self.reopen()
        self.assertEqual(self.manager.effective_limit(self.manager.jobs[job.id]), 12)
        self.assertEqual(self.manager.effective_limit(self.manager.jobs[other.id]), 85)
        self.assertEqual(self.manager.jobs[job.id].url, BASE_URL + 'new.bin')

    def controlled_downloads(self):
        downloads = ControlledDownloads()
        self.enterContext(patch("manager.run_download", side_effect=downloads))
        return downloads

    def assert_attempt(self, downloads, job):
        attempt = downloads.attempts.get(timeout=5)
        self.assertEqual(attempt.target, Path(job.target))
        return attempt

    def partial_path(self, job, name):
        target = Path(job.target)
        partial = target.with_name(f".{target.name}.wayline-part") / name
        partial.parent.mkdir()
        partial.write_bytes(b"keep these bytes")
        return partial

    def test_global_limit_dispatches_jobs_in_order_across_named_queues(self):
        self.manager.settings.concurrent = 2
        first = self.add("one.bin", queue=" Research ")
        second = self.add("two.bin", queue="Other")
        third = self.add("three.bin", queue="Research")
        fourth = self.add("four.bin", queue="")
        self.assertEqual([job.queue for job in self.manager.jobs.values()],
                         ["Research", "Other", "Research", "Main"])

        downloads = self.controlled_downloads()
        self.manager.tick()
        initial = [downloads.attempts.get(timeout=5) for _ in range(2)]
        self.assertEqual({attempt.target for attempt in initial}, {Path(first.target), Path(second.target)})
        self.assertEqual((third.status, fourth.status), ("Queued", "Queued"))

        initial[0].release.set()
        self.tick_until(lambda: third.status == "Downloading")
        self.assertEqual(fourth.status, "Queued")
        third_attempt = self.assert_attempt(downloads, third)

        third_attempt.release.set()
        self.tick_until(lambda: fourth.status == "Downloading")
        self.assert_attempt(downloads, fourth).release.set()
        initial[1].release.set()
        self.tick_until(lambda: not self.manager.busy)
        self.assertTrue(all(job.status == "Completed" for job in self.manager.jobs.values()))

    def test_schedule_respects_global_pause_and_separate_held_state(self):
        now = 2_000_000_000
        self.manager.settings.queue_paused = True
        downloads = self.controlled_downloads()
        with patch("manager.time.time", return_value=now):
            scheduled = self.add("scheduled.bin", due=now + 10)
            held = self.add("held.bin", hold=True)
            self.manager.tick()
            self.assertEqual((scheduled.status, scheduled.due), ("Scheduled", now + 10))

        self.reopen()
        scheduled = self.manager.jobs[scheduled.id]
        held = self.manager.jobs[held.id]
        self.assertTrue(self.manager.settings.queue_paused)
        with patch("manager.time.time", return_value=now + 10):
            self.manager.tick()
            self.assertEqual((scheduled.status, scheduled.due), ("Queued", None))
            self.assertEqual(held.status, "Held")
            self.assertFalse(self.manager.busy)
            self.manager.settings.queue_paused = False
            self.manager.tick()
        self.assert_attempt(downloads, scheduled).release.set()
        self.tick_until(lambda: scheduled.status == "Completed")
        self.assertEqual(held.status, "Held")

    def test_pause_and_reload_preserve_job_without_saving_credentials(self):
        user, password = "fixture-session-user", "fixture-session-password"
        self.manager.settings.connections = 7
        job = self.add("archive.zip", queue="Deliveries", username=user, password=password)
        job_id = job.id
        downloads = self.controlled_downloads()
        self.manager.tick()
        first = self.assert_attempt(downloads, job)
        self.assertEqual((first.options.username, first.options.password), (user, password))
        self.manager.pause([job])
        self.assertEqual(job.status, "Pausing")
        self.tick_until(lambda: job.status == "Paused")
        self.assertEqual((job.received, job.total), (32, len(PAYLOAD)))
        self.reopen()
        saved = self.manager.state_file.read_text(encoding="utf-8")
        for credential in (user, password):
            self.assertNotIn(credential, saved)

        restored = self.manager.jobs[job_id]
        self.assertEqual((restored.status, restored.queue, restored.category, restored.received),
                         ("Paused", "Deliveries", "Archives", 32))
        self.manager.resume([restored])
        self.manager.tick()
        resumed = self.assert_attempt(downloads, restored)
        self.assertEqual((resumed.options.username, resumed.options.password), ("", ""))
        self.assertEqual(resumed.options.connections, 7)
        resumed.release.set()
        self.tick_until(lambda: restored.status == "Completed")
        self.assertEqual(Path(restored.target).read_bytes(), PAYLOAD)

    def test_active_cancel_cleans_partial_and_allows_next_job_to_start(self):
        self.manager.settings.concurrent = 1
        cancelled = self.add("cancelled.bin")
        following = self.add("following.bin")
        partial = self.partial_path(cancelled, "part-00.bin")
        downloads = self.controlled_downloads()
        self.manager.tick()
        self.assert_attempt(downloads, cancelled)
        self.manager.remove([cancelled])
        self.assertIn(cancelled.id, self.manager.jobs)
        self.manager.cancel([cancelled])
        self.assertEqual(cancelled.status, "Cancelling")
        self.tick_until(lambda: following.status == "Downloading")
        self.assertEqual((cancelled.status, cancelled.received, cancelled.total), ("Cancelled", 0, None))
        self.assertFalse(partial.parent.exists())
        self.assert_attempt(downloads, following).release.set()
        self.tick_until(lambda: following.status == "Completed")

        self.manager.cancel([following])
        self.assertEqual(following.status, "Completed")
        self.manager.remove([following])
        self.assertNotIn(following.id, self.manager.jobs)
        self.assertEqual(Path(following.target).read_bytes(), PAYLOAD)

    def test_cleanup_failure_keeps_data_and_allows_cancellation_retry(self):
        job = self.add("unrecognized.bin", hold=True)
        unrelated = self.partial_path(job, "unrecognized.txt")
        self.manager.cancel([job])
        self.assertEqual(job.status, "Failed")
        self.assertIn("cleanup failed", job.error.lower())
        self.assertEqual(unrelated.read_bytes(), b"keep these bytes")
        unrelated.unlink()
        self.manager.cancel([job])
        self.assertEqual(job.status, "Cancelled")
        self.assertFalse(unrelated.parent.exists())

    def test_recovery_preserves_other_jobs_after_interrupted_cleanup(self):
        downloading = self.add("interrupted.bin", queue="Research")
        cancelled = self.add("cancelled.bin")
        cannot_cancel = self.add("unrecognized.bin")
        downloading.status = "Downloading"
        cancelled.status = cannot_cancel.status = "Cancelling"
        partial = self.partial_path(cancelled, "part-00.bin")
        unrelated = self.partial_path(cannot_cancel, "unrecognized.txt")
        self.manager.changed()
        self.reopen()
        self.assertEqual(self.manager.jobs[downloading.id].status, "Paused")
        self.assertEqual(self.manager.jobs[downloading.id].queue, "Research")
        self.assertEqual(self.manager.jobs[cancelled.id].status, "Cancelled")
        self.assertEqual(self.manager.jobs[cannot_cancel.id].status, "Failed")
        self.assertFalse(partial.exists())
        self.assertTrue(unrelated.exists())

    def test_corrupt_queue_is_saved_as_recovery_copy(self):
        broken = b'{"settings":'
        self.manager.state_file.write_bytes(broken)
        self.reopen()
        self.assertEqual(self.manager.jobs, {})
        (recovery,) = self.directory.glob("queue-recovery-*.json")
        self.assertEqual(recovery.read_bytes(), broken)
        self.assertIn(str(recovery), self.manager.saved_error)
        self.add("replacement.bin", folder=str(self.destination))
        with self.manager.state_file.open(encoding="utf-8") as stream:
            self.assertEqual(len(json.load(stream)["jobs"]), 1)

    def test_invalid_batch_is_atomic_and_file_names_stay_in_destination(self):
        for invalid in ("file:///C:/example", "https://username:password@example.invalid/a",
                        "https://example.invalid:0/", "https://example.invalid/a\nb"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.manager.add([BASE_URL + "ok.bin", invalid])
        self.assertEqual(self.manager.jobs, {})
        self.assertFalse(self.destination.exists())
        self.assertFalse(self.manager.state_file.exists())

        self.destination.mkdir()
        existing = self.destination / "invoice.pdf"
        existing.write_bytes(b"existing file")
        urls = [BASE_URL + "invoice.pdf#screen", BASE_URL + "invoice.pdf", BASE_URL + "invoice.pdf?revision=2"]
        with self.assertRaises(DuplicateDownload):
            self.manager.add(urls)
        first, second, third = self.manager.add(urls, allow_duplicates=True)
        self.assertEqual((first.name, second.name, third.name),
                         ("invoice (2).pdf", "invoice (3).pdf", "invoice (4).pdf"))
        self.assertEqual(existing.read_bytes(), b"existing file")
        for job in self.manager.add([BASE_URL + "%2e%2e%2foutside.zip", BASE_URL + "%5c%3a%3f.txt"]):
            self.assertEqual(Path(job.target).parent, self.destination)
            self.assertFalse(set(job.name) & set('/\\:?*'))

    def test_windows_device_names_are_sanitized(self):
        for name in ("AUX.txt", "CON .txt", "CONIN$.txt", "CONOUT$", "lPt³ .abc"):
            with self.subTest(name=name):
                safe_name = filename_for(BASE_URL, name)
                self.assertNotEqual(safe_name, name)
                if hasattr(ntpath, "isreserved"):
                    self.assertFalse(ntpath.isreserved(safe_name))

    @unittest.skipUnless(os.name == "nt", "Wayline uses Windows file locks")
    def test_queue_directory_has_one_owner(self):
        with self.assertRaisesRegex(RuntimeError, "already using this queue"):
            Manager(self.directory)
        self.reopen()

    def test_legacy_settings_load_and_completion_preference_survives_restart(self):
        self.manager.state_file.write_text(json.dumps({
            "settings": {"folder": str(self.destination), "theme": "frost", "appearance": "night"},
            "jobs": [],
        }), encoding="utf-8")
        self.reopen()
        self.assertEqual(self.manager.settings.appearance, "night")
        self.assertEqual(self.manager.settings.appearance_mode, "dark")
        self.assertEqual(self.manager.settings.glass_frost, 55)
        self.assertEqual(self.manager.settings.host_connections, {})
        self.assertEqual(self.manager.settings.queue_retry_limit, 3)
        self.assertEqual((self.manager.settings.quota_mib, self.manager.settings.quota_minutes), (0, 60))
        self.assertTrue(self.manager.settings.show_completion)
        self.manager.settings.show_completion = False
        self.manager.changed()
        self.reopen()
        self.assertFalse(self.manager.settings.show_completion)

    def test_host_connection_rules_load_and_reach_new_workers(self):
        self.manager.settings.host_connections = {'Files.Example.Org.': 1, 'https://bad.example': 2,
                                                  'other.example': 0, 'ignored.example': True}
        self.manager.changed()
        self.reopen()
        self.assertEqual(self.manager.settings.host_connections, {'files.example.org': 1})
        downloads = self.controlled_downloads()
        job = self.add('file.bin')
        self.manager.tick()
        attempt = self.assert_attempt(downloads, job)
        self.assertEqual(attempt.options.host_connections, {'files.example.org': 1})
        self.manager.settings.host_connections.clear()
        self.assertEqual(attempt.options.host_connections, {'files.example.org': 1})

    def fail_job(self, job, error, now):
        self.manager._workers[job.id] = Worker(Event(), time.monotonic())
        job.status = 'Downloading'
        from manager import _retryable
        self.manager._events.put((job.id, 'Failed', str(error), _retryable(error)))
        with patch('manager.time.time', return_value=now):
            self.manager.tick()

    def test_temporary_failures_back_off_and_exhaust_a_persisted_retry_budget(self):
        job = self.add('retry.bin', username='session-user', password='session-pass')
        self.manager.settings.queue_retry_limit = 2
        self.manager.settings.queue_paused = True
        self.fail_job(job, URLError('temporary outage'), 2_000_000_000)
        self.assertEqual((job.status, job.retry_count, job.retry_at, job.due),
                         ('Scheduled', 1, 2_000_000_030, 2_000_000_030))
        saved = json.loads(self.manager.state_file.read_text(encoding='utf-8'))
        self.assertEqual(saved['jobs'][0]['retry_count'], 1)
        self.reopen()
        job = self.manager.jobs[job.id]
        self.assertEqual((job.retry_count, job.retry_at), (1, 2_000_000_030))
        with patch('manager.time.time', return_value=2_000_000_029):
            self.manager.tick()
        self.assertEqual(job.status, 'Scheduled')
        with patch('manager.time.time', return_value=2_000_000_030):
            self.manager.tick()
        self.assertEqual((job.status, job.due, job.retry_at), ('Queued', None, None))
        self.fail_job(job, ConnectionResetError('connection reset'), 2_000_000_030)
        self.assertEqual((job.status, job.retry_count, job.due), ('Scheduled', 2, 2_000_000_090))
        self.fail_job(job, TimeoutError('still unavailable'), 2_000_000_090)
        self.assertEqual((job.status, job.retry_count), ('Failed', 2))
        self.manager.resume([job])
        self.assertEqual((job.status, job.retry_count, job.retry_at, job.due), ('Queued', 0, None, None))

    def test_permanent_failures_and_user_actions_do_not_retry(self):
        self.manager.settings.queue_paused = True
        for error in (ValueError('invalid file'), PermissionError('access denied'),
                      HTTPError(BASE_URL, 404, 'missing', {}, None)):
            with self.subTest(error=error):
                job = self.add(f'permanent-{len(self.manager.jobs)}.bin')
                self.fail_job(job, error, 2_000_000_000)
                self.assertEqual((job.status, job.retry_count, job.retry_at), ('Failed', 0, None))
        paused = self.add('paused-retry.bin')
        cancelled = self.add('cancelled-retry.bin')
        for job in (paused, cancelled):
            self.fail_job(job, TimeoutError('outage'), 2_000_000_000)
        self.manager.pause([paused])
        self.manager.cancel([cancelled])
        with patch('manager.time.time', return_value=2_000_001_000):
            self.manager.tick()
        self.assertEqual((paused.status, paused.due, paused.retry_at), ('Paused', None, None))
        self.assertEqual((cancelled.status, cancelled.due, cancelled.retry_at), ('Cancelled', None, None))

    def test_success_resets_retry_state_and_explicit_appearance_persists(self):
        job = self.add('retried.bin')
        self.manager.settings.appearance_mode = 'system'
        self.manager.settings.glass_frost = 73
        downloads = ControlledDownloads()
        attempts = 0

        def fail_then_download(*args):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise URLError('temporary outage')
            return downloads(*args)

        with patch('manager.run_download', side_effect=fail_then_download):
            with patch('manager.time.time', return_value=2_000_000_000):
                self.tick_until(lambda: job.status == 'Scheduled')
                self.assertEqual(job.retry_count, 1)
            with patch('manager.time.time', return_value=2_000_000_030):
                self.manager.tick()
                self.assert_attempt(downloads, job).release.set()
                self.tick_until(lambda: job.status == 'Completed')
        self.assertEqual((job.retry_count, job.retry_at), (0, None))
        self.assertEqual(attempts, 2)
        self.reopen()
        self.assertEqual((self.manager.settings.appearance_mode, self.manager.settings.glass_frost), ('system', 73))

    def test_retry_delay_is_capped_and_legacy_job_metadata_loads(self):
        self.manager.state_file.write_text(json.dumps({
            'settings': {'folder': str(self.destination), 'queue_paused': True,
                         'queue_schedules': {'Main': {'retry_limit': 10}}},
            'jobs': [{'id': 'legacy', 'url': BASE_URL + 'legacy.bin',
                      'target': str(self.destination / 'legacy.bin'), 'category': 'Other'}],
        }), encoding='utf-8')
        self.reopen()
        job = self.manager.jobs['legacy']
        self.assertEqual((job.retry_count, job.retry_at), (0, None))
        self.assertEqual(self.manager.settings.queue_schedules['Main'].retry_limit, 10)
        job.retry_count = 8
        self.fail_job(job, TimeoutError('outage'), 2_000_000_000)
        self.assertEqual((job.retry_count, job.due), (9, 2_000_000_900))

    def test_browser_handoff_retry_is_cancelled_after_restart(self):
        job = self.add('browser-retry.bin', expected_bytes=len(PAYLOAD))
        self.manager.settings.queue_paused = True
        self.fail_job(job, TimeoutError('outage'), 2_000_000_000)
        self.assertEqual(job.status, 'Scheduled')
        self.reopen()
        restored = self.manager.jobs[job.id]
        self.assertEqual((restored.status, restored.retry_at, restored.due), ('Cancelled', None, None))

    def test_priority_moves_a_selection_one_place_and_persists_dispatch_order(self):
        self.manager.settings.concurrent = 1
        first, second, third, fourth = [self.add(f'priority-{index}.bin') for index in range(4)]
        self.assertTrue(self.manager.move_priority([third, fourth], 'up'))
        self.assertEqual(list(self.manager.jobs), [first.id, third.id, fourth.id, second.id])
        self.assertTrue(self.manager.move_priority([third, fourth], -1))
        self.assertFalse(self.manager.move_priority([third, fourth], 'up'))
        self.assertEqual(list(self.manager.jobs), [third.id, fourth.id, first.id, second.id])
        self.reopen()
        third = self.manager.jobs[third.id]
        self.assertEqual(list(self.manager.jobs), [third.id, fourth.id, first.id, second.id])
        downloads = self.controlled_downloads()
        self.manager.tick()
        self.assert_attempt(downloads, third)
        self.assertFalse(self.manager.move_priority([third], 'down'))
        self.assertTrue(self.manager.move_priority([self.manager.jobs[second.id]], 'up'))
        self.assertEqual(list(self.manager.jobs), [third.id, fourth.id, second.id, first.id])
        with self.assertRaises(ValueError):
            self.manager.move_priority([third], 'sideways')

    def test_completion_requires_a_saved_file(self):
        def create_directory(_url, target, *_args):
            target.mkdir()

        job = self.add("directory.txt")
        with patch("manager.run_download", side_effect=create_directory):
            completed = self.tick_until(lambda: job.status in {"Completed", "Failed"})
        self.assertEqual(completed, [])
        self.assertEqual(job.status, "Failed")

    def test_category_rule_maps_suffix_and_host_then_persists(self):
        archive_folder = self.destination / 'archive'
        self.manager.settings.category_rules = [CategoryRule('Releases', '.tar.gz', 'example.invalid', str(archive_folder))]
        match, unrelated = self.manager.add([
            'https://cdn.example.invalid/source.tar.gz', 'https://lookalikeexample.invalid/source.tar.gz',
        ], hold=True)
        self.assertEqual((match.category, Path(match.target).parent), ('Releases', archive_folder))
        self.assertEqual(Path(unrelated.target).parent, self.destination)
        self.reopen()
        self.assertEqual(self.manager.settings.category_rules[0].extensions, ('.tar.gz',))
        explicit, = self.manager.add(['https://example.invalid/override.tar.gz'], folder=str(self.destination), hold=True)
        self.assertEqual((explicit.category, Path(explicit.target).parent), ('Releases', self.destination))

    def test_refresh_of_saved_file_respects_queue_holds_and_keeps_completed_state(self):
        job = self.add("snapshot.bin")
        target = Path(job.target)
        target.write_bytes(b"old")
        job.status, job.received, job.total = "Completed", 3, 3
        self.manager.settings.queue_schedules[job.queue] = QueueSchedule(sync_minutes=1)
        attempts = Queue()
        allow_finish = Event()

        def refresh(_url, path, _options, stop, _progress, **_metadata):
            attempts.put(stop)
            while not allow_finish.wait(0.01):
                if stop.is_set():
                    raise DownloadPaused()
            path.write_bytes(b"updated")
            return path

        with patch("sync_downloads.run_refresh", side_effect=refresh):
            self.manager.tick()
            stop = attempts.get(timeout=3)
            self.assertTrue(self.manager.refreshing(job))
            self.assertEqual(job.status, "Completed")
            self.manager.toggle_queue(job.queue)
            self.tick_until(lambda: not self.manager.busy)
            self.assertTrue(stop.is_set())
            self.assertEqual(target.read_bytes(), b"old")
            self.manager.toggle_queue(job.queue)
            allow_finish.set()
            self.manager.tick()
            attempts.get(timeout=3)
            self.assertEqual(self.tick_until(lambda: not self.manager.busy), [])
            self.assertEqual((job.status, job.received, job.total), ("Completed", 7, 7))
            self.assertEqual(target.read_bytes(), b"updated")
            self.assertGreater(job.sync_checked, 0)

    def test_loopback_download_reaches_completed_and_survives_restart(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), DownloadHandler)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/fixture.bin"
            (job,) = self.manager.add([url])
            with patch("urllib.request.getproxies", return_value={}):
                completed = self.tick_until(lambda: job.status in {"Completed", "Failed"})
            self.assertEqual(job.status, "Completed", job.error)
            self.assertEqual(completed, [job])
            self.assertEqual(self.manager.tick(), [])
            self.assertEqual((job.received, job.total), (len(PAYLOAD), len(PAYLOAD)))
            self.assertEqual(Path(job.target).read_bytes(), PAYLOAD)
            self.reopen()
            self.assertEqual(self.manager.jobs[job.id].status, "Completed")
            self.assertEqual(self.manager.tick(), [])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_exclusive_handoff_is_inert_until_activated_and_resumes_after_restart(self):
        downloads = self.controlled_downloads()
        receipt = "a" * 32
        url = BASE_URL + "owned.zip"
        job = self.manager.stage_browser_handoff(receipt, url, later=False, expected_bytes=len(PAYLOAD))
        self.assertEqual(job.status, AWAITING_BROWSER)
        self.manager.resume([job])
        self.manager.tick()
        self.assertFalse(self.manager.busy)
        self.reopen()
        job = self.manager.jobs[receipt]
        self.assertEqual(job.status, AWAITING_BROWSER)
        self.assertIs(self.manager.activate_browser_handoff(receipt), job)
        self.assertIs(self.manager.activate_browser_handoff(receipt), job)
        self.manager.tick()
        attempt = self.assert_attempt(downloads, job)
        self.assertTrue(attempt.options.direct_source)
        self.assertEqual(attempt.options.expected_bytes, len(PAYLOAD))
        self.manager.discard_browser_handoff(receipt)
        self.manager.begin_close()
        self.tick_until(lambda: not self.manager.busy)
        self.reopen()
        job = self.manager.jobs[receipt]
        self.assertEqual(job.status, "Queued")
        self.manager.tick()
        self.assert_attempt(downloads, job).release.set()
        self.tick_until(lambda: job.status == "Completed")
        self.assertEqual(len(self.manager.jobs), 1)

    def test_exclusive_download_later_stays_held_until_user_releases_it(self):
        receipt = "b" * 32
        self.manager.stage_browser_handoff(receipt, BASE_URL + "later.zip", later=True, expected_bytes=len(PAYLOAD))
        self.reopen()
        job = self.manager.activate_browser_handoff(receipt)
        self.assertEqual(job.status, "Held")
        self.assertFalse(self.manager.busy)
        self.assertEqual(self.manager.jobs[receipt].status, "Held")

    def test_speed_caps_change_while_transfer_keeps_its_worker(self):
        self.manager.settings.limit_kib = 20
        self.manager.settings.global_limit_kib = 12
        downloads = self.controlled_downloads()
        job = self.add('live-limit.bin')
        self.manager.tick()
        attempt = self.assert_attempt(downloads, job)
        worker = self.manager._workers[job.id]
        self.assertIs(attempt.options.shared_bandwidth, worker.bandwidth)
        self.assertEqual((worker.bandwidth.rate, worker.bandwidth.parent.rate), (20 * 1024, 12 * 1024))
        self.manager.settings.limit_kib = 4
        self.manager.settings.global_limit_kib = 0
        self.manager.apply_speed_limits()
        self.assertEqual((worker.bandwidth.rate, worker.bandwidth.parent.rate), (4 * 1024, 0))
        self.assertIs(self.manager._workers[job.id], worker)
        attempt.release.set()
        self.tick_until(lambda: job.status == 'Completed')

    def test_either_live_cap_can_hold_payload_and_removal_releases_it(self):
        delivered = Event()

        class ObservedDownload(DownloadHandler):
            def do_GET(self):
                super().do_GET()
                delivered.set()

        server = ThreadingHTTPServer(("127.0.0.1", 0), ObservedDownload)
        server.daemon_threads = True
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.manager.settings.limit_kib = 1
        try:
            url = f"http://127.0.0.1:{server.server_port}/capped.bin"
            with patch("urllib.request.getproxies", return_value={}):
                (job,) = self.manager.add([url])
                self.tick_until(lambda: delivered.is_set())
                worker = self.manager._workers[job.id]
                time.sleep(0.15)
                self.manager.tick()
                self.assertEqual(job.received, 0)
                self.manager.settings.limit_kib = 0
                self.manager.settings.global_limit_kib = 1
                self.manager.apply_speed_limits()
                time.sleep(0.15)
                self.manager.tick()
                self.assertEqual(job.received, 0)
                self.assertIs(self.manager._workers[job.id], worker)
                self.manager.settings.global_limit_kib = 0
                self.manager.apply_speed_limits()
                self.tick_until(lambda: job.status == "Completed")
                self.assertEqual(Path(job.target).read_bytes(), PAYLOAD)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_v2_subtitles_category_ram_headers_and_async_save(self):
        from manager import category_for
        self.assertEqual(category_for("movie.srt"), "Subtitles")
        self.assertEqual(category_for("captions.vtt"), "Subtitles")
        self.assertEqual(category_for("ubuntu-24.04.iso"), "Archives")

        job, = self.manager.add(
            ["https://example.com/movie.srt"],
            expected_bytes=None,
            request_headers={"referer": "https://example.com/watch", "cookies": "auth=secret"},
        )
        self.assertEqual(job.category, "Subtitles")
        self.assertEqual(self.manager._headers[job.id]["cookies"], "auth=secret")
        self.assertNotIn("auth=secret", self.manager.state_file.read_text(encoding="utf-8"))

        # Async save(force=False) schedules background flush and close() flushes synchronously
        job.notes = "async-flushed"
        self.manager._dirty = True
        self.manager._last_save = 0.0
        self.manager.save(force=False)
        self.manager.close()
        saved = self.manager.state_file.read_text(encoding="utf-8")
        self.assertIn("async-flushed", saved)

    def test_bulk_queue_helpers_and_bridge_status_summary(self):
        done, fail, queued, paused = self.manager.add([
            "https://example.invalid/done.zip",
            "https://example.invalid/fail.zip",
            "https://example.invalid/queued.zip",
            "https://example.invalid/paused.zip",
        ], hold=True)
        done.status = "Completed"
        fail.status = "Failed"
        queued.status = "Queued"
        paused.status = "Paused"

        summary = self.manager.bridge_status_summary()
        self.assertEqual(summary["queued"], 1)
        self.assertEqual(summary["completed"], 1)
        self.assertEqual(summary["failed"], 1)

        self.assertEqual(self.manager.retry_failed(), 1)
        self.assertEqual(fail.status, "Queued")

        self.assertEqual(self.manager.pause_all(), 2)
        self.assertEqual((fail.status, queued.status), ("Paused", "Paused"))

        self.assertEqual(self.manager.resume_all(), 3)
        self.assertEqual((fail.status, queued.status, paused.status), ("Queued", "Queued", "Queued"))

        self.assertEqual(self.manager.clear_completed(), 1)
        self.assertNotIn(done.id, self.manager.jobs)


if __name__ == "__main__":
    unittest.main()
