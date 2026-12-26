import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication
from main import MainWindow
from manager import Manager


class CompactToolbarTests(unittest.TestCase):
    def test_actions_move_into_menus_and_return_when_window_grows(self):
        app = QApplication.instance() or QApplication([])
        with TemporaryDirectory() as folder:
            manager = Manager(Path(folder))
            window = MainWindow(manager, preview=True)
            window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
            try:
                window.resize(940, 620)
                window.show()
                app.processEvents()
                for widget, action in window._overflow_nav:
                    self.assertTrue(widget.isHidden())
                    self.assertTrue(action.isVisible())
                window.fill_action_menu()
                self.assertTrue(window.hold_button.isHidden())
                self.assertIn(window.hold_button.text(), [act.text() for act in window.action_menu.actions()])
                window.resize(1900, 850)
                app.processEvents()
                for widget, action in window._overflow_nav:
                    self.assertTrue(widget.isVisible())
                    self.assertFalse(action.isVisible())
                self.assertTrue(window.hold_button.isVisible())
            finally:
                window.close()
                manager.close()
