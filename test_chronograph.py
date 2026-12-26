"""Tests for Chronograph IV UI, file icons, queue I/O, SOCKS5/bypass routing, and queue completion actions."""

import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest

from PySide6.QtWidgets import QApplication

from antivirus import scan_file
from bridge import BrowserBridge
from categories import CategoryRule
from chronograph import ChronographDial, ThrottleBank
from desktop_tools import play_finished
from dialogs import AddDialog, CategoryRulesDialog, JobPropertiesDialog, SettingsDialog
from file_icons import classify_file, file_icon_pixmap
from grabber_cache import CACHE_NAME, GrabCache, GrabResponse
from hls import _Http as HlsHttp
from main import MainWindow
from manager import Job, Manager, Worker
from proxy_routing import build_proxy_handlers, should_bypass_proxy, socks5_connect, validate_proxy_url
from queue_actions import drained_queues, run_completion_action
from queue_io import export_ef2, export_txt, export_wlq, import_queue_file, parse_ef2, parse_wlq
from scheduling import QueueSchedule
from sources import extract_links_from_text
from sync_downloads import _opener as refresh_opener
from theme import CALIBRE_EDITIONS, colors
from transfer import DownloadOptions, _RangeScheduler, _Redirects


class ChronographFeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyle('Fusion')

    def test_file_icon_classification_and_rendering(self):
        self.assertEqual(classify_file('ubuntu-26.04.iso'), ('iso', 'ISO'))
        self.assertEqual(classify_file('live.ts', 'https://cdn.example.com/master.m3u8'), ('video', 'HLS'))
        self.assertEqual(classify_file('assets.7z'), ('archive', '7Z'))
        self.assertEqual(classify_file('guide.pdf'), ('doc', 'PDF'))
        self.assertEqual(classify_file('firmware.bin'), ('binary', 'BIN'))
        self.assertEqual(classify_file('track.flac'), ('audio', 'FLAC'))
        for dark in (False, True):
            px = file_icon_pixmap('iso', 'ISO', dark, 36)
            self.assertFalse(px.isNull())

    def test_extract_links_from_text_deduplicates_and_filters(self):
        prose = (
            'Download https://example.com/a.zip, or https://example.com/b.pdf! '
            'Repeat: https://example.com/a.zip and ignore https://user:pw@secret.example/c.zip.'
        )
        self.assertEqual(
            extract_links_from_text(prose),
            ['https://example.com/a.zip', 'https://example.com/b.pdf'],
        )
        self.assertEqual(extract_links_from_text(prose, 'pdf'), ['https://example.com/b.pdf'])

    def test_queue_io_wlq_ef2_and_txt_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = [
                Job('1', 'https://example.com/one.iso', str(root / 'one.iso'), 'Archives', 'Overnight',
                    speed_limit_kib=2048, notes='Linux ISO'),
                Job('2', 'https://example.com/two.zip', str(root / 'two.zip'), 'Archives', 'Main',
                    status='Held', notes='Assets'),
            ]
            wlq = export_wlq(jobs, root / 'q.wlq')
            loaded = import_queue_file(wlq)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded[0].queue, 'Overnight')
            self.assertEqual(loaded[0].speed_limit_kib, 2048)
            self.assertEqual(loaded[0].notes, 'Linux ISO')
            self.assertTrue(loaded[1].hold)

            ef2 = export_ef2(jobs, root / 'q.ef2')
            ef2_entries = import_queue_file(ef2)
            self.assertEqual([e.url for e in ef2_entries], [j.url for j in jobs])
            self.assertEqual(ef2_entries[0].notes, 'Linux ISO')

            # Ensure EF2 parser strips cookies / auth headers safely
            raw_ef2 = '<\nhttps://example.com/safe.zip\ncookie: secret=123\ndescription: Clean item\n>\n'
            parsed = parse_ef2(raw_ef2)
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0].url, 'https://example.com/safe.zip')
            self.assertEqual(parsed[0].notes, 'Clean item')

            txt = export_txt(jobs, root / 'q.txt')
            self.assertEqual(len(import_queue_file(txt)), 2)

    def test_proxy_bypass_and_socks5_validation_and_handshake(self):
        self.assertEqual(validate_proxy_url('socks5://127.0.0.1:1080'), 'socks5://127.0.0.1:1080')
        self.assertEqual(validate_proxy_url('proxy.local:8080'), 'http://proxy.local:8080')
        with self.assertRaises(ValueError):
            validate_proxy_url('ftp://bad:21')
        self.assertTrue(should_bypass_proxy('localhost', 'localhost, *.internal, 10.0.0.0/8'))
        self.assertTrue(should_bypass_proxy('api.internal', 'localhost, *.internal'))
        self.assertTrue(should_bypass_proxy('10.24.0.5', '10.0.0.0/8'))
        self.assertFalse(should_bypass_proxy('releases.ubuntu.com', 'localhost, *.internal, 10.0.0.0/8'))
        self.assertTrue(len(build_proxy_handlers('socks5://127.0.0.1:1080', 'localhost')) == 3)

        # Minimal loopback RFC-1928 SOCKS5 server handshake verification
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(('127.0.0.1', 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        captured = {}

        def serve():
            conn, _ = srv.accept()
            with conn:
                greeting = conn.recv(3)
                captured['greeting'] = greeting
                conn.sendall(b'\x05\x00')
                req = conn.recv(64)
                captured['req'] = req
                conn.sendall(b'\x05\x00\x00\x01' + socket.inet_aton('127.0.0.1') + struct.pack('!H', 443))

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        try:
            sock = socks5_connect('127.0.0.1', port, 'example.com', 443, timeout=3.0)
            sock.close()
        finally:
            t.join(timeout=3.0)
            srv.close()
        self.assertEqual(captured['greeting'], b'\x05\x01\x00')
        self.assertTrue(captured['req'].startswith(b'\x05\x01\x00\x03'))

    def test_queue_completion_actions_only_fire_when_queue_drains(self):
        schedules = {'Overnight': QueueSchedule(completion_action='notify')}
        j1 = Job('1', 'https://a.test/1.bin', 'C:/1.bin', 'Other', 'Overnight', status='Completed')
        j2 = Job('2', 'https://a.test/2.bin', 'C:/2.bin', 'Other', 'Overnight', status='Queued')
        self.assertEqual(drained_queues([j1], [j1, j2], schedules), [])
        j2.status = 'Completed'
        self.assertEqual(drained_queues([j2], [j1, j2], schedules), [('Overnight', 'notify', '')])

        notes = []
        run_completion_action('notify', queue_name='Overnight', on_notify=notes.append)
        self.assertEqual(len(notes), 1)
        exited = []
        run_completion_action('exit', on_exit=lambda: exited.append(True))
        self.assertEqual(exited, [True])

    def test_manager_delete_with_file_and_chronograph_window_all_editions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = Manager(root / 'state')
            saved = root / 'done.zip'
            saved.write_bytes(b'hello')
            job = Job('j1', 'https://example.com/done.zip', str(saved), 'Archives', 'Main',
                      status='Completed', received=5, total=5)
            mgr.jobs[job.id] = job

            win = MainWindow(mgr, preview=True)
            win.show()
            self.app.processEvents()

            # Test all 4 Calibre Editions in Light and Dark glass
            for edition in CALIBRE_EDITIONS:
                for mode in ('light', 'dark'):
                    mgr.settings.calibre_edition = edition
                    mgr.settings.appearance_mode = mode
                    win.apply_appearance()
                    self.app.processEvents()
                    self.assertEqual(win.surface.tones['edition'], edition)
                    self.assertEqual(win.surface.tones['dark'], mode == 'dark')

            # Test Dial, ThrottleBank, Properties, CategoryRules, Settings
            self.assertIsInstance(win.dial, ChronographDial)
            self.assertIsInstance(win.throttle, ThrottleBank)
            self.assertTrue(win.acceptDrops())
            self.assertFalse(any('drop orb' in action.text().lower() for action in win.main_menu.actions()))
            win.table.selectRow(0)
            mgr.settings.scan_downloads = True
            win.refresh()
            self.assertEqual(win.dial.speed_text, 'DONE')
            self.assertEqual(win.m_guard.text(), 'On')
            props = JobPropertiesDialog(job, mgr.settings, win.queue_names(), win)
            props.notes.setPlainText('Verified build artifact')
            props.accept()
            self.assertEqual(job.notes, 'Verified build artifact')

            rules_dlg = CategoryRulesDialog([], win)
            rules_dlg.rule_tester.setText('https://example.com/test.iso')
            rules_dlg.close()

            settings_dlg = SettingsDialog(mgr.settings, win)
            self.assertGreaterEqual(settings_dlg.edition.count(), 4)
            settings_dlg.close()

            # Delete file from disk removes both entry and file
            mgr.delete_with_file([job])
            self.assertNotIn('j1', mgr.jobs)
            self.assertFalse(saved.exists())

            win.close()
            mgr.close()
            self.app.processEvents()

    def test_security_hardening_proxy_unc_failed_drain_and_wlq_batch(self):
        # 1. Embedded proxy credentials rejected; legacy saved credentials scrubbed on Manager load
        with self.assertRaises(ValueError):
            validate_proxy_url('socks5://alice:secret@127.0.0.1:1080')
        with self.assertRaises(ValueError):
            validate_proxy_url('http://bob:pw@proxy.local:8080')
        with self.assertRaises(ValueError):
            socks5_connect('127.0.0.1', 1080, 'bad host\x00', 443)

        # 2. HLS and HTTP Refresh honor SOCKS5 and proxy_bypass uniformly
        opts = DownloadOptions(proxy='socks5://127.0.0.1:1080', proxy_bypass='localhost, 127.0.0.1')
        hls_http = HlsHttp('https://example.com/master.m3u8', opts, threading.Event())
        self.assertIsNotNone(hls_http.opener)
        self.assertIsNotNone(refresh_opener(opts))

        # 3. UNC paths rejected in QueueSchedule and run_completion_action; Failed jobs suppress drain
        with self.assertRaises(ValueError):
            QueueSchedule(completion_action='open', completion_path=r'\\attacker\share\payload.exe')
        with self.assertRaises(ValueError):
            run_completion_action('open', r'\\attacker\share\payload.exe')

        schedules = {'Night': QueueSchedule(completion_action='shutdown')}
        ok_job = Job('ok', 'https://a.test/1.bin', 'C:/1.bin', 'Other', 'Night', status='Completed')
        err_job = Job('err', 'https://a.test/2.bin', 'C:/2.bin', 'Other', 'Night', status='Failed')
        self.assertEqual(drained_queues([ok_job], [ok_job, err_job], schedules), [])

        # 4. WLQ path traversal stripped & batch import saves once
        malicious_wlq = (
            '{"format":"wayline-queue-v1","version":1,"entries":['
            '{"url":"https://example.com/a.bin","filename":"../../Windows/evil.exe","queue":"Main\\r\\nInjected"},'
            '{"url":"https://example.com/b.bin","filename":"clean.bin","speed_limit_kib":512,"notes":"ok"}'
            ']}'
        )
        entries = parse_wlq(malicious_wlq)
        self.assertEqual(entries[0].filename, 'evil.exe')
        self.assertNotIn('\n', entries[0].queue)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / 'state'
            state_dir.mkdir()
            (state_dir / 'queue.json').write_text(
                '{"version":1,"settings":{"proxy":"socks5://user:leak@127.0.0.1:1080"},"jobs":[]}',
                encoding='utf-8',
            )
            mgr = Manager(state_dir)
            self.assertEqual(mgr.settings.proxy, 'socks5://127.0.0.1:1080')
            save_calls = []
            orig_save = mgr.save
            mgr.save = lambda force=False: (save_calls.append(force), orig_save(force=force))
            imported = mgr.import_entries(entries)
            self.assertEqual(len(imported), 2)
            self.assertEqual(len(save_calls), 1)
            self.assertEqual(Path(imported[0].target).parent, Path(mgr.settings.folder).resolve())

            # Async SHA-256 in JobPropertiesDialog
            sample = root / 'sample.bin'
            sample.write_bytes(b'chronograph-sha256-check')
            done_job = Job('sha', 'https://example.com/sample.bin', str(sample), 'Other', 'Main',
                           status='Completed', received=24, total=24)
            dlg = JobPropertiesDialog(done_job, mgr.settings, ['Main'])
            dlg._start_sha()
            import time as _time
            deadline = _time.monotonic() + 3.0
            while dlg._sha_timer.isActive() and _time.monotonic() < deadline:
                dlg._poll_sha()
                self.app.processEvents()
                _time.sleep(0.01)
            self.assertEqual(len(dlg.checksum_field.text()), 64)
            dlg.close()

            # Throttled _RangeScheduler segment snapshots
            work = root / 'partwork'
            work.mkdir()
            (work / 'part-00.bin').write_bytes(b'x' * 512)
            sched = _RangeScheduler({'segments': [[0, 1023]]}, work, threading.Event(), threading.Event())
            first = sched.maybe_snapshot_segments(1024)
            second = sched.maybe_snapshot_segments(1024)
            forced = sched.snapshot_segments(1024)
            self.assertIsNotNone(first)
            self.assertIsNone(second)
            self.assertEqual(forced[:4], [100, 100, 100, 100])
            self.assertEqual(forced[4:], [0, 0, 0, 0])

            mgr.close()

    def test_pass2_security_and_stability_hardening(self):
        # 1. Antivirus scanner, completion sound, and category rules reject UNC paths
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staged = root / 'staged.bin'
            staged.write_bytes(b'data')
            with self.assertRaises(ValueError):
                scan_file(staged, threading.Event(), r'\\attacker\share\scan.exe', '{file}')
            if os.name == 'nt':
                with self.assertRaises(ValueError):
                    play_finished(r'\\attacker\share\alert.wav')
                with self.assertRaises(ValueError):
                    play_finished(str(staged))
            with self.assertRaises(ValueError):
                CategoryRule('UNC', '.zip', '', r'\\attacker\share\drops')

            # 2. Bridge blocks unsafe script/HTML custom suffixes and sweeps expired receipts
            bridge = BrowserBridge('tok', lambda _u: None, port=0, on_takeover=lambda *_a: None)
            bridge._takeovers_open = True
            for bad_suffix in ('html', 'py', 'jnlp', 'msc'):
                with self.assertRaises(ValueError):
                    bridge._takeover_request({
                        'op': 'prepare', 'url': f'https://example.com/file.{bad_suffix}',
                        'filename': f'file.{bad_suffix}', 'bytes': 10, 'customSuffix': bad_suffix,
                    })

            # 3. Malformed IPv6 URLs never crash file_icons or AddDialog
            self.assertEqual(classify_file('bad', 'http://[broken/file.zip'), ('file', 'FILE'))
            state_dir = root / 'state2'
            state_dir.mkdir()
            (state_dir / 'queue.json').write_text(
                '{"version":1,"settings":{"login_origins":"https://evil.example","scan_executable":123},"jobs":[]}',
                encoding='utf-8',
            )
            mgr = Manager(state_dir)
            self.assertEqual(mgr.settings.login_origins, [])
            self.assertEqual(mgr.settings.scan_executable, '')

            add_dlg = AddDialog(mgr.settings)
            add_dlg.urls.setPlainText('http://[broken/file.zip')
            self.app.processEvents()
            add_dlg.close()

            # 4. Deleting a completed file while HTTP Refresh runs refuses safely without KeyError
            saved = root / 'refreshing.bin'
            saved.write_bytes(b'hello')
            job = Job('ref1', 'https://example.com/refreshing.bin', str(saved), 'Other', 'Main',
                      status='Completed', received=5, total=5)
            mgr.jobs[job.id] = job
            mgr._workers[job.id] = Worker(threading.Event(), 0.0, refresh=True)
            with self.assertRaises(OSError):
                mgr.delete_with_file([job])
            self.assertIn(job.id, mgr.jobs)
            self.assertTrue(saved.exists())
            mgr._workers.pop(job.id, None)
            mgr.close()

            # 5. GrabCache reuses open ZipFile across lookups and closes cleanly
            site_dir = root / 'snap' / 'site'
            site_dir.mkdir(parents=True)
            idx = site_dir / 'index.html'
            idx.write_text('<h1>ok</h1>', encoding='utf-8')
            GrabCache.write(
                root / 'snap' / CACHE_NAME,
                'https://example.com/',
                [GrabResponse('https://example.com/', 'text/html', b'<h1>ok</h1>', 'utf-8', etag='"v1"')],
                lambda: None,
            )
            with GrabCache(str(idx), 'https://example.com/') as cache:
                self.assertIsNotNone(cache._zip)
                hit = cache.lookup('https://example.com/', {'text/html'}, 1024)
                self.assertIsNotNone(hit)
                self.assertEqual(hit.etag, '"v1"')
            self.assertIsNone(cache._zip)

            # 6. transfer._Redirects rejects control-char targets and strips Proxy-authorization
            import urllib.request
            req = urllib.request.Request('https://example.com/a', headers={'Proxy-authorization': 'Basic abc'})
            redir = _Redirects()
            with self.assertRaises(ValueError):
                redir.redirect_request(req, None, 302, 'Found', {}, 'https://example.com/b\r\nX: y')
            next_req = redir.redirect_request(req, None, 302, 'Found', {}, 'https://example.com/b')
            self.assertFalse(next_req.has_header('Proxy-authorization'))

    def test_veloget_branding_light_panels_and_one_click_toggles(self):
        from PySide6.QtWidgets import QLabel
        from download_window import DownloadWindow
        from main import MainWindow
        from main import ICON
        from manager import Job, Manager
        from dialogs import SpeedLimitDialog
        from theme import GlassPanel, colors

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = Manager(root)
            try:
                mgr.settings.appearance_mode = 'light'
                mgr.settings.limit_kib = 512
                mgr.settings.global_limit_kib = 2048
                mgr.settings.scan_downloads = False
                mgr.settings.bridge_enabled = False
                win = MainWindow(mgr, preview=True)
                try:
                    self.assertEqual(win.windowTitle(), 'VeloGet')
                    labels = [w.text() for w in win.findChildren(QLabel)]
                    self.assertIn('VeloGet', labels)
                    self.assertNotIn('CHRONO IV', labels)
                    self.assertFalse(hasattr(win, 'stats'))
                    self.assertFalse(hasattr(win, 'location'))
                    self.assertTrue(hasattr(win, 'count_label'))

                    # Speed limit ON shows 1-click Turn off button; clicking it clears global & per-file caps
                    win.refresh()
                    self.assertFalse(win.speed_off_button.isHidden())
                    win.turn_off_speed_limits()
                    self.assertEqual(mgr.settings.limit_kib, 0)
                    self.assertEqual(mgr.settings.global_limit_kib, 0)
                    self.assertTrue(win.speed_off_button.isHidden())
                    self.assertTrue(win.throttle._cap_buttons[0][0].isChecked())

                    # SpeedLimitDialog has dedicated Turn off button
                    mgr.settings.global_limit_kib = 1024
                    sdlg = SpeedLimitDialog(mgr.settings, win)
                    sdlg.turn_off_btn.click()
                    self.assertTrue(sdlg.turned_off)
                    self.assertEqual(sdlg.global_limit_kib, 0)
                    self.assertEqual(sdlg.limit_kib, 0)
                    sdlg.close()

                    # Defender toggle flips scan_downloads cleanly
                    self.assertFalse(win.defender_toggle.isChecked())
                    win.toggle_defender()
                    self.assertTrue(mgr.settings.scan_downloads)
                    self.assertTrue(win.defender_toggle.isChecked())
                    self.assertEqual(win.defender_toggle.text(), 'Virus scan: On')

                    # Light mode DownloadWindow metric cards resolve light GlassPanel tones & clean label
                    from PySide6.QtGui import QColor
                    job = Job('j1', 'https://example.com/movie.mp4', str(root / 'movie.mp4'), 'Media', 'Main',
                              status='Failed', received=1024, total=4096, error='HTTP Error 403: Signed URL expired')
                    mgr.jobs[job.id] = job
                    win.refresh()
                    self.assertFalse(win.refresh_banner.isHidden())
                    self.assertEqual(win.dial_primary.text(), 'Refresh link')
                    dw = DownloadWindow(job, win)
                    try:
                        self.assertEqual(dw.disclosure.text(), 'Location && source')
                        for panel in dw.findChildren(GlassPanel):
                            self.assertFalse(panel.tones['dark'])
                            self.assertGreater(QColor(panel.tones['material']).lightness(), 180)
                    finally:
                        dw.close()

                    mgr.refresh_address(job, 'https://example.com/movie.mp4?token=fresh',
                                        source_page='https://example.com/watch', auto_resume=False)
                    self.assertTrue(job.source_refreshed)
                    self.assertEqual(job.received, 1024)
                    self.assertEqual(job.source_page, 'https://example.com/watch')
                finally:
                    win.close()
            finally:
                mgr.close()

    def test_refresh_download_address_preserves_verified_partial_and_rejects_mismatch(self):
        import http.server
        import socketserver
        import threading
        from transfer import DownloadOptions, DownloadPaused, run_download

        payload_a = b'VeloGet-Verified-Chunk-' * 12_000  # ~276 KiB
        payload_b = b'Different-Content-Bytes-' * 12_000
        state_holder = {'serve': payload_a, 'ranges': []}

        class RangeHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                if self.path.startswith('/expired'):
                    self.send_error(403, 'Signed URL expired')
                    return
                data = state_holder['serve']
                etag = '"veloget-v1"'
                rng = self.headers.get('Range')
                if rng and rng.startswith('bytes='):
                    start_s, end_s = rng[6:].split('-', 1)
                    start = int(start_s)
                    end = int(end_s) if end_s else len(data) - 1
                    end = min(end, len(data) - 1)
                    state_holder['ranges'].append((self.path, start, end))
                    chunk = data[start:end + 1]
                    self.send_response(206)
                    self.send_header('ETag', etag)
                    self.send_header('Content-Range', f'bytes {start}-{end}/{len(data)}')
                    self.send_header('Content-Length', str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header('ETag', etag)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        with Server(('127.0.0.1', 0), RangeHandler) as srv:
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    target = root / 'archive.bin'
                    stop1 = threading.Event()
                    seen_bytes = {'val': 0}

                    def prog1(done, total):
                        seen_bytes['val'] = done
                        if done >= 48_000:
                            stop1.set()

                    with self.assertRaises(DownloadPaused):
                        run_download(f'http://127.0.0.1:{port}/file?token=old', target,
                                     DownloadOptions(connections=2, retries=0), stop1, prog1)

                    state_holder['ranges'].clear()
                    prog_after = []
                    run_download(f'http://127.0.0.1:{port}/file?token=new', target,
                                 DownloadOptions(connections=2, retries=0, allow_refreshed_source=True),
                                 threading.Event(), lambda d, t: prog_after.append(d))
                    self.assertEqual(target.read_bytes(), payload_a)
                    # Verify resume skipped already-downloaded bytes rather than fetching only from 0
                    self.assertGreater(min(prog_after), 0)

                    # Now test mismatch safeguard: if new URL serves different bytes with same size/etag, restart cleanly
                    target2 = root / 'mismatch.bin'
                    stop2 = threading.Event()
                    with self.assertRaises(DownloadPaused):
                        run_download(f'http://127.0.0.1:{port}/file?token=old2', target2,
                                     DownloadOptions(connections=2, retries=0), stop2,
                                     lambda d, t: stop2.set() if d >= 48_000 else None)
                    state_holder['serve'] = payload_b
                    # Match byte length precisely to trigger prefix check rather than size check
                    payload_b_exact = payload_b[:len(payload_a)]
                    state_holder['serve'] = payload_b_exact
                    run_download(f'http://127.0.0.1:{port}/file?token=new2', target2,
                                 DownloadOptions(connections=2, retries=0, allow_refreshed_source=True),
                                 threading.Event(), lambda d, t: None)
                    self.assertEqual(target2.read_bytes(), payload_b_exact)
            finally:
                srv.shutdown()

    def test_standard_units_settings_32_connections_and_close_to_tray(self):
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QSystemTrayIcon
        from manager import format_bytes
        from unittest.mock import MagicMock, patch

        self.assertEqual(format_bytes(0), '0 B')
        self.assertEqual(format_bytes(512), '512 B')
        self.assertEqual(format_bytes(1536), '1.5 KB')
        self.assertEqual(format_bytes(round(214.1 * 1024 * 1024)), '214.1 MB')
        self.assertEqual(format_bytes(round(1.25 * 1024 * 1024 * 1024)), '1.25 GB')
        self.assertEqual(format_bytes(2 * 1024 * 1024 * 1024 * 1024), '2.00 TB')
        for sample in (512, 2048, 2 * 1024 * 1024, 3 * 1024 * 1024 * 1024):
            self.assertNotIn('iB', format_bytes(sample))

        with tempfile.TemporaryDirectory() as tmp:
            mgr = Manager(Path(tmp))
            try:
                self.assertEqual(mgr.settings.connections, 8)
                self.assertTrue(mgr.settings.close_to_tray)

                sdlg = SettingsDialog(mgr.settings)
                try:
                    self.assertEqual(sdlg.limit_kib.suffix(), ' KB/s')
                    self.assertEqual(sdlg.global_limit.suffix(), ' KB/s')
                    self.assertEqual(sdlg.quota_mib.suffix(), ' MB')
                    self.assertEqual(sdlg.connections.maximum(), 32)
                    self.assertTrue(sdlg.close_to_tray.isChecked())
                    sdlg.connections.setValue(32)
                    sdlg.close_to_tray.setChecked(False)
                    sdlg.accept()
                    self.assertEqual(sdlg.settings.connections, 32)
                    self.assertFalse(sdlg.settings.close_to_tray)
                finally:
                    sdlg.close()

                win = MainWindow(mgr)
                try:
                    fake_tray = MagicMock(spec=QSystemTrayIcon)
                    win.tray = fake_tray
                    mgr.settings.close_to_tray = True
                    win.show()
                    self.app.processEvents()

                    close_ev = QCloseEvent()
                    win.closeEvent(close_ev)
                    self.assertFalse(close_ev.isAccepted())
                    self.assertFalse(win.isVisible())
                    fake_tray.show.assert_called()
                    fake_tray.hide.assert_not_called()
                    fake_tray.showMessage.assert_not_called()

                    win._force_quit = True
                    quit_ev = QCloseEvent()
                    win.closeEvent(quit_ev)
                    self.assertTrue(quit_ev.isAccepted())
                finally:
                    win.timer.stop()
                    win.stop_bridge()
            finally:
                mgr.close()

    def test_unlimited_rolling_quota_skips_disk_writes_and_8_conn_keepalive(self):
        import http.server
        import socketserver
        from transfer import BandwidthPool, DownloadOptions, RollingQuota, run_download

        payload = b'FastVeloGetChunk' * 256_000  # ~4.1 MB

        class KeepAliveRangeHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, format, *args):
                pass

            def do_GET(self):
                rng = self.headers.get('Range')
                if rng and rng.startswith('bytes='):
                    s_str, e_str = rng[6:].split('-', 1)
                    start = int(s_str)
                    end = min(int(e_str) if e_str else len(payload) - 1, len(payload) - 1)
                    chunk = payload[start:end + 1]
                    self.send_response(206)
                    self.send_header('ETag', '"fast-v1"')
                    self.send_header('Content-Range', f'bytes {start}-{end}/{len(payload)}')
                    self.send_header('Content-Length', str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header('ETag', '"fast-v1"')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / 'quota.json'
            quota = RollingQuota(ledger)
            self.assertFalse(ledger.exists())
            quota.take(1024 * 1024, threading.Event())
            self.assertFalse(ledger.exists())

            pool = BandwidthPool(quota=quota)
            with Server(('127.0.0.1', 0), KeepAliveRangeHandler) as srv:
                port = srv.server_address[1]
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    target = root / 'fast.bin'
                    run_download(
                        f'http://127.0.0.1:{port}/fast.bin',
                        target,
                        DownloadOptions(connections=8, shared_bandwidth=pool),
                        threading.Event(),
                        lambda d, t: None,
                    )
                    self.assertEqual(target.read_bytes(), payload)
                    self.assertFalse(ledger.exists())
                finally:
                    srv.shutdown()


    def test_hls_probe_variants_and_encrypted_rejection(self):
        import http.server
        import threading
        from hls import probe_hls_variants

        master = (
            '#EXTM3U\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360\n'
            'low/stream.m3u8\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080\n'
            'high/stream.m3u8\n'
        )
        encrypted = (
            '#EXTM3U\n'
            '#EXT-X-KEY:METHOD=AES-128,URI="https://example.com/key"\n'
            '#EXT-X-STREAM-INF:BANDWIDTH=1200000,RESOLUTION=1280x720\n'
            'enc/stream.m3u8\n'
        )

        class HlsHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_GET(self):
                body = (encrypted if 'enc' in self.path else master).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with http.server.HTTPServer(('127.0.0.1', 0), HlsHandler) as srv:
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                variants = probe_hls_variants(f'http://127.0.0.1:{port}/master.m3u8')
                self.assertEqual(len(variants), 2)
                self.assertIn('1080p', variants[0].label)
                self.assertIn('360p', variants[1].label)
                with self.assertRaises(ValueError):
                    probe_hls_variants(f'http://127.0.0.1:{port}/encrypted.m3u8')
            finally:
                srv.shutdown()

    def test_security_refresh_dialog_quit_reset_hls_tail_key_and_system_proxy(self):
        import http.server
        from unittest.mock import patch
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QMessageBox, QPushButton, QSystemTrayIcon
        from dialogs import RefreshLinkDialog
        from hls import probe_hls_variants
        from main import ICON
        from manager import Job, Manager, Worker
        from transfer import DownloadOptions, _WorkerKeepAlive

        with tempfile.TemporaryDirectory() as tmp:
            mgr = Manager(Path(tmp))
            try:
                # 1. RefreshLinkDialog imports QUrl/QDesktopServices cleanly and sanitizes source_page
                good_job = Job('r1', 'https://example.com/a.zip', str(Path(tmp) / 'a.zip'), 'Archives',
                               source_page='https://example.com/watch')
                dlg1 = RefreshLinkDialog(good_job)
                try:
                    btn_texts = [b.text() for b in dlg1.findChildren(QPushButton)]
                    self.assertIn('Open webpage', btn_texts)
                finally:
                    dlg1.close()

                for bad_page in ('file:///C:/Windows/win.ini', 'javascript:alert(1)'):
                    bad_job = Job('r2', 'https://example.com/b.zip', str(Path(tmp) / 'b.zip'), 'Archives',
                                  source_page=bad_page)
                    dlg2 = RefreshLinkDialog(bad_job)
                    try:
                        btn_texts = [b.text() for b in dlg2.findChildren(QPushButton)]
                        self.assertNotIn('Open webpage', btn_texts)
                    finally:
                        dlg2.close()

                # 2. Saying No to Quit confirmation resets _force_quit so close-to-tray still works
                win = MainWindow(mgr)
                try:
                    from unittest.mock import MagicMock, patch
                    win.tray = MagicMock(spec=QSystemTrayIcon)
                    mgr.settings.close_to_tray = True
                    mgr._workers['busy'] = Worker(threading.Event(), 0.0)
                    win._force_quit = True
                    with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.No):
                        ev1 = QCloseEvent()
                        win.closeEvent(ev1)
                        self.assertFalse(ev1.isAccepted())
                        self.assertFalse(win._force_quit)
                    mgr._workers.clear()

                    win.show()
                    self.app.processEvents()
                    ev2 = QCloseEvent()
                    win.closeEvent(ev2)
                    self.assertFalse(ev2.isAccepted())
                    self.assertFalse(win.isVisible())
                finally:
                    win.timer.stop()
                    win.stop_bridge()
            finally:
                mgr.close()

        # 3. probe_hls_variants rejects encryption even after >32 variants
        lines = ['#EXTM3U']
        for i in range(35):
            lines.append(f'#EXT-X-STREAM-INF:BANDWIDTH={500_000 + i * 1000},RESOLUTION=1280x720')
            lines.append(f'v{i}/stream.m3u8')
        lines.append('#EXT-X-KEY:METHOD=AES-128,URI="https://example.com/key"')
        playlist = ('\n'.join(lines) + '\n').encode('utf-8')

        class LateKeyHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', str(len(playlist)))
                self.end_headers()
                self.wfile.write(playlist)

        with http.server.HTTPServer(('127.0.0.1', 0), LateKeyHandler) as srv:
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                with self.assertRaises(ValueError):
                    probe_hls_variants(f'http://127.0.0.1:{port}/late.m3u8')
            finally:
                srv.shutdown()

        # 4. _WorkerKeepAlive respects system proxy settings
        with patch('transfer.urllib.request.getproxies', return_value={'http': 'http://127.0.0.1:8888'}):
            pool = _WorkerKeepAlive(DownloadOptions())
            self.assertTrue(pool._has_system_proxy)

    def test_typography_about_dialog_and_auto_clipboard_detection(self):
        from PySide6.QtWidgets import QLabel
        from dialogs import AboutDialog
        from main import ICON, VERSION
        from theme import RADIUS, SPACE, TYPE, colors, styles

        self.assertEqual(SPACE['xs'], 4)
        self.assertEqual(RADIUS['md'], 8)
        self.assertEqual(TYPE['body'], 10)
        for mode in ('dark', 'light'):
            qss = styles(colors(mode))
            self.assertNotIn('Cascadia Code', qss)
            self.assertNotIn('Consolas', qss)
            self.assertNotIn('font-weight: 650', qss)
            self.assertIn('Segoe UI Variable', qss)

        about = AboutDialog(VERSION, ICON)
        try:
            self.assertEqual(about.windowTitle(), 'About VeloGet')
            texts = [lbl.text() for lbl in about.findChildren(QLabel)]
            self.assertTrue(any(VERSION in t for t in texts))
            self.assertIn('Rahmat Rezaei', texts)
        finally:
            about.close()

        with tempfile.TemporaryDirectory() as tmp:
            mgr = Manager(Path(tmp))
            try:
                self.assertTrue(mgr.settings.clipboard)
                self.assertTrue(mgr.settings.bridge_enabled)
                mgr.settings.bridge_enabled = False
                win = MainWindow(mgr)
                try:
                    menu_texts = [act.text() for act in win.main_menu.actions()]
                    self.assertIn('About VeloGet…', menu_texts)

                    QApplication.clipboard().setText('https://example.com/archive.zip')
                    win.clipboard_changed()
                    self.assertFalse(win.clip_panel.isHidden())
                    self.assertIn('archive.zip', win.clip_label.text())

                    win._dismiss_clipboard_bar()
                    self.assertTrue(win.clip_panel.isHidden())
                    win.clipboard_changed()
                    self.assertTrue(win.clip_panel.isHidden())

                    QApplication.clipboard().setText('https://example.com/setup.exe')
                    win.clipboard_changed()
                    self.assertFalse(win.clip_panel.isHidden())
                    self.assertIn('setup.exe', win.clip_label.text())
                finally:
                    QApplication.clipboard().clear()
                    win.timer.stop()
                    win.stop_bridge()
            finally:
                mgr.close()

    def test_browser_download_dialog_wakeup_and_extension_theme(self):
        from PySide6.QtCore import QEvent
        from dialogs import BrowserDownloadDialog
        from download_window import DownloadWindow

        css = (Path(__file__).resolve().parent / 'browser-extension' / 'popup.css').read_text(encoding='utf-8')
        self.assertIn('#0d0f16', css.lower())
        self.assertIn('#ff5a36', css.lower())
        self.assertNotIn('#573c98', css.lower())
        self.assertNotIn('#f5f2fa', css.lower())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = Manager(root / 'state')
            try:
                self.assertTrue(mgr.settings.confirm_browser_downloads)

                # SettingsDialog exposes and persists confirm_browser_downloads
                sdlg = SettingsDialog(mgr.settings)
                try:
                    self.assertTrue(sdlg.confirm_browser_downloads.isChecked())
                    sdlg.confirm_browser_downloads.setChecked(False)
                    sdlg.accept()
                    self.assertFalse(sdlg.settings.confirm_browser_downloads)
                finally:
                    sdlg.close()

                # BrowserDownloadDialog Start Download, Download Later, and Cancel
                custom_dir = root / 'custom'
                custom_dir.mkdir()
                dlg_start = BrowserDownloadDialog(
                    mgr.settings,
                    'https://example.com/ubuntu.iso',
                    filename='ubuntu.iso',
                    expected_bytes=4096,
                    queues=['Main', 'Browser', 'Video'],
                    default_queue='Browser',
                    is_takeover=True,
                )
                dlg_start.name_field.setText('renamed.iso')
                dlg_start.folder_field.setText(str(custom_dir))
                dlg_start.queue_combo.setCurrentText('Video')
                dlg_start.start_btn.click()
                self.assertEqual(dlg_start.action, 'start')
                self.assertEqual(dlg_start.chosen_name, 'renamed.iso')
                self.assertEqual(dlg_start.chosen_folder, str(custom_dir))
                self.assertEqual(dlg_start.chosen_queue, 'Video')
                dlg_start.close()

                dlg_later = BrowserDownloadDialog(
                    mgr.settings,
                    'https://example.com/later.zip',
                    is_takeover=False,
                )
                dlg_later.later_btn.click()
                self.assertEqual(dlg_later.action, 'later')
                self.assertIsNone(dlg_later.chosen_due)
                dlg_later.close()

                # Bridge.mark_held works without legacy confirm=True in prepare
                bridge = BrowserBridge('tok', lambda _u: None, port=0, on_takeover=lambda *_a: None)
                bridge._takeovers_open = True
                _, prep = bridge._takeover_request({
                    'op': 'prepare', 'url': 'https://example.com/held.zip', 'filename': 'held.zip', 'bytes': 512,
                })
                bridge._takeover_request({'op': 'commit', 'receipt': prep['receipt']})
                self.assertTrue(bridge.mark_held(prep['receipt']))
                _, st = bridge._takeover_request({'op': 'status', 'receipt': prep['receipt']})
                self.assertEqual(st['state'], 'later')

                # MainWindow takeover & manual browser URL flow + ActivationChange clipboard check
                mgr.settings.bridge_enabled = True
                mgr.settings.confirm_browser_downloads = True
                mgr.settings.show_transfer_window = True
                win = MainWindow(mgr)
                try:
                    win.start_bridge()
                    self.app.processEvents()
                    self.assertIsNotNone(win.bridge)

                    # Manual browser URL prompts BrowserDownloadDialog and DownloadWindow on accept
                    win.bridge_queue.put(('https://127.0.0.1:1/sample.bin', 'https://example.com/dl'))
                    win._handle_bridge_wakeup()
                    self.app.processEvents()
                    self.assertEqual(len(win._browser_dialogs), 1)
                    prompt = next(iter(win._browser_dialogs))
                    self.assertIsInstance(prompt, BrowserDownloadDialog)
                    prompt.folder_field.setText(str(custom_dir))
                    prompt.start_btn.click()
                    self.app.processEvents()
                    self.assertEqual(len(mgr.jobs), 1)
                    self.assertEqual(len(win.download_windows), 1)
                    self.assertIsInstance(next(iter(win.download_windows.values())), DownloadWindow)

                    # Clean activation event does not crash (merged changeEvent)
                    win.show()
                    win.changeEvent(QEvent(QEvent.Type.ActivationChange))
                    self.app.processEvents()
                finally:
                    for dw in list(win.download_windows.values()):
                        dw.close()
                    win.timer.stop()
                    win.stop_bridge()
                    self.app.processEvents()
            finally:
                mgr.close()

    def test_v2_smart_clipboard_and_dial_cache(self):
        from chronograph import ChronographDial
        from theme import colors

        with tempfile.TemporaryDirectory() as tmp:
            mgr = Manager(Path(tmp))
            try:
                mgr.settings.bridge_enabled = False
                mgr.settings.clipboard_files_only = True
                win = MainWindow(mgr)
                try:
                    # Webpage URLs without file extensions are ignored when clipboard_files_only is True
                    QApplication.clipboard().setText('https://example.com/articles/news')
                    win.clipboard_changed()
                    self.assertTrue(win.clip_panel.isHidden())

                    # Subtitle & query-filename links ARE detected cleanly
                    QApplication.clipboard().setText('https://cdn.example.com/dl?file=episode01.srt')
                    win.clipboard_changed()
                    self.assertFalse(win.clip_panel.isHidden())
                    self.assertIn('episode01.srt', win.clip_label.text())

                    # Cached bezel pixmap & layout memoization in ChronographDial
                    dial = win.dial
                    p = colors('dark')
                    pix1 = dial._bezel_pixmap(p)
                    pix2 = dial._bezel_pixmap(p)
                    self.assertIs(pix1, pix2)
                    rows1 = dial._readout_layout()
                    rows2 = dial._readout_layout()
                    self.assertIs(rows1, rows2)
                finally:
                    QApplication.clipboard().clear()
                    win.timer.stop()
                    win.stop_bridge()
            finally:
                mgr.close()

    def test_onboarding_guide_and_strict_takeover_cancel(self):
        from dialogs import BrowserDownloadDialog
        from main import ICON
        from onboarding import OnboardingDialog, VisualGuideCanvas

        with tempfile.TemporaryDirectory() as tmp:
            mgr = Manager(Path(tmp))
            try:
                mgr.settings.bridge_enabled = True
                mgr.settings.confirm_browser_downloads = True
                synced = [False]
                opened = []
                dlg = OnboardingDialog(
                    lambda: colors('dark'),
                    ICON,
                    is_synced_fn=lambda: synced[0],
                    open_extension_fn=opened.append,
                    token_provider=lambda: mgr.settings.bridge_token,
                )
                try:
                    self.assertIsInstance(dlg.visual, VisualGuideCanvas)
                    self.assertEqual(dlg._step, 0)
                    dlg.firefox_btn.click()
                    dlg._go(1)
                    dlg.copy_ext_url_btn.click()
                    self.assertEqual(QApplication.clipboard().text(), 'about:debugging#/runtime/this-firefox')
                    dlg.open_folder_btn.click()
                    self.assertEqual(opened, ['Firefox'])
                    dlg._go(2)
                    self.assertIn('Waiting', dlg.sync_status_lbl.text())
                    synced[0] = True
                    dlg._poll_sync()
                    self.assertIn('Connected & synced!', dlg.sync_status_lbl.text())
                finally:
                    QApplication.clipboard().clear()
                    dlg._poll_timer.stop()
                    dlg.visual._timer.stop()
                    dlg.close()

                win = MainWindow(mgr)
                try:
                    win.start_bridge()
                    self.app.processEvents()
                    self.assertIsNotNone(win.bridge)
                    win.bridge.verify_takeover = lambda *_a, **_kw: True
                    _, prep = win.bridge._takeover_request({
                        'op': 'prepare', 'url': 'https://example.com/movie.srt',
                        'filename': 'movie.srt', 'bytes': 2048, 'confirm': True,
                    })
                    receipt = prep['receipt']
                    win.bridge._takeover_request({'op': 'commit', 'receipt': receipt})
                    win._handle_bridge_wakeup()
                    self.app.processEvents()

                    # Opening confirmation prompt immediately claims the handoff so Chrome clears cleanly
                    self.assertEqual(win.bridge._takeover_request({'op': 'status', 'receipt': receipt})[1],
                                     {'state': 'claimed'})
                    self.assertEqual(len(win._browser_dialogs), 1)
                    prompt = next(iter(win._browser_dialogs))
                    self.assertIsInstance(prompt, BrowserDownloadDialog)

                    # Cancelling prompt marks 'cancelled' (never 'failed') and adds no job
                    prompt.cancel_btn.click()
                    self.app.processEvents()
                    self.assertEqual(win.bridge._takeover_request({'op': 'status', 'receipt': receipt})[1],
                                     {'state': 'cancelled'})
                    self.assertEqual(mgr.jobs, {})
                finally:
                    win.timer.stop()
                    win.stop_bridge()
                    self.app.processEvents()
            finally:
                mgr.close()

    def test_claimed_abandon_closes_dialog_and_claimed_ack_starts_staged_handoff_and_hidden_wm_close_quits(self):
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QSystemTrayIcon
        from unittest.mock import MagicMock, patch
        from dialogs import BrowserDownloadDialog, JobPropertiesDialog
        from manager import AWAITING_BROWSER, Job

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = Manager(root / 'state')
            mgr.settings.folder = str(root / 'downloads')
            mgr.settings.bridge_enabled = True
            mgr.settings.confirm_browser_downloads = True
            mgr.settings.close_to_tray = True
            win = MainWindow(mgr)
            try:
                win.start_bridge()
                self.app.processEvents()
                win.bridge._verify_takeover = lambda *_a, **_kw: True

                # 1. If Chrome abandons while claimed, open BrowserDownloadDialog is rejected so VeloGet never duplicates
                _, prep1 = win.bridge._takeover_request({
                    'op': 'prepare', 'url': 'https://example.com/zoom.exe',
                    'filename': 'zoom.exe', 'bytes': 4096, 'mode': 'exclusive', 'confirm': True,
                })
                r1 = prep1['receipt']
                win.bridge._takeover_request({'op': 'commit', 'receipt': r1, 'mode': 'exclusive'})
                win._handle_bridge_wakeup()
                self.app.processEvents()
                self.assertEqual(len(win._browser_dialogs), 1)
                win.bridge._takeover_request({'op': 'abandon', 'receipt': r1, 'mode': 'exclusive'})
                win._handle_bridge_wakeup()
                self.app.processEvents()
                self.assertEqual(len(win._browser_dialogs), 0)
                self.assertEqual(mgr.jobs, {})

                # 2. Clicking Start before Chrome acks stages AWAITING_BROWSER, then claimed_ack activates it
                _, prep2 = win.bridge._takeover_request({
                    'op': 'prepare', 'url': 'https://127.0.0.1:1/drive.zip',
                    'filename': 'drive.zip', 'bytes': 2048, 'mode': 'exclusive',
                })
                r2 = prep2['receipt']
                win.bridge._takeover_request({'op': 'commit', 'receipt': r2, 'mode': 'exclusive'})
                win._handle_bridge_wakeup()
                self.app.processEvents()
                prompt2 = next(iter(win._browser_dialogs))
                self.assertIsInstance(prompt2, BrowserDownloadDialog)
                prompt2.start_btn.click()
                self.app.processEvents()
                self.assertIn(r2, mgr.jobs)
                self.assertEqual(mgr.jobs[r2].status, AWAITING_BROWSER)

                win.bridge._takeover_request({'op': 'ack', 'receipt': r2, 'mode': 'exclusive'})
                win._handle_bridge_wakeup()
                self.app.processEvents()
                self.assertNotEqual(mgr.jobs[r2].status, AWAITING_BROWSER)

                # 3. JobPropertiesDialog multi-hash verification match & mismatch
                sample = root / 'sample.bin'
                sample.write_bytes(b'hello-veloget')
                job = Job('hash1', 'https://example.com/sample.bin', str(sample), 'Other', status='Completed')
                jdlg = JobPropertiesDialog(job, mgr.settings, ['Main'], parent=win)
                try:
                    import hashlib
                    expected_md5 = hashlib.md5(b'hello-veloget').hexdigest()
                    jdlg.hash_algo.setCurrentText('MD5')
                    jdlg.checksum_field.setText(expected_md5)
                    jdlg.expected_hash.setText(expected_md5.upper())
                    self.assertIn('Verified match', jdlg.hash_match_label.text())
                    jdlg.expected_hash.setText('0' * 32)
                    self.assertIn('Mismatch', jdlg.hash_match_label.text())
                finally:
                    jdlg.close()

                # 4. Hidden tray window receiving WM_CLOSE (e.g. MSI upgrade) exits cleanly instead of re-hiding
                import time
                mgr.cancel([mgr.jobs[r2]])
                for _ in range(40):
                    mgr.tick()
                    self.app.processEvents()
                    if not win.background_busy:
                        break
                    time.sleep(0.05)
                for mon in list(win.download_windows.values()):
                    mon.close()
                self.app.processEvents()
                win.tray = MagicMock(spec=QSystemTrayIcon)
                win.show()
                self.app.processEvents()
                win.hide_to_tray()
                self.assertFalse(win.isVisible())
                ev = QCloseEvent()
                with patch('main.QTimer.singleShot'):
                    win.closeEvent(ev)
                self.assertTrue(ev.isAccepted())
            finally:
                win.timer.stop()
                win.stop_bridge()
                self.app.processEvents()
                mgr.close()

    def test_ui_ghosting_composition_parse_color_mnemonics_orphan_checkbox_and_hash_reset(self):
        from PySide6.QtGui import QColor, QImage, QPainter
        from dialogs import AddDialog, BrowserDownloadDialog, JobPropertiesDialog, RefreshLinkDialog
        from main import ICON
        from manager import Job
        from onboarding import OnboardingDialog
        from theme import colors, parse_color
        from windows_glass import _DialogScrim

        # 1. parse_color parses CSS rgba strings accurately
        c = parse_color('rgba(242, 246, 248, 42)')
        self.assertTrue(c.isValid())
        self.assertEqual((c.red(), c.green(), c.blue(), c.alpha()), (242, 246, 248, 42))

        # 2. _DialogScrim clears backing-store pixels with CompositionMode_Source (zero ghosting)
        scrim = _DialogScrim(None)
        scrim.resize(40, 40)
        scrim.tint = QColor(21, 25, 35, 228)
        img = QImage(40, 40, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(QColor(255, 0, 0, 255))
        scrim.render(img)
        px = img.pixelColor(20, 20)
        self.assertLess(px.red(), 30)
        scrim.deleteLater()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = Manager(root / 'state')
            mgr.settings.folder = str(root / 'downloads')
            win = MainWindow(mgr, preview=True)
            try:
                # 3. OnboardingDialog paints cleanly on all 4 steps & both themes, and escapes &&
                for mode in ('dark', 'light'):
                    dlg = OnboardingDialog(
                        lambda m=mode: colors(m), ICON,
                        is_synced_fn=lambda: True, open_extension_fn=lambda _f: None,
                        token_provider=lambda: 'tok', parent=win,
                    )
                    try:
                        for browser in ('chromium', 'firefox'):
                            dlg._select_browser(browser)
                            for step in range(4):
                                dlg._go(step)
                                pm = dlg.grab()
                                self.assertFalse(pm.isNull())
                        self.assertEqual(dlg.next_btn.text(), 'Finish && Start Using VeloGet')
                    finally:
                        dlg.close()

                # 4. AddDialog hides use_category_folder when no rule sets a folder
                mgr.settings.category_rules = []
                adlg = AddDialog(mgr.settings, parent=win)
                adlg.show()
                self.app.processEvents()
                self.assertFalse(adlg.use_category_folder.isVisible())
                adlg.close()

                # 5. Mnemonics & dialog escaping checks
                sample = root / 'sample.bin'
                sample.write_bytes(b'abc')
                job = Job('j1', 'https://example.com/sample.bin', str(sample), 'Other', status='Completed')
                bdlg = BrowserDownloadDialog(mgr.settings, job.url, filename='sample.bin', parent=win)
                from PySide6.QtWidgets import QLabel, QPushButton
                try:
                    # Ensure queue_combo has a buddy QLabel (Alt+Q)
                    buddies = [lbl for lbl in bdlg.findChildren(QLabel) if lbl.buddy() is bdlg.queue_combo]
                    self.assertTrue(buddies)
                finally:
                    bdlg.close()

                rdlg = RefreshLinkDialog(job, parent=win)
                try:
                    self.assertTrue(any('Update && Resume' in b.text() for b in rdlg.findChildren(QPushButton)))
                finally:
                    rdlg.close()

                menu_titles = [act.text() for act in win.main_menu.actions() if act.text()]
                self.assertTrue(all(' & ' not in title for title in menu_titles), menu_titles)

                # 6. JobPropertiesDialog switching hash_algo restores calc_btn
                jdlg = JobPropertiesDialog(job, mgr.settings, ['Main'], parent=win)
                try:
                    jdlg.calc_btn.setEnabled(False)
                    jdlg.hash_algo.setCurrentText('MD5')
                    self.assertTrue(jdlg.calc_btn.isEnabled())
                finally:
                    jdlg.close()

                # 7. notify uses child _banner_timer instead of orphaned singleShot
                win.notify('Test notification')
                self.assertFalse(win.banner.isHidden())
                self.assertEqual(win.banner.text(), 'Test notification')
                self.assertTrue(win._banner_timer.isActive())
            finally:
                win._force_quit = True
                win.close()
                self.app.processEvents()
                mgr.close()


if __name__ == '__main__':
    unittest.main()
