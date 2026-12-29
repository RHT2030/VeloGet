import base64
from threading import Event
import unittest

from drive_stream import CHUNK, MAX_SIZE, DriveSessions, DriveStream
from transfer import DownloadPaused


class DriveStreamTests(unittest.TestCase):
    def test_reject_invalid_metadata_before_prompt(self):
        sessions = DriveSessions(lambda *args: self.fail('Unexpected prompt'))
        valid = dict(op='open', url='https://drive.usercontent.google.com/download?id=Sample',
                     filename='sample.pdf', bytes=None)
        for change in [dict(url=valid['url'] + '&token=private'), dict(url='https://example.com'),
                       dict(filename='../test.pdf'), dict(filename='file.m3u8'), dict(bytes=True),
                       dict(bytes=MAX_SIZE + 1), dict(bytes=-1)]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                sessions.handle(valid | change, 'extension')

    def test_bounded_buffers_and_complete_drain(self):
        stream = DriveStream(5)
        def push(offset):
            return stream.update(dict(op='push', data='YQ==', offset=offset))
        with self.assertRaises(ValueError):
            push(0)
        stream.start(Event())
        for offset in range(4):
            self.assertEqual(push(offset), 'ready')
        self.assertEqual(push(4), 'busy')
        self.assertEqual(stream.read(10), b'a')
        self.assertEqual(push(4), 'ready')
        stream.update(dict(op='finish', offset=5))
        self.assertEqual(b''.join(iter(lambda: stream.read(10), b'')), b'aaaa')

    def test_order_length_and_expiry(self):
        stream = DriveStream(None)
        stream.start(Event())
        for offset, encoded in [(1, 'YQ=='), (False, 'YQ=='), (0, '%'),
                                (0, base64.b64encode(bytes(CHUNK + 1)).decode())]:
            with self.assertRaises(ValueError):
                stream.update(dict(op='push', offset=offset, data=encoded))
        stream._expires = 0
        self.assertTrue(stream.expired())
        with self.assertRaises(ValueError):
            stream.read(1)

    def test_stop_and_incomplete_finish(self):
        stream = DriveStream(10)
        stop = Event()
        stream.start(stop)
        stop.set()
        with self.assertRaises(DownloadPaused):
            stream.read(1)
        with self.assertRaises(ValueError):
            stream.update(dict(op='finish', offset=0))
        self.assertEqual(stream.state, 'stopped')
