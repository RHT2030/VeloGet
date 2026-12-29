"""Single-use browser RAM source transfer and publication checks."""

import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from transfer import (BandwidthPool, DownloadOptions, DownloadPaused, RollingQuota,
                      _MAX_BROWSER_STREAM, _work_dir, probe_url_metadata, run_download)


class Source:
    def __init__(self, payload=b'private file contents', *, unknown=False, size=None):
        self.payload = io.BytesIO(payload)
        self.size = None if unknown else len(payload) if size is None else size
        self.started = 0
        self.closed = 0
        self.reads = []
        self.stop = None

    def start(self, stop):
        self.started += 1
        if self.started != 1:
            raise OSError('https://secret.invalid/?cookie=private')
        self.stop = stop

    def read(self, n):
        self.reads.append(n)
        return self.payload.read(min(n, 4096))

    def close(self):
        self.closed += 1


class BrowserStreamTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='.browser-stream-', dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.target = self.root / 'private.bin'
        self.stop = threading.Event()
        self.progress = []
        self.network = self.enterContext(patch('transfer._opener', side_effect=AssertionError('network forbidden')))
        self.ftp = self.enterContext(patch('transfer._ftp_connection', side_effect=AssertionError('network forbidden')))

    def download(self, source, **kwargs):
        return run_download('blob:https://drive.google.com/private-auth-token', self.target,
                            DownloadOptions(browser_stream=source, **kwargs), self.stop,
                            lambda *event: self.progress.append(event))

    def test_known_unknown_and_empty_streams_publish_with_scan_and_zone(self):
        for payload, unknown in ((b'payload' * 8192, False), (b'unknown', True), (b'', False), (b'', True)):
            with self.subTest(size=len(payload), unknown=unknown):
                source = Source(payload, unknown=unknown)
                scans = []
                with patch('windows_files.mark_download') as marker:
                    result = self.download(source, before_publish=lambda path: scans.append(path.read_bytes()),
                                           referer='https://private.invalid/?secret=hidden')
                self.assertEqual(result, self.target)
                self.assertEqual(self.target.read_bytes(), payload)
                self.assertEqual(scans, [payload])
                self.assertEqual(self.progress[-1], (len(payload), len(payload)))
                self.assertEqual((source.started, source.closed), (1, 1))
                self.assertIs(source.stop, self.stop)
                self.assertTrue(source.reads)
                self.assertLessEqual(max(source.reads), 1024 * 1024)
                self.assertEqual(marker.call_args.kwargs, {'host_url': '', 'referrer_url': ''})
                self.assertFalse(_work_dir(self.target).exists())
                self.target.unlink()

    def test_metadata_inspection_does_not_consume_or_close_the_source(self):
        source = Source()
        metadata = probe_url_metadata('blob:private', DownloadOptions(browser_stream=source))
        self.assertEqual(metadata['total'], source.size)
        self.assertFalse(metadata['resumable'])
        self.assertEqual(metadata['final_url'], '')
        self.assertEqual((source.started, source.closed, source.reads), (0, 0, []))

    def test_declared_sizes_are_validated_before_start(self):
        for value in (-1, _MAX_BROWSER_STREAM + 1, True, 1.5):
            source = Source(size=value)
            with self.subTest(size=value), self.assertRaisesRegex(ValueError, '8 GiB'):
                self.download(source)
            self.assertEqual(source.started, 0)
            self.assertFalse(self.target.exists())
        source = Source(size=_MAX_BROWSER_STREAM)
        with patch('transfer._check_disk_space', side_effect=ValueError('disk full')):
            with self.assertRaisesRegex(ValueError, 'disk full'):
                self.download(source)
        self.assertEqual(source.started, 0)

    def test_declared_and_expected_sizes_must_match(self):
        source = Source(b'abc')
        with self.assertRaisesRegex(ValueError, 'differs'):
            self.download(source, expected_bytes=4)
        self.assertEqual(source.started, 0)
        with self.assertRaisesRegex(ValueError, 'complete'):
            self.download(Source(b'abc', unknown=True), expected_bytes=4)
        self.assertFalse(self.target.exists())

    def test_truncated_and_oversized_streams_never_publish(self):
        for source in (Source(b'abc', size=4), Source(b'abc', size=2)):
            with self.subTest(size=source.size), self.assertRaises(ValueError):
                self.download(source, retries=10)
            self.assertEqual((source.started, source.closed), (1, 1))
            self.assertFalse(self.target.exists())
        self.network.assert_not_called()
        self.ftp.assert_not_called()

    def test_unknown_size_limit_is_enforced_incrementally(self):
        with patch('transfer._MAX_BROWSER_STREAM', 8):
            self.download(Source(b'12345678', unknown=True))
        self.assertEqual(self.target.read_bytes(), b'12345678')
        self.target.unlink()
        source = Source(b'123456789', unknown=True)
        with patch('transfer._MAX_BROWSER_STREAM', 8):
            with self.assertRaisesRegex(ValueError, '8 GiB'):
                self.download(source)
        self.assertFalse(self.target.exists())

    def test_unknown_size_checks_free_space_before_writing_each_chunk(self):
        source = Source(b'data', unknown=True)
        with patch('transfer._check_disk_space') as check:
            self.download(source)
        self.assertIn(((self.target.parent, 4), {}), check.call_args_list)

    def test_source_errors_are_sanitized_and_never_retried(self):
        source = Source()
        source.read = lambda _n: (_ for _ in ()).throw(OSError('https://secret.invalid/?cookie=private'))
        with self.assertRaisesRegex(ValueError, 'interrupted') as caught:
            self.download(source, retries=10)
        self.assertNotIn('private', str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertEqual((source.started, source.closed), (1, 1))
        self.network.assert_not_called()

    def test_invalid_source_chunk_is_rejected(self):
        for chunk in ('not bytes', None, bytearray(b'bytes')):
            source = Source(unknown=True)
            source.read = lambda _n, chunk=chunk: chunk
            with self.subTest(chunk=chunk), self.assertRaisesRegex(ValueError, 'invalid data chunk'):
                self.download(source)
            self.assertFalse(self.target.exists())

    def test_pause_closes_stream_and_retains_private_nonresumable_partials(self):
        source = Source(b'abc' * 4096)
        def report(done, total):
            if done:
                self.stop.set()
        with self.assertRaises(DownloadPaused):
            run_download('https://user:password@secret.invalid/?token=private', self.target,
                         DownloadOptions(browser_stream=source), self.stop, report)
        self.assertEqual(source.closed, 1)
        self.assertFalse(self.target.exists())
        state = (_work_dir(self.target) / 'state.json').read_text(encoding='utf-8')
        self.assertNotIn('secret', state)
        self.assertNotIn('password', state)
        self.assertNotIn('private', state)
        self.assertEqual(json.loads(state)['mode'], 'single')

    def test_scan_can_block_and_pause_publication(self):
        source = Source(b'data')
        def reject(path):
            self.assertEqual(path.read_bytes(), b'data')
            raise ValueError('scanner blocked')
        with self.assertRaisesRegex(ValueError, 'scanner blocked'):
            self.download(source, before_publish=reject)
        self.assertFalse(self.target.exists())
        with self.assertRaises(DownloadPaused):
            self.download(Source(b'data'), before_publish=lambda _: self.stop.set())
        self.assertFalse(self.target.exists())

    def test_existing_and_late_destination_collisions_keep_existing_file(self):
        self.target.write_bytes(b'keep')
        source = Source()
        with self.assertRaises(FileExistsError):
            self.download(source)
        self.assertEqual(source.started, 0)
        published = self.download(Source(b'copy'), auto_rename_on_collision=True)
        self.assertEqual(published.name, 'private (2).bin')
        self.assertEqual(self.target.read_bytes(), b'keep')
        self.target.unlink()
        with self.assertRaisesRegex(ValueError, 'could not be saved'):
            self.download(Source(b'downloaded'), before_publish=lambda _: self.target.write_bytes(b'late file'))
        self.assertEqual(self.target.read_bytes(), b'late file')

    def test_custom_partial_folder_uses_standard_publication_and_quota(self):
        payload = b'quota bytes' * 1024
        source = Source(payload)
        quota = RollingQuota(self.root / 'quota.json')
        quota.configure(len(payload) * 2, 60)
        self.download(source, partial_folder=str(self.root / 'parts'), shared_bandwidth=BandwidthPool(quota))
        self.assertEqual(self.target.read_bytes(), payload)
        self.assertEqual(quota.snapshot()['used_bytes'], len(payload))
        self.assertEqual(list((self.root / 'parts').iterdir()), [])

    def test_linked_ancestor_and_preexisting_stop_prevent_source_start(self):
        source = Source()
        with patch('windows_files.has_link_component', return_value=True):
            with self.assertRaisesRegex(ValueError, 'symbolic link'):
                self.download(source)
        self.assertEqual(source.started, 0)
        source = Source()
        self.stop.set()
        with self.assertRaises(DownloadPaused):
            self.download(source)
        self.assertEqual(source.started, 0)

    def test_consumed_stream_cannot_fall_back_to_network(self):
        source = Source(b'abc')
        self.download(source)
        self.target.unlink()
        with self.assertRaisesRegex(ValueError, 'could not be started'):
            self.download(source)
        self.network.assert_not_called()


if __name__ == '__main__':
    unittest.main()
