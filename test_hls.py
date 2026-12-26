"""Loopback tests for direct MPEG-TS HLS downloads."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import patch

from hls import run_hls
from transfer import DownloadOptions, DownloadPaused


def media(*lines):
    return ('\n'.join(('#EXTM3U', '#EXT-X-TARGETDURATION:5', *lines)) + '\n').encode()


def packet(value, flags=0x10):
    return bytes((0x47, 0x01, 0x20, flags)) + bytes((value,)) * 184


FIRST = packet(0x2A) * 3
SECOND = packet(0x55) * 5


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get('Authorization')))
        self.server.referrers.append((self.path, self.headers.get('Referer')))
        replies = self.server.routes.get(self.path)
        if not replies:
            self.send_error(404)
            return
        status, headers, body = replies.pop(0) if len(replies) > 1 else replies[0]
        range_hdr = self.headers.get('Range')
        if status == 200 and range_hdr and range_hdr.startswith('bytes='):
            start_s, end_s = range_hdr.removeprefix('bytes=').split('-', 1)
            start = int(start_s)
            end = min(int(end_s) if end_s else len(body) - 1, len(body) - 1)
            chunk = body[start:end + 1]
            self.send_response(206)
            self.send_header('Content-Length', str(len(chunk)))
            self.send_header('Content-Range', f'bytes {start}-{end}/{len(body)}')
            for name, value in headers.items():
                if name not in ('Content-Length', 'Content-Range'):
                    self.send_header(name, value)
            self.end_headers()
            self.wfile.write(chunk)
            return
        self.send_response(status)
        self.send_header('Content-Length', headers.get('Content-Length', str(len(body))))
        for name, value in headers.items():
            if name != 'Content-Length':
                self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


class HlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        temp = TemporaryDirectory(prefix='.hls-test-', dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.target = Path(temp.name) / 'video.ts'
        self.server.requests = []
        self.server.referrers = []
        self.server.routes = {}
        self.events = []

    def add(self, path, body=b'', status=200, **headers):
        self.server.routes.setdefault(path, []).append((status, headers, body))

    def download(self, path='/video.m3u8', stop=None, progress=None, options=None):
        return run_hls(self.base + path, self.target, options or DownloadOptions(retries=0),
                       stop or Event(), progress or (lambda *event: self.events.append(event)))

    def assert_no_output(self):
        self.assertEqual(list(self.target.parent.iterdir()), [])

    def test_finite_media_uses_redirect_location_and_playlist_order(self):
        self.add('/video.m3u8', status=302, Location='/media/index.m3u8')
        self.add('/media/index.m3u8', media('#EXT-X-KEY:METHOD=NONE', '#EXTINF:2.5,', 'second',
                                          '#EXTINF:3,', '../first.ts?signature=ok', '#EXT-X-ENDLIST'))
        self.add('/media/second', SECOND)
        self.add('/first.ts?signature=ok', FIRST)
        self.assertEqual(self.download(), self.target)
        self.assertEqual(self.target.read_bytes(), SECOND + FIRST)
        self.assertEqual(self.events[0], (0, None))
        self.assertEqual(self.events[-1], (len(FIRST + SECOND), len(FIRST + SECOND)))
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_scan_failure_never_publishes_video(self):
        self.add('/video.m3u8', media('#EXTINF:2,', 'seg.ts', '#EXT-X-ENDLIST'))
        self.add('/seg.ts', FIRST)
        def reject(path):
            self.assertEqual(path.read_bytes(), FIRST)
            raise ValueError('Scan failed')
        with self.assertRaisesRegex(ValueError, 'Scan failed'):
            self.download(options=DownloadOptions(before_publish=reject))
        self.assert_no_output()

    def test_master_falls_back_to_highest_supported_complete_variant(self):
        self.add('/video.m3u8', (
            b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100,RESOLUTION=320x180\nlow.m3u8\n'
            b'#EXT-X-STREAM-INF:BANDWIDTH=400,AUDIO="aac",CODECS="avc1.640020,mp4a.40.2"\nsplit.m3u8\n'
            b'#EXT-X-STREAM-INF:BANDWIDTH=200,RESOLUTION=640x360\nbest.m3u8\n'
            b'#EXT-X-STREAM-INF:BANDWIDTH=300,RESOLUTION=1920x1080\nfmp4.m3u8\n'))
        self.add('/fmp4.m3u8', media('#EXT-X-MAP:URI="init.mp4"', '#EXTINF:1,', 'seg.m4s', '#EXT-X-ENDLIST'))
        self.add('/best.m3u8', media('#EXTINF:5,', 'best.ts', '#EXT-X-ENDLIST'))
        self.add('/best.ts', FIRST)
        self.download()
        self.assertEqual(self.target.read_bytes(), FIRST)
        self.assertEqual([path for path, _ in self.server.requests],
                         ['/video.m3u8', '/fmp4.m3u8', '/init.mp4', '/best.m3u8', '/best.ts'])

    def test_rejects_unsupported_playlists_before_fetching_references(self):
        with self.subTest('encrypted'):
            self.add('/encrypted.m3u8', media('#EXTINF:4,', 'first.ts',
                                              '#EXT-X-KEY:METHOD=AES-128,URI="key"',
                                              '#EXTINF:4,', 'second.ts', '#EXT-X-ENDLIST'))
            with self.assertRaisesRegex(ValueError, 'Encrypted'):
                self.download('/encrypted.m3u8')
        with self.subTest('live'):
            self.add('/live.m3u8', media('#EXTINF:5,', 'live.ts'))
            with self.assertRaisesRegex(ValueError, 'EXT-X-ENDLIST'):
                self.download('/live.m3u8')
        with self.subTest('file URI'):
            self.add('/invalid.m3u8', media('#EXTINF:5,', 'file:///local.ts', '#EXT-X-ENDLIST'))
            with self.assertRaisesRegex(ValueError, 'HTTP or HTTPS'):
                self.download('/invalid.m3u8')
        self.assertEqual([path for path, _ in self.server.requests],
                         ['/encrypted.m3u8', '/live.m3u8', '/invalid.m3u8'])
        self.assert_no_output()

    def test_rejects_non_ts_scrambled_and_unaligned_segments(self):
        for name, body, reason in (
            ('html', b'<html>login</html>'.ljust(188, b' '), 'not MPEG-TS'),
            ('scrambled', packet(0x38, flags=0x90), 'scrambled'),
            ('unaligned', FIRST[:-1], 'complete MPEG-TS'),
        ):
            with self.subTest(name):
                self.add(f'/{name}.m3u8', media('#EXTINF:5,', f'{name}.ts', '#EXT-X-ENDLIST'))
                self.add(f'/{name}.ts', body)
                with self.assertRaisesRegex(ValueError, reason):
                    self.download(f'/{name}.m3u8')
                self.assert_no_output()

    def test_retries_incomplete_segment_without_duplicating_data(self):
        self.add('/video.m3u8', media('#EXTINF:4,', 'first.ts', '#EXTINF:5,', 'second.ts', '#EXT-X-ENDLIST'))
        self.add('/first.ts', FIRST)
        self.add('/second.ts', SECOND[:188], **{'Content-Length': str(len(SECOND))})
        self.add('/second.ts', SECOND)
        self.download(options=DownloadOptions(retries=1))
        self.assertEqual(self.target.read_bytes(), FIRST + SECOND)
        self.assertEqual(self.server.requests.count(('/second.ts', None)), 2)
        self.assertLessEqual(max(done for done, _ in self.events), len(FIRST + SECOND))

    def test_wrong_content_range_rejected_even_for_valid_media(self):
        self.add('/video.m3u8', media('#EXTINF:4,', '#EXT-X-BYTERANGE:188@188', 'bundle.ts', '#EXT-X-ENDLIST'))
        self.add('/bundle.ts', packet(1), status=206, **{'Content-Range': 'bytes 0-187/376'})
        with self.assertRaisesRegex(ValueError, 'wrong HLS byte range'):
            self.download()
        self.assert_no_output()

    def test_pause_stops_before_downloading_next_segment_and_resumes(self):
        self.add('/video.m3u8', media('#EXTINF:4,', 'first.ts', '#EXTINF:5,', 'second.ts', '#EXT-X-ENDLIST'))
        self.add('/first.ts', FIRST)
        self.add('/second.ts', SECOND)
        stop = Event()

        def pause_at_first_segment(done, total):
            if done >= len(FIRST):
                stop.set()

        with self.assertRaises(DownloadPaused):
            self.download(stop=stop, progress=pause_at_first_segment,
                          options=DownloadOptions(retries=0, connections=1))
        self.assertEqual([path for path, _ in self.server.requests], ['/video.m3u8', '/first.ts'])
        self.assertFalse(self.target.exists())
        self.server.requests.clear()
        self.download(options=DownloadOptions(retries=0, connections=2))
        self.assertEqual(self.target.read_bytes(), FIRST + SECOND)
        # /first.ts is already saved from before pause and is not re-fetched
        self.assertEqual([path for path, _ in self.server.requests], ['/video.m3u8', '/second.ts'])

    def test_bom_discontinuity_byterange_and_fmp4_map_segments(self):
        # UTF-8 BOM + BYTERANGE + DISCONTINUITY
        bom_playlist = (b'\xef\xbb\xbf#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:2,\n'
                        b'#EXT-X-BYTERANGE:188@188\nbundle.ts\n#EXT-X-DISCONTINUITY\n'
                        b'#EXTINF:2,\nsecond.ts\n#EXT-X-ENDLIST\n')
        bundle = packet(0x11) + packet(0x22)
        self.add('/bom.m3u8', bom_playlist)
        self.add('/bundle.ts', bundle)
        self.add('/second.ts', FIRST)
        self.download('/bom.m3u8')
        self.assertEqual(self.target.read_bytes(), packet(0x22) + FIRST)
        self.target.unlink()

        # fMP4 with #EXT-X-MAP
        init_box = b'\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom\x00\x00\x00\x08moov'
        seg_box = b'\x00\x00\x00\x08moof\x00\x00\x00\x08mdat'
        self.add('/fmp4.m3u8', media('#EXT-X-MAP:URI="init.mp4"', '#EXTINF:3,', 'seg1.m4s', '#EXT-X-ENDLIST'))
        self.add('/init.mp4', init_box)
        self.add('/seg1.m4s', seg_box)
        self.download('/fmp4.m3u8')
        self.assertEqual(self.target.read_bytes(), init_box + seg_box)

    def test_does_not_replace_destination_created_during_download(self):
        self.add('/video.m3u8', media('#EXTINF:5,', 'first.ts', '#EXT-X-ENDLIST'))
        self.add('/first.ts', FIRST)

        def create_destination(done, total):
            if done == 0:
                self.target.write_bytes(b'existing')

        with self.assertRaises(FileExistsError):
            self.download(progress=create_destination)
        self.assertEqual(self.target.read_bytes(), b'existing')
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def test_rejects_oversized_playlist(self):
        self.add('/video.m3u8', media('#EXTINF:5,', 'first.ts', '#EXT-X-ENDLIST'))
        with patch('hls._MAX_PLAYLIST', 32), self.assertRaisesRegex(ValueError, 'size limit'):
            self.download()
        self.assert_no_output()

    def test_authentication_does_not_follow_cross_origin_references_or_redirects(self):
        cdn = self.base.replace('127.0.0.1', 'localhost')
        self.add('/video.m3u8', media('#EXTINF:4,', 'direct.ts', '#EXTINF:4,', f'{cdn}/cdn.ts',
                                      '#EXTINF:4,', 'redirect.ts', '#EXT-X-ENDLIST'))
        self.add('/direct.ts', FIRST)
        self.add('/redirect.ts', status=302, Location=f'{cdn}/cdn.ts')
        self.add('/cdn.ts', SECOND)
        self.download(options=DownloadOptions(retries=0, username='test', password='secret',
                                              referer='https://example.invalid/private'))
        self.assertEqual([ref for path, ref in self.server.referrers if path == '/cdn.ts'], [None, None])
        self.assertIn(('/direct.ts', 'https://example.invalid/private'), self.server.referrers)
        received = dict(self.server.requests)
        self.assertEqual(received['/video.m3u8'], 'Basic dGVzdDpzZWNyZXQ=')
        self.assertEqual(received['/direct.ts'], received['/video.m3u8'])
        self.assertEqual(received['/redirect.ts'], received['/video.m3u8'])
        self.assertEqual([auth for path, auth in self.server.requests if path == '/cdn.ts'], [None, None])


if __name__ == '__main__':
    unittest.main()
