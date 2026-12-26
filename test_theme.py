"""Exercise the real Qt popup lifecycle, including editable and context menus."""

import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import unittest

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLineEdit, QMainWindow, QMenu, QVBoxLayout

from orbit import OrbitDashboard
from theme import ComboPopupDelegate, GlassBackground, colors, styles
from windows_glass import DialogMaterial


class PopupThemeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setStyle('Fusion')

    def setUp(self):
        self.owner = QMainWindow()
        self.owner.surface = GlassBackground()
        self.owner.setCentralWidget(self.owner.surface)
        self.layout = QVBoxLayout(self.owner.surface)
        self.owner.surface.tones = colors('night')
        self.material = DialogMaterial(self.owner)
        self.owner.setStyleSheet(styles(self.owner.surface.tones))

    def tearDown(self):
        self.owner.close()
        self.owner.deleteLater()
        self.app.processEvents()

    def test_empty_dashboard_leaves_no_window_visible_after_close(self):
        visible_before = {widget for widget in self.app.topLevelWidgets() if widget.isVisible()}
        dashboard = OrbitDashboard(lambda: self.owner.surface.tones)
        self.layout.addWidget(dashboard)
        self.owner.show()
        dashboard.refresh([], lambda _job: 0)
        self.app.processEvents()
        self.assertTrue(dashboard.idle.isVisible())
        self.assertFalse(dashboard.history.isVisible())

        self.owner.close()
        self.app.processEvents()
        visible_after = {widget for widget in self.app.topLevelWidgets() if widget.isVisible()}
        self.assertEqual(visible_after, visible_before)

    def test_combo_popup_has_themed_rows_and_keyboard_selection(self):
        combo = QComboBox()
        combo.addItems(['All downloads', 'In progress', 'Completed'])
        self.layout.addWidget(combo)
        self.owner.show()
        self.material.sync_visible()
        combo.showPopup()
        self.app.processEvents()
        self.assertIsInstance(combo.itemDelegate(), ComboPopupDelegate)
        self.assertEqual(combo.view().window().objectName(), 'orbitPopup')
        self.assertGreaterEqual(combo.view().sizeHintForRow(0), 34)
        QTest.keyClick(combo.view(), Qt.Key.Key_Down)
        QTest.keyClick(combo.view(), Qt.Key.Key_Return)
        self.assertEqual(combo.currentIndex(), 1)
        self.assertFalse(combo.view().window().isVisible())

    def test_editable_combo_and_standard_text_context_menu_keep_night_palette(self):
        combo = QComboBox()
        combo.setEditable(True)
        combo.addItems(['Main', 'Overnight'])
        self.layout.addWidget(combo)
        self.owner.show()
        self.material.sync_visible()
        self.app.processEvents()
        self.assertEqual(combo.lineEdit().palette().color(QPalette.ColorRole.Text).name(), '#f2f6f8')
        menu = combo.lineEdit().createStandardContextMenu()
        menu.popup(combo.mapToGlobal(combo.rect().bottomLeft()))
        self.app.processEvents()
        self.assertIn('border-radius: 10px', menu.styleSheet())
        self.assertEqual(menu.palette().color(QPalette.ColorRole.WindowText).name(), '#f2f6f8')
        menu.close()

    def test_dialog_preview_popups_use_preview_palette_without_changing_owner(self):
        self.owner.show()
        self.material.sync_visible()
        dialog = QDialog(self.owner)
        dialog.preview_tones = colors('day')
        dialog.setStyleSheet(styles(dialog.preview_tones))
        layout = QVBoxLayout(dialog)
        combo = QComboBox()
        combo.addItems(['Light mode', 'Dark mode'])
        layout.addWidget(combo)
        dialog.show()
        combo.showPopup()
        self.app.processEvents()
        popup = combo.view().window()
        self.assertIn('#fdfbff', popup.styleSheet())
        self.assertEqual(self.owner.palette().color(QPalette.ColorRole.Text).name(), '#f2f6f8')
        combo.hidePopup()
        dialog.close()


if __name__ == '__main__':
    unittest.main()
