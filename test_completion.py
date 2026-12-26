"""Completion dialog checks, including real loopback downloads through MainWindow.tick."""

import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit

from main import MainWindow
from manager import Job, Manager, format_bytes


PAYLOAD = b'Completed download fixture\n' * 2048


class DownloadHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length', str(len(PAYLOAD)))
        self.end_headers()
        self.wfile.write(PAYLOAD)


class CompletionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyle('Fusion')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='.completion-test-', dir=Path(__file__).parent)
        self.root = Path(self.temp.name)
        self.manager = Manager(self.root / 'state')
        self.manager.settings.folder = str(self.root / 'downloads')
        self.manager.settings.connections = 1
        self.manager.settings.retries = 0
        self.manager.settings.queue_retry_limit = 0
        self.manager.settings.clipboard = False
        self.window = MainWindow(self.manager, preview=True)
        self.proxy_patch = patch('urllib.request.getproxies', return_value={})
        self.proxy_patch.start()

    def tearDown(self):
        self.manager.begin_close()
        deadline = time.monotonic() + 5
        while self.manager.busy and time.monotonic() < deadline:
            self.manager.tick()
            time.sleep(0.01)
        if self.window.completion_prompt is not None:
            self.window.completion_prompt.reject()
        for monitor in list(self.window.download_windows.values()):
            monitor.close()
        self.window.grabber_scheduler.shutdown()
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.manager.close()
        self.proxy_patch.stop()
        self.temp.cleanup()

    def download(self, server, name):
        (job,) = self.manager.add([f'http://127.0.0.1:{server.server_port}/{name}'])
        return self.finish_download(job)

    def finish_download(self, job):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.window.tick()
            self.app.processEvents()
            if job.status in {'Completed', 'Failed'}:
                break
            time.sleep(0.01)
        self.assertEqual(job.status, 'Completed', job.error)
        self.assertEqual(Path(job.target).read_bytes(), PAYLOAD)
        return job

    def server(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), DownloadHandler)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def assert_details(self, prompt, job):
        self.assertTrue(prompt.isVisible())
        self.assertFalse(prompt.isMinimized())
        self.assertEqual(prompt.filename.text(), job.name)
        self.assertEqual(prompt.destination.text(), job.target)
        self.assertEqual(prompt.file_size.text(), f'Size: {format_bytes(len(PAYLOAD))}')
        self.assertTrue(prompt.open_file.isEnabled())
        self.assertTrue(prompt.open_folder.isEnabled())

    def test_successful_download_shows_prompt_when_main_visible_hidden_or_minimized(self):
        server = self.server()
        for state in ('visible', 'hidden', 'minimized'):
            with self.subTest(state=state):
                self.window.showNormal()
                if state == 'hidden':
                    self.window.hide()
                elif state == 'minimized':
                    self.window.showMinimized()
                self.app.processEvents()
                visible, minimized = self.window.isVisible(), self.window.isMinimized()
                job = self.download(server, f'{state}.bin')
                self.assert_details(self.window.completion_prompt, job)
                self.assertIsNone(self.window.completion_prompt.parentWidget())
                self.assertEqual((self.window.isVisible(), self.window.isMinimized()), (visible, minimized))
                self.assertEqual(self.window.pending_completions, [])
                self.window.completion_prompt.reject()
                self.assertIsNone(self.window.completion_prompt)

    def test_visible_transfer_monitor_is_replaced_without_closing_other_monitors(self):
        self.window.show()
        server = self.server()
        (job,) = self.manager.add([f'http://127.0.0.1:{server.server_port}/monitored.bin'])
        other = Job('other', 'https://example.invalid/other.bin', str(self.root / 'other.bin'),
                    'Other', status='Paused')
        self.manager.jobs[other.id] = other
        self.window.open_download_window(other)
        other_monitor = self.window.download_windows[other.id]
        self.window.open_download_window(job)
        self.app.processEvents()
        self.assertTrue(self.window.download_windows[job.id].isVisible())
        self.window.close()
        self.assertFalse(self.window.isVisible())
        self.finish_download(job)
        self.assert_details(self.window.completion_prompt, job)
        self.assertNotIn(job.id, self.window.download_windows)
        self.assertIs(self.window.download_windows[other.id], other_monitor)
        self.assertTrue(other_monitor.isVisible())
        self.assertFalse(self.window.isVisible())

    def test_last_monitor_transition_keeps_dashboard_hidden_until_completion_dismissed(self):
        target = self.root / 'ready.bin'
        target.write_bytes(b'ready')
        job = Job('last', 'https://example.invalid/ready.bin', str(target), 'Other', status='Completed')
        self.manager.jobs[job.id] = job
        self.window.show()
        self.window.open_download_window(job)
        self.window.close()
        self.assertFalse(self.window.isVisible())
        self.window._report_downloads_completed([job])
        self.app.processEvents()
        self.assertFalse(self.window.isVisible())
        self.assertEqual(self.window.download_windows, {})
        self.assertTrue(self.window.completion_prompt.isVisible())
        self.window.completion_prompt.reject()
        self.app.processEvents()
        self.assertTrue(self.window.isVisible())

    def test_later_download_joins_open_prompt_and_actions_follow_selection(self):
        server = self.server()
        first = self.download(server, 'first.bin')
        prompt = self.window.completion_prompt
        second = self.download(server, 'second.bin')
        self.assertIs(self.window.completion_prompt, prompt)
        self.assertEqual(prompt.files.count(), 2)
        self.assertEqual(prompt.heading.text(), '2 downloads complete')
        self.assertTrue(prompt.files.isVisible())
        self.assertEqual(prompt.destination.text(), first.target)
        prompt.files.setCurrentRow(1)
        self.assertEqual(prompt.destination.text(), second.target)
        self.assertEqual(prompt.file_size.text(), f'Size: {format_bytes(len(PAYLOAD))}')
        opened = []
        with patch('completion.QDesktopServices.openUrl', side_effect=lambda url: opened.append(url.toLocalFile()) or True):
            QTest.mouseClick(prompt.open_file, Qt.MouseButton.LeftButton)
            QTest.mouseClick(prompt.open_folder, Qt.MouseButton.LeftButton)
        self.assertEqual([Path(path) for path in opened], [Path(second.target), Path(second.target).parent])
        self.assertTrue(prompt.isVisible())
        prompt.files.setCurrentRow(0)
        self.assertEqual(prompt.destination.text(), first.target)

    def test_single_file_actions_dismiss_and_missing_file_stays_open(self):
        target = self.root / 'ready.bin'
        target.write_bytes(b'file data')
        job = Job('ready', 'https://example.invalid/ready.bin', str(target), 'Other',
                  status='Completed', total=999)
        for folder in (False, True):
            with self.subTest(folder=folder):
                self.window._report_downloads_completed([job])
                prompt = self.window.completion_prompt
                self.assertEqual(prompt.file_size.text(), 'Size: 9 B')
                with patch('completion.QDesktopServices.openUrl', return_value=True) as open_url:
                    QTest.mouseClick(prompt.open_folder if folder else prompt.open_file, Qt.MouseButton.LeftButton)
                self.assertEqual(Path(open_url.call_args.args[0].toLocalFile()), target.parent if folder else target)
                self.assertIsNone(self.window.completion_prompt)
        self.window._report_downloads_completed([job])
        prompt = self.window.completion_prompt
        target.unlink()
        with patch('completion.QDesktopServices.openUrl') as open_url:
            QTest.mouseClick(prompt.open_file, Qt.MouseButton.LeftButton)
        open_url.assert_not_called()
        self.assertTrue(prompt.isVisible())
        self.assertTrue(prompt.message.isVisible())

    def test_duplicate_job_refreshes_details_without_adding_a_row(self):
        target = self.root / 'one.bin'
        target.write_bytes(b'a')
        job = Job('same', 'https://example.invalid/one.bin', str(target), 'Other', status='Completed')
        self.window._report_downloads_completed([job])
        prompt = self.window.completion_prompt
        target.write_bytes(b'updated')
        self.window._report_downloads_completed([job])
        self.assertEqual(prompt.files.count(), 1)
        self.assertEqual(prompt.file_size.text(), 'Size: 7 B')

    def test_background_prompt_preserves_focus_and_group_updates_keep_it_minimized(self):
        editor = QLineEdit('Typing')
        self.addCleanup(editor.close)
        editor.show()
        editor.raise_()
        editor.activateWindow()
        editor.setFocus()
        native_focus = self.app.platformName() != 'offscreen'
        if native_focus:
            self.assertTrue(QTest.qWaitForWindowActive(editor, 1000))
        target = self.root / 'background.bin'
        target.write_bytes(b'ready')
        job = Job('background', 'https://example.invalid/background.bin', str(target), 'Other', status='Completed')
        self.window._report_downloads_completed([job])
        self.app.processEvents()
        prompt = self.window.completion_prompt
        self.assertTrue(prompt.isVisible())
        if native_focus:
            self.assertTrue(editor.isActiveWindow())
            self.assertTrue(editor.hasFocus())
        self.assertTrue(prompt.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertFalse(prompt.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        QTest.keyClicks(editor, ' continues')
        self.assertEqual(editor.text(), 'Typing continues')
        prompt.showMinimized()
        self.app.processEvents()
        second = Job('later', 'https://example.invalid/later.bin', str(target), 'Other', status='Completed')
        self.window._report_downloads_completed([second])
        self.app.processEvents()
        self.assertTrue(prompt.isMinimized())
        self.assertEqual(prompt.files.currentRow(), 0)
        self.assertEqual(prompt.files.count(), 2)

    def test_disabled_completion_and_quitting_do_not_show_prompt(self):
        self.manager.settings.show_completion = False
        server = self.server()
        (job,) = self.manager.add([f'http://127.0.0.1:{server.server_port}/quiet.bin'])
        self.window.open_download_window(job)
        monitor = self.window.download_windows[job.id]
        self.finish_download(job)
        self.assertIsNone(self.window.completion_prompt)
        self.assertEqual(self.window.pending_completions, [])
        self.assertIs(self.window.download_windows[job.id], monitor)
        self.assertTrue(monitor.isVisible())
        self.assertEqual(monitor.state.text(), 'Download complete')
        self.manager.settings.show_completion = True
        self.window.quit_requested = True
        self.window._report_downloads_completed([job])
        self.assertIsNone(self.window.completion_prompt)


if __name__ == '__main__':
    unittest.main()
