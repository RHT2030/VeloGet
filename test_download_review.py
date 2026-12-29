"""Exercise user decisions through real Qt dialogs and the local handoff state machine."""
import base64
import os
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication, QMessageBox

from main import MainWindow
from manager import Manager


URL = 'https://example.invalid/video.zip'


class DownloadReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.manager = Manager(Path(root.name) / 'state')
        self.addCleanup(self.manager.close)
        self.manager.settings.folder = str(Path(root.name) / 'downloads')
        self.manager.settings.confirm_browser_downloads = False
        self.manager.settings.bridge_enabled = True
        self.window = MainWindow(self.manager, preview=True)
        self.addCleanup(self.window.close)
        with patch('bridge.BrowserBridge.start', return_value=8769):
            self.window.start_bridge()
        self.addCleanup(self.window.stop_bridge)
        self.bridge = self.window.bridge
        self.bridge._takeovers_open = True  # No socket in these in-process tests.
        self.bridge._verify_takeover = lambda *args, **kwargs: True

    def request(self, url=URL, confirm=False):
        _, data = self.bridge._takeover_request(dict(op='prepare', url=url, filename='video.zip',
                                                     bytes=123, mode='exclusive', confirm=confirm))
        receipt = data['receipt']
        self.bridge._takeover_request(dict(op='commit', receipt=receipt))
        self.window.process_takeovers()
        return receipt, self.window.takeover_prompts[receipt]

    def ack(self, receipt):
        self.bridge._takeover_request(dict(op='ack', receipt=receipt))
        self.window.process_takeovers()

    def test_drive_stream_waits_for_approval_and_checks_duplicates(self):
        url = 'https://drive.usercontent.google.com/download?id=Sample'
        content = b'%PDF-1.5\n' + b'hello' * 12000
        def send(**data):
            status, response = self.bridge._drive.handle(data, 'chrome-extension://' + 'a'*32)
            self.assertEqual(status, 200)
            return response
        def prompt():
            receipt = send(op='open', url=url, filename='sample.pdf', bytes=len(content))['receipt']
            self.window.process_takeovers()
            dialog, = self.window._browser_dialogs
            self.assertTrue(dialog.isVisible())
            self.assertFalse(dialog.later_btn.isVisible())
            return receipt, dialog
        receipt, dialog = prompt()
        self.assertFalse(self.manager.jobs)
        self.assertEqual(send(op='status', receipt=receipt)['state'], 'pending')
        with patch.object(self.window, 'open_download_window') as opened:
            dialog.start_btn.click()
            opened.assert_called_once()
        job, = self.manager.jobs.values()
        self.assertTrue(job.drive_session)
        self.assertEqual(job.url, url)
        deadline = time.monotonic() + 10
        while send(op='status', receipt=receipt)['state'] == 'pending' and time.monotonic() < deadline:
            self.manager.tick()
            time.sleep(.01)
        send(op='push', receipt=receipt, offset=0, data=base64.b64encode(content).decode())
        send(op='finish', receipt=receipt, offset=len(content))
        while job.status not in ('Completed', 'Failed') and time.monotonic() < deadline:
            self.manager.tick()
            time.sleep(.01)
        self.assertEqual(job.status, 'Completed', job.error)
        self.assertEqual(Path(job.target).read_bytes(), content)
        repeat, duplicate = prompt()
        self.assertFalse(duplicate.start_btn.isEnabled())
        duplicate.cancel_btn.click()
        self.assertEqual(send(op='status', receipt=repeat)['state'], 'stopped')
        self.assertEqual(len(self.manager.jobs), 1)

    def test_even_a_legacy_auto_start_profile_gets_a_prompt_before_queueing(self):
        self.manager.settings.show_transfer_window = False
        receipt, prompt = self.request()
        self.assertTrue(prompt.isVisible())
        self.assertTrue(prompt.start_btn.isEnabled())
        self.assertFalse(prompt.dont_ask.isVisible())
        self.assertFalse(self.manager.jobs)
        self.ack(receipt)
        order = []
        with patch.object(self.window, 'open_download_window', side_effect=lambda *a, **k: order.append('show')), \
             patch.object(self.manager, 'tick', side_effect=lambda: order.append('tick') or []):
            prompt.start_btn.click()
        self.assertEqual(order, ['show', 'tick'])
        self.assertTrue(next(iter(self.manager.jobs.values())).browser_source)

    def test_unavailable_download_notifies_without_queueing_a_file(self):
        self.bridge._takeover_request({'op':'blocked','filename':'sensitive-name.zip'})
        self.window.process_takeovers()
        self.assertIn('VeloGet extension', self.window.banner.text())
        self.assertNotIn('sensitive-name.zip', self.window.banner.text())
        self.assertFalse(self.manager.jobs)

    def test_auto_start_still_prompts_for_repeat_and_skip_keeps_original(self):
        original, = self.manager.add([URL], hold=True)
        receipt, prompt = self.request()
        self.assertFalse(prompt.start_btn.isEnabled())
        self.assertFalse(prompt.later_btn.isEnabled())
        self.assertIn(original.target, prompt.duplicate_label.text())
        self.assertEqual(prompt.cancel_btn.text(), 'Skip')
        prompt.cancel_btn.click()
        self.assertEqual(self.bridge._takeover_request(dict(op='status', receipt=receipt))[1]['state'],
                         'cancelled')
        self.assertEqual(list(self.manager.jobs), [original.id])

    def test_drive_new_token_after_ack_requires_explicit_copy(self):
        self.manager.add(['https://drive.google.com/file/d/Fixed_ID/view'], name='video.zip', hold=True)
        receipt, prompt = self.request('https://drive.usercontent.google.com/download?id=Fixed_ID&token=new')
        self.ack(receipt)
        self.assertFalse(prompt.start_btn.isEnabled())
        prompt.copy_check.setChecked(True)
        prompt.later_btn.click()
        first, second = self.manager.jobs.values()
        self.assertEqual((first.name, second.name), ('video.zip', 'video (2).zip'))
        self.assertEqual((second.status, second.expected_bytes, second.browser_source), ('Held', 123, True))

    def test_two_open_prompts_recheck_before_accepting(self):
        first, one = self.request(confirm=True)
        second, two = self.request(confirm=True)
        self.ack(first)
        self.ack(second)
        one.later_btn.click()
        two.later_btn.click()
        self.assertTrue(two.isVisible())
        self.assertFalse(two.start_btn.isEnabled())
        self.assertEqual(len(self.manager.jobs), 1)
        two.reject()

    def test_duplicate_batch_can_skip_or_explicitly_include_copies(self):
        self.manager.add([URL], hold=True)
        def skip(box):
            box.defaultButton().click()
        with patch.object(QMessageBox, 'exec', skip):
            jobs = self.window._add_with_review([URL, URL + '?new=1', URL + '?new=1'], hold=True)
        self.assertEqual([j.url for j in jobs], [URL + '?new=1'])
        def include(box):
            next(b for b in box.buttons() if b.text() == 'Download another copy').click()
        with patch.object(QMessageBox, 'exec', include):
            copy, = self.window._add_with_review([URL], hold=True)
        self.assertEqual(copy.name, 'video (3).zip')

    def test_manual_batch_continues_after_a_repeat(self):
        self.manager.add([URL], hold=True)
        for url in [URL, 'https://example.invalid/other.zip']:
            self.window.bridge_queue.put(url)
        with patch.object(self.window, '_start_and_present_jobs') as present:
            self.window._process_bridge_urls()
        self.assertEqual([j.name for j in present.call_args.args[0]], ['other.zip'])
        self.assertEqual(len(self.manager.jobs), 2)
