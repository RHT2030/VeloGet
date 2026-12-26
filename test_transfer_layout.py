"""Measured transfer-stage regressions; run with QT_SCALE_FACTOR=1 through 2."""

import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

# The Windows offscreen plugin has no system fonts. Use native font metrics while
# keeping test windows off screen; other platforms can use their offscreen plugin.
os.environ.setdefault('QT_QPA_PLATFORM', 'windows' if os.name == 'nt' else 'offscreen')

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase, QFontMetricsF
from PySide6.QtWidgets import QApplication

from chronograph import ChronographDial
from main import MainWindow
from manager import Job, Manager
from theme import colors


class TransferLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyle('Fusion')
        if os.name == 'nt' and cls.app.platformName() == 'offscreen':
            font_dir = Path(os.environ['WINDIR']) / 'Fonts'
            for name in ('segoeui.ttf', 'segoeuib.ttf', 'seguisb.ttf', 'consola.ttf'):
                font_id = QFontDatabase.addApplicationFont(str(font_dir / name))
                if font_id >= 0:
                    cls.addClassCleanup(QFontDatabase.removeApplicationFont, font_id)

    def settle(self):
        for _ in range(3):
            self.app.processEvents()

    def make_window(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        manager = Manager(root / 'state')
        self.addCleanup(manager.close)
        job = Job(
            'layout', 'https://a-very-long-download-host.example.com/releases/build.iso',
            str(root / ('Ubuntu-26.04.1-Desktop-amd64-' + 'Long-Release-Name-' * 8 + '.iso')),
            'Operating systems and recovery images',
            'Overnight downloads with a long queue name',
            status='Downloading', total=999_999_999_999_999, received=580_000_000_000_000,
        )
        manager.jobs[job.id] = job
        window = MainWindow(manager, preview=True)
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.addCleanup(window.close)
        window.show()
        self.settle()
        window.table.selectRow(0)
        return window, manager, job

    def assert_card_contents_fit(self, window):
        buttons = (window.dial_primary, window.dial_folder, window.dial_props, window.dial_popout)
        for index, button in enumerate(buttons):
            self.assertGreaterEqual(button.width(), button.minimumSizeHint().width(), button.text())
            self.assertTrue(window.sel_card.rect().contains(button.geometry()), button.text())
            for other in buttons[index + 1:]:
                self.assertFalse(button.geometry().intersects(other.geometry()))
        for label in (window.sel_name, window.sel_meta, window.m_recv, window.m_total, window.m_guard):
            self.assertLessEqual(label.fontMetrics().horizontalAdvance(label.display_text()), label.contentsRect().width())
            self.assertGreaterEqual(label.height(), label.fontMetrics().height())
            self.assertEqual(label.toolTip(), label.text())

    def test_small_stage_scrolls_without_overlapping_the_dial_or_cards(self):
        window, manager, job = self.make_window()
        with patch.object(manager, 'speed', return_value=999_999_999), \
                patch.object(manager, 'scanning', return_value=True):
            for size in ((940, 620), (1240, 710), (1500, 900)):
                with self.subTest(size=size):
                    window.resize(*size)
                    window.refresh()
                    self.settle()
                    self.assertLess(window.dial.geometry().bottom(), window.sel_card.geometry().top())
                    throttle_card = window.throttle.parentWidget()
                    self.assertLess(window.sel_card.geometry().bottom(), throttle_card.geometry().top())
                    self.assert_card_contents_fit(window)
                    scroll = window.transfer_scroll
                    self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
                    scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
                    self.settle()
                    bottom = throttle_card.mapTo(scroll.viewport(), throttle_card.rect().bottomRight()).y()
                    self.assertLess(bottom, scroll.viewport().height())
        self.assertEqual(window.sel_name.text(), job.name)
        self.assertEqual(window.m_guard.text(), 'Scanning…')
        capture = os.environ.get('VELOGET_LAYOUT_CAPTURE')
        if capture:
            window.resize(940, 620)
            window.transfer_scroll.verticalScrollBar().setValue(0)
            self.settle()
            window.grab().save(capture)

    def test_buttons_reflow_when_width_or_primary_action_changes(self):
        window, manager, job = self.make_window()
        panel = window.transfer_scroll.parentWidget()
        window.resize(1600, 900)
        for width in (340, 450, 340):
            for status, error in (('Downloading', ''), ('Failed', 'HTTP 403: download link expired'), ('Completed', '')):
                with self.subTest(width=width, status=status):
                    panel.setFixedWidth(width)
                    job.status, job.error = status, error
                    window.refresh()
                    self.settle()
                    self.assert_card_contents_fit(window)
                    first = window.dial_primary.geometry()
                    last = window.dial_popout.geometry()
                    if width == 340:
                        self.assertGreater(last.top(), first.bottom())
        manager.jobs.clear()
        window.refresh()
        self.settle()
        self.assertEqual(window.dial_primary.text(), '+ Add URL')
        self.assert_card_contents_fit(window)

    def test_dial_readout_fits_inside_the_graduation_ticks(self):
        for compact in (False, True):
            dial = ChronographDial(lambda: colors('light'), compact=compact)
            self.addCleanup(dial.close)
            for dimension in ((136, 146) if compact else (222, 224, 254)):
                dial.resize(dimension, dimension)
                for hovered in (-1, 0, 7):
                    dial.hovered_seg = hovered
                    dial.set_state(
                        segments=[100, 1, 25, 50, 75, 99, 0, 58], percent=100,
                        status='Downloading', speed_text='999.9 TiB/s',
                        sub_text='123 h 59 min · Overnight downloads with a long queue name', active=True,
                    )
                    with self.subTest(compact=compact, dimension=dimension, hovered=hovered):
                        rows = dial._readout_layout()
                        self.assertEqual(rows[1][0], dial._readout_text()[1])
                        radius = 72 * dimension / 240 - 4
                        previous = None
                        for text, rect, font in rows:
                            metrics = QFontMetricsF(font, dial)
                            self.assertLessEqual(metrics.height(), rect.height() + 0.5)
                            self.assertLessEqual(metrics.horizontalAdvance(text), rect.width())
                            for x in (rect.left(), rect.right()):
                                for y in (rect.top(), rect.bottom()):
                                    self.assertLessEqual(math.hypot(x - dimension / 2, y - dimension / 2), radius + 0.001)
                            if previous is not None:
                                self.assertLess(previous.bottom(), rect.top())
                            previous = rect
                        self.assertFalse(dial.grab().isNull())
            self.assertIn('Overnight downloads', dial.toolTip())


if __name__ == '__main__':
    unittest.main()
