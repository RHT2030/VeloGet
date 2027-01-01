"""Resource/performance invariants without timing-sensitive speed assertions."""
import hashlib
import io
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import transfer


class Speed300Tests(unittest.TestCase):
    def test_receive_buffer_reuses_storage_and_preserves_every_byte(self):
        data = bytes(range(256)) * 16384
        receiver = transfer._ReceiveBuffer()
        response = io.BytesIO(data)
        digest = hashlib.sha256()
        allocations = set()
        received = 0
        while True:
            block = receiver.read(response, 128 * 1024)
            if not block:
                break
            digest.update(block)
            received += len(block)
            allocations.add(id(block.obj))
        self.assertEqual(received, len(data))
        self.assertEqual(digest.digest(), hashlib.sha256(data).digest())
        self.assertLessEqual(len(allocations), 2)
        self.assertLessEqual(len(receiver.buffer), 128 * 1024)

    def test_slow_sources_shrink_reads_instead_of_allocating_large_buffers(self):
        receiver = transfer._ReceiveBuffer()
        with patch.object(transfer.time, 'monotonic', side_effect=[0.0, 2.0]):
            receiver.read(io.BytesIO(b'x' * 65536), 65536)
        self.assertEqual(receiver.size, 16 * 1024)
        self.assertEqual(len(receiver.buffer), 64 * 1024)

    def test_read_never_exceeds_range_or_rate_bound(self):
        receiver = transfer._ReceiveBuffer()
        receiver.size = transfer._CHUNK
        source = io.BytesIO(b'x' * 10000)
        self.assertEqual(bytes(receiver.read(source, 731)), b'x' * 731)
        self.assertEqual(source.tell(), 731)

    def test_trickling_network_does_not_wait_to_fill_receive_buffer(self):
        source = io.BytesIO(b'first fragment')
        sock = SimpleNamespace(fileno=lambda: 123)
        response = SimpleNamespace(
            fp=SimpleNamespace(raw=SimpleNamespace(_sock=sock)),
            readinto=lambda view: self.fail('Network read must remain interruptible'),
            read1=lambda amount: source.read(min(amount, 5)))
        receiver = transfer._ReceiveBuffer()
        with patch.object(transfer.select, 'select', return_value=([], [], [])):
            self.assertEqual(bytes(receiver.read(response, 65536)), b'first')
        self.assertEqual(source.tell(), 5)

    def test_initial_empty_checkpoint_is_visible_and_later_checkpoints_durable(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            work = Path(folder) / 'parts'
            info = transfer._Info(1024, True, etag='"v1"')
            with patch.object(transfer.os, 'fsync') as fsync:
                state, offsets, hashes = transfer._prepare(work, 'source', info, 'range', 8)
                self.assertTrue((work / 'state.json').is_file())
                fsync.assert_not_called()
                scheduler = transfer._RangeScheduler(state, work, threading.Event(), threading.Event(),
                    initial_offsets=offsets, initial_hashes=hashes)
                scheduler.checkpoint(force=True)
                fsync.assert_called_once()

    def test_tiny_ranges_do_not_start_idle_workers(self):
        class Completed:
            def result(self):
                pass

        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            work = Path(folder)
            state = {'storage': 'single', 'segments': [[0, 1023]],
                     'checkpoints': [{'size': 0, 'sha256': hashlib.sha256().hexdigest()}]}
            with patch.object(transfer.concurrent.futures, 'ThreadPoolExecutor') as pool, \
                    patch.object(transfer.concurrent.futures, 'as_completed', return_value=[Completed()]):
                transfer._ranges_download('http://localhost/file', transfer.DownloadOptions(connections=32),
                    transfer._Info(1024, True), state, work, threading.Event(), None, None,
                    initial_offsets=[0], initial_hashes=[hashlib.sha256()])
                self.assertEqual(pool.call_args.kwargs['max_workers'], 1)
                self.assertEqual(pool.return_value.__enter__.return_value.submit.call_count, 1)

    def test_increasing_connections_can_split_a_resumed_single_range(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as folder:
            total = 8 * 1024 * 1024
            state = {'storage': 'single', 'segments': [[0, total - 1]]}
            with patch.object(transfer.concurrent.futures, 'ThreadPoolExecutor') as pool, \
                    patch.object(transfer.concurrent.futures, 'as_completed', return_value=[]):
                transfer._ranges_download('http://localhost/file', transfer.DownloadOptions(connections=8),
                    transfer._Info(total, True), state, Path(folder), threading.Event(), None, None,
                    initial_offsets=[64 * 1024], initial_hashes=[hashlib.sha256()])
                self.assertEqual(pool.call_args.kwargs['max_workers'], 8)
                self.assertEqual(pool.return_value.__enter__.return_value.submit.call_count, 8)


if __name__ == '__main__':
    unittest.main()
