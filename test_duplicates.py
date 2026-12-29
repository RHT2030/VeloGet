"""Duplicate preflight, atomic additions, and deliberate copy regressions."""

from pathlib import Path
import json
import tempfile
import time
import unittest
from unittest.mock import patch

from categories import CategoryRule
from manager import AWAITING_BROWSER, DuplicateDownload, Manager, download_identity, is_drive_download
from queue_io import QueueEntry


URL = 'https://example.invalid/archive.zip'


class DuplicateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='.duplicates-', dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.manager = Manager(self.root / 'state')
        self.addCleanup(self.manager.close)
        self.folder = self.root / 'downloads'
        self.manager.settings.folder = str(self.folder)

    def test_all_actionable_states_and_completed_history_are_detected(self):
        job, = self.manager.add([URL], hold=True)
        for status in ('Queued', 'Scheduled', 'Downloading', 'Pausing', 'Cancelling',
                       'Paused', 'Failed', 'Held', 'Completed', AWAITING_BROWSER):
            with self.subTest(status=status):
                job.status = status
                with self.assertRaises(DuplicateDownload) as caught:
                    self.manager.add([URL], name='different-name.zip', folder=str(self.root / 'elsewhere'))
                match, = caught.exception.duplicates
                self.assertEqual((match.index, match.reason, match.job_id, match.status),
                                 (0, 'url', job.id, status))
                self.assertEqual(len(self.manager.jobs), 1)
        job.status = 'Cancelled'
        copy, = self.manager.add([URL])
        self.assertNotEqual(job.id, copy.id)

    def test_preflight_is_read_only_and_batch_failure_is_atomic(self):
        urls = [URL, URL + '#section']
        matches = self.manager.check_duplicates(urls)
        self.assertEqual([(item.index, item.reason) for item in matches], [(1, 'batch')])
        self.assertFalse(self.folder.exists())
        self.assertFalse(self.manager.state_file.exists())
        with self.assertRaises(DuplicateDownload):
            self.manager.add(urls, username='user', password='secret')
        self.assertFalse(self.folder.exists())
        self.assertFalse(self.manager.state_file.exists())
        self.assertFalse(self.manager.jobs)
        self.assertFalse(self.manager._credentials)

    def test_indices_reference_original_input_including_blank_entries(self):
        matches = self.manager.check_duplicates(['', URL, ' ', URL + '#fragment'])
        self.assertEqual([match.index for match in matches], [3])

    def test_existing_file_requires_override_and_keeps_original(self):
        self.folder.mkdir()
        existing = self.folder / 'archive.zip'
        existing.write_bytes(b'original')
        with self.assertRaises(DuplicateDownload) as caught:
            self.manager.add([URL])
        match, = caught.exception.duplicates
        self.assertEqual((match.reason, match.target), ('disk', str(existing)))
        copy, = self.manager.add([URL], allow_duplicates=True)
        self.assertEqual(copy.name, 'archive (2).zip')
        self.assertEqual(existing.read_bytes(), b'original')

    def test_disk_preflight_uses_category_and_explicit_destination_rules(self):
        category_folder = self.root / 'archives'
        category_folder.mkdir()
        (category_folder / 'archive.zip').touch()
        self.manager.settings.category_rules = [CategoryRule('Archives', ('.zip',), folder=str(category_folder))]
        matches = self.manager.check_duplicates([URL])
        self.assertEqual(matches[0].target, str(category_folder / 'archive.zip'))
        self.assertEqual(self.manager.check_duplicates([URL], folder=str(self.root / 'different')), [])

    def test_override_preserves_repeated_input_as_intentional_copies(self):
        first, second = self.manager.add([URL, URL], allow_duplicates=True)
        third, = self.manager.add([URL], allow_duplicates=True)
        self.assertEqual([job.name for job in (first, second, third)],
                         ['archive.zip', 'archive (2).zip', 'archive (3).zip'])

    def test_distinct_queries_and_distinct_urls_with_same_basename_are_allowed(self):
        jobs = self.manager.add([URL + '?version=1', URL + '?version=2',
                                 'https://other.invalid/archive.zip'])
        self.assertEqual(len(jobs), 3)
        self.assertEqual(len({job.target for job in jobs}), 3)
        self.assertNotEqual(download_identity(URL + '?version=1'), download_identity(URL + '?version=2'))
        self.assertNotEqual(download_identity(URL + '?a=1&a=2'), download_identity(URL + '?a=2&a=1'))

    def test_url_case_default_ports_and_fragments_are_normalized(self):
        self.manager.add(['https://EXAMPLE.invalid:443/archive.zip#first'])
        with self.assertRaises(DuplicateDownload):
            self.manager.add([URL + '#second'])
        self.assertNotEqual(download_identity(URL), download_identity(URL.replace('/archive', '/Archive')))
        self.assertNotEqual(download_identity(URL), download_identity(URL.replace('https:', 'http:')))

    def test_drive_links_match_by_stable_file_id(self):
        self.manager.add(['https://drive.google.com/file/d/Abc_123-XYZ/view?usp=sharing'])
        for url in ('https://drive.google.com/uc?export=download&id=Abc_123-XYZ&confirm=old',
                    'https://drive.google.com/open?id=Abc_123-XYZ&resourcekey=secret',
                    'https://drive.usercontent.google.com/download?id=Abc_123-XYZ&confirm=new&uuid=changed'):
            with self.subTest(url=url), self.assertRaises(DuplicateDownload):
                self.assertTrue(is_drive_download(url))
                self.manager.add([url])
        self.manager.add(['https://drive.google.com/uc?id=Different_ID&export=download'])
        self.assertFalse(is_drive_download('https://drive.google.com.evil.invalid/uc?id=Abc_123-XYZ'))
        self.assertFalse(is_drive_download('https://example.invalid/file/d/Abc_123-XYZ/view'))
        self.assertFalse(is_drive_download('ftp://drive.google.com/uc?id=Abc_123-XYZ'))

    def test_generic_fallback_name_does_not_claim_distinct_resources(self):
        self.folder.mkdir()
        (self.folder / 'download').write_bytes(b'unrelated')
        jobs = self.manager.add(['https://example.invalid/download?id=1',
                                 'https://example.invalid/download?id=2'])
        self.assertEqual(len(jobs), 2)
        with self.assertRaises(DuplicateDownload):
            self.manager.add(['https://example.invalid/download?id=3'], name='download')

    def test_import_skips_duplicates_in_existing_jobs_and_within_batch(self):
        self.manager.add([URL])
        entries = [QueueEntry(URL), QueueEntry(URL + '?v=2'), QueueEntry(URL + '?v=2')]
        imported = self.manager.import_entries(entries)
        self.assertEqual([job.url for job in imported], [URL + '?v=2'])
        copies = self.manager.import_entries(entries, allow_duplicates=True)
        self.assertEqual(len(copies), 3)

    def test_explicit_name_warns_when_active_target_matches_different_signed_url(self):
        first, = self.manager.add([URL + '?token=old'], name='signed.zip')
        with self.assertRaises(DuplicateDownload) as caught:
            self.manager.add([URL + '?token=new'], name='signed.zip')
        match, = caught.exception.duplicates
        self.assertEqual((match.reason, match.job_id), ('target', first.id))
        copies = self.manager.import_entries([QueueEntry(URL + '?token=new', 'signed.zip')])
        self.assertEqual([job.name for job in copies], ['signed (2).zip'])

    def test_browser_source_protection_survives_ack_refresh_restart_and_unknown_size(self):
        direct, = self.manager.add([URL], browser_source=True, hold=True)
        staged = self.manager.stage_browser_handoff('browser-receipt', URL + '?staged=1', later=True)
        self.manager.activate_browser_handoff(staged.id)
        staged.browser_handoff = ''
        self.manager.refresh_address(direct, URL + '?fresh=1')
        self.manager.changed()
        self.manager.close()
        self.manager = Manager(self.root / 'state')
        self.addCleanup(self.manager.close)
        for job_id in (direct.id, staged.id):
            job = self.manager.jobs[job_id]
            self.assertTrue(job.browser_source)
            self.assertIsNone(job.expected_bytes)
            self.manager.credentials(job, 'username', 'password')
            with patch('manager.Thread') as thread, patch('manager.run_download') as download:
                self.manager._start(job)
                thread.call_args.kwargs['target']()
                self.assertTrue(download.call_args.args[2].direct_source)
            self.manager._workers.pop(job.id)

    def test_resume_schedule_and_handoff_retries_keep_same_job(self):
        job, = self.manager.add([URL], hold=True)
        self.manager.resume([job])
        self.assertEqual(job.status, 'Queued')
        self.manager.schedule([job], time.time() + 3600)
        self.assertEqual(job.status, 'Scheduled')
        self.manager.pause([job])
        self.manager.refresh_address(job, URL + '?fresh=1')
        self.assertEqual(job.status, 'Held')
        staged = self.manager.stage_browser_handoff('receipt', URL + '?fresh=1', later=True,
                                                     allow_duplicates=True)
        self.assertIs(self.manager.stage_browser_handoff('receipt', URL, later=False), staged)
        self.assertEqual(len(self.manager.jobs), 2)

    def test_saved_history_is_checked_after_restart(self):
        job, = self.manager.add([URL], hold=True)
        job.status = 'Completed'
        self.manager.changed()
        self.manager.close()
        self.manager = Manager(self.root / 'state')
        self.addCleanup(self.manager.close)
        with self.assertRaises(DuplicateDownload):
            self.manager.add([URL])

    def test_old_queue_without_browser_source_migrates_staged_handoffs_only(self):
        manual, = self.manager.add([URL], hold=True)
        staged = self.manager.stage_browser_handoff('old-receipt', URL + '?old=1', later=True)
        self.manager.close()
        data = json.loads(self.manager.state_file.read_text(encoding='utf-8'))
        for raw in data['jobs']:
            raw.pop('browser_source', None)
        self.manager.state_file.write_text(json.dumps(data), encoding='utf-8')
        self.manager = Manager(self.root / 'state')
        self.addCleanup(self.manager.close)
        self.assertFalse(self.manager.jobs[manual.id].browser_source)
        self.assertTrue(self.manager.jobs[staged.id].browser_source)


if __name__ == '__main__':
    unittest.main()
