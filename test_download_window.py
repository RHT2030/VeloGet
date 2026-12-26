"""Independent monitor lifecycle checks; run with QT_QPA_PLATFORM=windows for native geometry."""

import ctypes
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QSystemTrayIcon

from main import MainWindow
from manager import Job, Manager


class DownloadWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyle('Fusion')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='.monitor-test-', dir=Path(__file__).parent)
        self.root = Path(self.temp.name)
        self.manager = Manager(self.root / 'state')
        self.manager.settings.clipboard = False
        self.window = MainWindow(self.manager, preview=True)
        self.job = Job('monitor', 'https://example.invalid/file.bin', str(self.root / 'file.bin'),
                       'Other', status='Paused', received=64, total=128)
        self.manager.jobs[self.job.id] = self.job

    def tearDown(self):
        self.window._force_quit = True
        for monitor in list(self.window.download_windows.values()):
            monitor.close()
        if self.window.completion_prompt is not None:
            self.window.completion_prompt.close()
        self.window.grabber_scheduler.shutdown()
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.manager.close()
        self.temp.cleanup()

    def open_monitor(self):
        self.window.open_download_window(self.job)
        self.app.processEvents()
        return self.window.download_windows[self.job.id]

    def test_independent_monitor_refreshes_without_rebuilding_hidden_table(self):
        monitor = self.open_monitor()
        self.window.showMinimized()
        self.app.processEvents()
        with patch.object(monitor, 'update_download') as update, patch.object(self.window, 'refresh') as refresh:
            self.window.tick()
            self.window.hide()
            self.window._hidden_to_tray = True
            self.window.tick()
            self.assertEqual(update.call_count, 2)
            refresh.assert_not_called()

    def test_future_and_held_queues_use_idle_timer(self):
        self.job.status = 'Scheduled'
        self.window._sync_timers()
        self.assertEqual(self.window.timer.interval(), 1500)
        self.job.status = 'Queued'
        self.manager.settings.queue_paused = True
        self.window._sync_timers()
        self.assertEqual(self.window.timer.interval(), 1500)
        self.manager.settings.queue_paused = False
        self.window._sync_timers()
        self.assertEqual(self.window.timer.interval(), 250)

    def test_monitor_has_native_controls_no_owner_and_keeps_theme(self):
        monitor = self.open_monitor()
        self.assertIsNone(monitor.parentWidget())
        self.assertIsNone(monitor.windowHandle().transientParent())
        self.assertTrue(monitor.isWindow())
        for flag in (Qt.WindowType.WindowTitleHint, Qt.WindowType.WindowSystemMenuHint,
                     Qt.WindowType.WindowMinimizeButtonHint, Qt.WindowType.WindowMaximizeButtonHint,
                     Qt.WindowType.WindowCloseButtonHint):
            self.assertTrue(monitor.windowFlags() & flag, flag)
        self.assertFalse(monitor.windowFlags() & Qt.WindowType.FramelessWindowHint)
        self.assertTrue(self.window.dialog_material._owns(monitor))
        self.assertTrue(self.window.dialog_material._owns(monitor.source))
        self.assertEqual(monitor.styleSheet(), self.window.styleSheet())
        self.manager.settings.appearance_mode = 'dark'
        self.window.apply_appearance()
        self.assertTrue(monitor._tones()['dark'])
        self.assertTrue(all(panel.tones['dark'] for panel in monitor._metric_panels))
        self.assertEqual(monitor.styleSheet(), self.window.styleSheet())

    def test_monitor_and_main_geometry_visibility_and_minimizing_are_independent(self):
        self.window.show()
        self.window.move(80, 80)
        monitor = self.open_monitor()
        monitor.move(180, 180)
        self.app.processEvents()
        monitor_position = monitor.pos()
        self.window.move(self.window.pos() + QPoint(40, 30))
        self.app.processEvents()
        self.assertEqual(monitor.pos(), monitor_position)
        main_position = self.window.pos()
        monitor.move(monitor.pos() + QPoint(70, 40))
        self.app.processEvents()
        self.assertEqual(self.window.pos(), main_position)
        self.window.showMinimized()
        self.app.processEvents()
        self.assertTrue(monitor.isVisible())
        self.assertFalse(monitor.isMinimized())
        self.window.hide()
        self.app.processEvents()
        self.window.open_download_window(self.job)
        self.app.processEvents()
        self.assertFalse(self.window.isVisible())
        self.assertTrue(monitor.isVisible())
        self.window.showNormal()
        monitor.showMinimized()
        self.app.processEvents()
        self.assertTrue(self.window.isVisible())
        self.assertFalse(self.window.isMinimized())

    def test_main_close_keeps_monitor_and_last_monitor_restores_main_without_tray(self):
        self.manager.settings.close_to_tray = False
        self.window.show()
        monitor = self.open_monitor()
        with patch.object(self.manager, 'begin_close') as begin_close:
            event = QCloseEvent()
            self.window.closeEvent(event)
        self.assertFalse(event.isAccepted())
        begin_close.assert_not_called()
        self.assertFalse(self.window.isVisible())
        self.assertTrue(monitor.isVisible())
        monitor.close()
        self.app.processEvents()
        self.assertEqual(self.window.download_windows, {})
        self.assertTrue(self.window.isVisible())

    def test_automatic_monitor_preserves_background_focus_and_manual_reuse_resets_policy(self):
        editor = QLineEdit('Typing')
        self.addCleanup(editor.close)
        editor.show()
        editor.raise_()
        editor.activateWindow()
        editor.setFocus()
        native_focus = self.app.platformName() != 'offscreen'
        if native_focus:
            self.assertTrue(QTest.qWaitForWindowActive(editor, 1000))
        self.window.open_download_window(self.job, automatic=True)
        self.app.processEvents()
        monitor = self.window.download_windows[self.job.id]
        self.assertTrue(monitor.isVisible())
        self.assertTrue(monitor.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertFalse(self.window.isVisible())
        if native_focus:
            self.assertTrue(editor.isActiveWindow())
            self.assertTrue(editor.hasFocus())
        self.window.open_download_window(self.job)
        self.app.processEvents()
        self.assertIs(self.window.download_windows[self.job.id], monitor)
        self.assertFalse(monitor.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating))
        self.assertFalse(self.window.isVisible())
        if native_focus:
            self.assertTrue(QTest.qWaitForWindowActive(monitor, 1000))

    def test_last_monitor_does_not_restore_main_when_tray_is_available_or_quitting(self):
        for quitting in (False, True):
            with self.subTest(quitting=quitting):
                self.window.tray = None if quitting else MagicMock(spec=QSystemTrayIcon)
                self.window._force_quit = quitting
                monitor = self.open_monitor()
                self.window.hide()
                monitor.close()
                self.app.processEvents()
                self.assertFalse(self.window.isVisible())

    def test_full_quit_closes_independent_monitor_and_completion(self):
        self.open_monitor()
        self.job.status = 'Completed'
        self.window._report_downloads_completed([self.job])
        self.assertNotIn(self.job.id, self.window.download_windows)
        prompt = self.window.completion_prompt
        self.assertTrue(self.window.dialog_material._owns(prompt))
        other = Job('other', 'https://example.invalid/other.bin', str(self.root / 'other.bin'),
                    'Other', status='Paused')
        self.manager.jobs[other.id] = other
        self.window.open_download_window(other)
        self.window.preview = False
        self.window._force_quit = True
        with patch.object(self.manager, 'close') as close_manager, patch('main.QTimer.singleShot'):
            event = QCloseEvent()
            self.window.closeEvent(event)
        self.assertTrue(event.isAccepted())
        self.assertEqual(self.window.download_windows, {})
        self.assertIsNone(self.window.completion_prompt)
        self.assertFalse(prompt.isVisible())
        self.assertFalse(self.window.isVisible())
        close_manager.assert_called_once()
        self.window.preview = True

    @unittest.skipUnless(sys.platform == 'win32' and os.environ.get('QT_QPA_PLATFORM') == 'windows',
                         'Requires native Windows Qt platform')
    def test_windows_monitor_hwnd_has_no_owner_and_has_resizable_native_caption(self):
        from ctypes import wintypes

        monitor = self.open_monitor()
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
        user32.GetWindow.restype = wintypes.HWND
        user32.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
        user32.GetWindowLongW.restype = wintypes.LONG
        user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.SendMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user32.SendMessageW.restype = ctypes.c_ssize_t
        hwnd = int(monitor.winId())
        self.assertFalse(user32.GetWindow(hwnd, 4))  # GW_OWNER
        style = user32.GetWindowLongW(hwnd, -16)  # GWL_STYLE
        for flag in (0x00C00000, 0x00040000, 0x00020000, 0x00010000):
            self.assertEqual(style & flag, flag)  # caption, resize frame, minimize, maximize
        frame = wintypes.RECT()
        self.assertTrue(user32.GetWindowRect(hwnd, ctypes.byref(frame)))
        caption_point = ((frame.top + 16) << 16) | ((frame.left + 100) & 0xffff)
        self.assertEqual(user32.SendMessageW(hwnd, 0x0084, 0, caption_point), 2)  # WM_NCHITTEST / HTCAPTION


if __name__ == '__main__':
    unittest.main()
