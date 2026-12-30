"""Exercise the daily check and Windows Installer handoff without installing."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication
from dialogs import SettingsDialog
from main import MainWindow
from manager import Manager
from update_feed import Release
from updates import DAY, launch_installer, seconds_until_check


NEW = Release('2.1.0', 40_000_000, 'a' * 64, 'A new release.')


class DailyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.open_app()

    def open_app(self):
        self.manager = Manager(Path(self.tmp.name))
        self.addCleanup(self.manager.close)
        self.window = MainWindow(self.manager, preview=True)
        self.addCleanup(self.window.close)
        self.window.tray = MagicMock()
        self.ctrl = self.window.updates

    def wait(self, phase):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and self.ctrl.phase != phase:
            self.ctrl._drain()
            time.sleep(.01)
        self.assertEqual(self.ctrl.phase, phase)

    def test_clock_change_and_exact_daily_boundary(self):
        now = 2_000_000
        self.assertEqual(seconds_until_check(0, now), 0)
        self.assertEqual(seconds_until_check(now + 120, now), 0)
        self.assertEqual(seconds_until_check(now - DAY + 1, now), 1)
        self.assertEqual(seconds_until_check(now - DAY, now), 0)

    @patch('updates.check_latest', return_value=None)
    def test_automatic_check_rearms_for_the_next_day(self, check):
        self.ctrl.start()
        now = int(time.time())
        self.manager.settings.last_update_check = now
        with patch('updates.time.time', return_value=now + DAY - 10):
            self.ctrl.check_due()
            self.assertEqual(self.ctrl.daily.interval(), 10_000)
            check.assert_not_called()
        with patch('updates.time.time', return_value=now + DAY):
            self.ctrl.check_due()
            self.wait('current')
            self.ctrl.check_due()
            check.assert_called_once()
            self.assertEqual(self.ctrl.daily.interval(), DAY * 1000)

    @patch('updates.check_latest', side_effect=OSError('offline'))
    def test_failed_check_counts_even_after_restart_and_manual_bypasses(self, check):
        self.ctrl.start()
        self.ctrl.check_due()
        self.wait('check_failed')
        self.assertTrue(self.ctrl.strip.isHidden())
        self.window.close()
        self.manager.close()
        self.open_app()
        self.ctrl.start()
        self.ctrl.check_due()
        check.assert_called_once()
        self.assertTrue(self.ctrl.daily.isActive())
        self.ctrl.show_details(check=True)
        self.wait('check_failed')
        self.assertEqual(check.call_count, 2)
        self.assertEqual(self.ctrl.action.text(), 'Try again')

    @patch('updates.download_update')
    @patch('updates.check_latest', return_value=NEW)
    def test_notify_once_with_no_download_and_no_repeat_after_restart(self, check, download):
        self.manager.settings.update_mode = 'notify'
        self.ctrl.start()
        self.ctrl.check_due()
        self.wait('available')
        self.window.tray.showMessage.assert_called_once()
        self.assertFalse(self.ctrl.strip.isHidden())
        self.ctrl.show_details(check=True)
        self.wait('available')
        self.assertIn('2.1.0', self.ctrl.title.text())
        self.assertEqual(self.ctrl.notes.toPlainText(), NEW.notes)
        self.window.tray.showMessage.assert_called_once()
        download.assert_not_called()
        self.window.close()
        self.manager.close()
        self.open_app()
        self.ctrl.start()
        self.ctrl.check_due()
        self.assertFalse(self.ctrl.strip.isHidden())
        self.assertIn('2.1.0', self.ctrl.notice.text())
        self.assertEqual(check.call_count, 2)
        self.assertIsNone(self.ctrl.pending_install)
        self.window.tray.showMessage.assert_not_called()

    @patch('updates.check_latest', return_value=None)
    def test_manual_only_and_current_version(self, check):
        self.manager.settings.update_mode = 'manual'
        self.ctrl.start()
        self.ctrl.check_due()
        self.assertFalse(self.ctrl.daily.isActive())
        check.assert_not_called()
        self.ctrl.show_details(check=True)
        self.wait('current')
        self.assertIn('up to date', self.ctrl.title.text())
        self.assertTrue(self.ctrl.strip.isHidden())
        self.window.tray.showMessage.assert_not_called()
        self.assertTrue(any(a.text() == 'Check for updates…' for a in self.window.main_menu.actions()))

    @patch('updates.check_latest', return_value=NEW)
    def test_default_download_reaches_ready_and_blocks_install_during_transfers(self, check):
        def download(release, folder, stop, progress):
            progress(release.size)
            return folder / release.filename
        with patch('updates.download_update', side_effect=download):
            self.ctrl.start()
            self.ctrl.show_details(check=True)
            self.wait('ready')
        self.assertEqual(self.ctrl.action.text(), 'Install and quit')
        self.assertIsNone(self.ctrl.pending_install)
        with patch.object(self.window, 'quit') as quit_app:
            self.window.takeover_prompts['request'] = True
            self.ctrl.action.click()
            quit_app.assert_not_called()
            self.assertIsNone(self.ctrl.pending_install)
            self.window.takeover_prompts.clear()
            self.ctrl.action.click()
            quit_app.assert_called_once()
            self.assertEqual(self.ctrl.pending_install, (NEW, self.ctrl.folder / NEW.filename, False))

    def test_automatic_install_requires_idle_opt_in_and_normal_shutdown(self):
        self.ctrl.active = True
        self.ctrl.release = NEW
        self.ctrl.path = self.ctrl.folder / NEW.filename
        self.ctrl.phase = 'ready'
        for mode, ending, busy in [('download', False, False), ('install', True, False), ('install', False, True)]:
            self.manager.settings.update_mode = mode
            self.ctrl.shutdown = ending
            with patch.object(self.ctrl, '_busy', return_value=busy):
                self.ctrl.stop()
            self.assertIsNone(self.ctrl.pending_install)
        self.ctrl.stop()
        self.assertEqual(self.ctrl.pending_install, (NEW, self.ctrl.path, True))

    @patch('updates.download_update', side_effect=ValueError('bad digest'))
    @patch('updates.check_latest', return_value=NEW)
    def test_corrupt_download_cannot_install(self, check, download):
        self.manager.settings.update_mode = 'install'
        self.ctrl.start()
        self.ctrl.show_details(check=True)
        self.wait('download_failed')
        self.assertEqual(self.ctrl.action.text(), 'Retry download')
        self.ctrl.stop()
        self.assertIsNone(self.ctrl.pending_install)

    @patch('updates.check_latest', return_value=NEW)
    def test_disable_cancels_inflight_download(self, check):
        started = threading.Event()
        def download(release, folder, stop, progress):
            started.set()
            stop.wait(3)
            raise InterruptedError()
        with patch('updates.download_update', side_effect=download):
            self.ctrl.start()
            self.ctrl.check_due()
            self.wait('downloading')
            self.assertTrue(started.wait(2))
            self.manager.settings.update_mode = 'manual'
            self.ctrl.mode_changed()
            self.wait('available')
            self.assertTrue(self.ctrl.strip.isHidden())
            self.assertFalse(self.ctrl.daily.isActive())

    def test_settings_expose_modes_and_default_to_download(self):
        dialog = SettingsDialog(self.manager.settings, parent=self.window)
        self.addCleanup(dialog.reject)
        self.assertEqual(dialog.update_mode.currentData(), 'download')
        self.assertEqual([dialog.update_mode.itemData(i) for i in range(4)],
                         ['manual', 'notify', 'download', 'install'])

    @unittest.skipUnless(sys.platform == 'win32', 'Windows Installer')
    @patch('updates.subprocess.Popen')
    @patch('updates.verify_update')
    def test_installer_verifies_again_before_windows_launch(self, verify, popen):
        path = self.ctrl.folder / NEW.filename
        with patch.object(sys, 'frozen', True, create=True):
            verify.side_effect = ValueError('changed')
            with self.assertRaises(ValueError):
                launch_installer(NEW, path, True)
            popen.assert_not_called()
            verify.side_effect = None
            launch_installer(NEW, path, True)
            argv = popen.call_args.args[0]
            self.assertEqual(Path(argv[0]).name, 'msiexec.exe')
            self.assertEqual(argv[1:], ['/i', str(path), '/norestart', '/passive'])
            launch_installer(NEW, path, False)
            self.assertNotIn('/passive', popen.call_args.args[0])
