"""3.0 desktop acceptance checks. No public torrent peers or personal queues."""
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QMimeData, QUrl, Qt
from PySide6.QtWidgets import QApplication, QDialog
from dialogs import AddDialog, SpeedLimitDialog
from main import MainWindow
from manager import Job, Manager
from torrent_engine import TorrentEngine
from torrent_links import validate_magnet, validate_source
from torrent_ui import TorrentCenter


class Desktop300Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manager = Manager(self.root)
        self.manager.settings.folder = str(self.root)
        self.addCleanup(self.manager.close)
        self.window = MainWindow(self.manager, preview=True)
        self.window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.addCleanup(self.window.close)

    def test_virtual_rows_keep_selection_and_search_scope(self):
        w = self.window
        for i in range(1100):
            job = Job(str(i), f'https://example.net/{i}', str(self.root / f'{i}.zip'), 'Other', status='Completed')
            self.manager.jobs[job.id] = job
        w.show()
        w.refresh()
        self.app.processEvents()
        self.assertEqual(w.table.rowCount(), 1100)
        self.assertIsNone(w.table.item(500, 0))
        w.table.scrollToBottom()
        self.app.processEvents()
        self.assertEqual(w.table.item(1099, 0).text(), '1099.zip')
        w.table.selectRow(1099)
        w.search.setText('1099.zip')
        self.assertEqual([j.id for j in w.selected()], ['1099'])
        w.search.clear()
        self.assertEqual([j.id for j in w.selected()], ['1099'])
        w.table.selectAll()
        self.assertEqual(len(w.selected()), 1100)

    def test_duplicate_index_tracks_rename_cancel_and_url_change(self):
        m = self.manager
        old = 'https://example.org/data.bin'
        job, = m.add([old], hold=True)
        self.assertEqual(m.check_duplicates([old])[0].job_id, job.id)
        job.url = 'https://example.org/moved.bin'
        job.target = str(self.root / 'moved.bin')
        self.assertFalse(m.check_duplicates([old]))
        self.assertTrue(m.check_duplicates([job.url]))
        job.status = 'Cancelled'
        self.assertFalse(m.check_duplicates([job.url]))

    def test_profiles_preserve_speed_caps_and_host_settings(self):
        s = self.manager.settings
        s.host_connections = {'example.org': 2}
        s.global_limit_kib = 222
        dialog = SpeedLimitDialog(s, self.window)
        self.assertEqual(dialog.profile.count(), 6)
        dialog.profile.setCurrentIndex(4)
        dialog.accept()
        with patch('main.SpeedLimitDialog', return_value=dialog), patch.object(
                dialog, 'exec', return_value=QDialog.DialogCode.Accepted):
            self.window.edit_speed_limits()
        self.assertEqual((s.concurrent, s.connections), (1, 16))
        self.assertEqual(s.host_connections, {'example.org': 2})
        self.assertEqual(s.global_limit_kib, 222)

    def test_duplicate_content_review_keeps_originals_and_ignores_different_bytes(self):
        from file_review import find_copies
        from threading import Event
        paths = [self.root / name for name in ('a.bin', 'b.bin', 'c.bin', 'gone.bin')]
        for path, data in zip(paths, (b'aa', b'aa', b'ab')):
            path.write_bytes(data)
        result = []
        find_copies(paths, Event(), result.append)
        self.assertEqual(result[-1], ('done', [(2, paths[:2])], 1))
        self.assertEqual([p.read_bytes() for p in paths[:3]], [b'aa', b'aa', b'ab'])
        cancel = Event()
        cancel.set()
        find_copies(paths, cancel, self.fail)


    def test_magnets_are_reviewed_and_never_direct_urls(self):
        magnet = 'magnet:?xt=urn:btih:' + 'a' * 40
        dialog = AddDialog(self.manager.settings, links=[magnet], parent=self.window)
        dialog.accept()
        self.assertEqual(dialog.payload, {'magnet': magnet})
        data = QMimeData()
        data.setText(magnet)
        self.assertEqual(self.window.dropped_urls(data), [magnet])
        data.setUrls([QUrl.fromLocalFile(str(self.root / 'missing.torrent'))])
        self.assertEqual(self.window.dropped_urls(data), [])
        for bad in ('https://example.org', magnet + '\n--add', 'magnet:?xt=bad', 'magnet:?xt=urn:btih:'):
            with self.assertRaises(ValueError):
                validate_magnet(bad)
        for bad in (r'\\example.org\a.torrent', 'file:///etc/test.torrent', 'foo.exe', 'x.torrent:ads.torrent'):
            with self.assertRaises(ValueError):
                validate_source(bad)

    @unittest.skipUnless(TorrentEngine.available(), 'Requires libtorrent')
    def test_review_native_files_priorities_and_persistence(self):
        from test_torrent_engine import fixture
        path, _, _ = fixture(self.root)
        engine = TorrentEngine(self.root / 'state', loopback_only=True)
        ui = TorrentCenter(self.window, engine=engine)
        self.window.torrents = ui
        ui.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        ui.show()
        ui.review(str(path))
        until = time.monotonic() + 12
        while time.monotonic() < until:
            self.app.processEvents()
            ui.refresh()
            if ui.start.isEnabled() and ui.files.topLevelItemCount() == 2:
                break
            time.sleep(.06)
        self.assertTrue(ui.start.isEnabled(), ui.note.text())
        self.assertEqual(ui.selected()['status'], 'Pending')
        self.assertFalse(ui.selected()['approved'])
        self.assertFalse(ui.seed.isChecked())
        ui.files.topLevelItem(1).setCheckState(0, Qt.CheckState.Unchecked)
        self.assertEqual(ui.priorities(ui.selected()), [4, 0])
        ui.apply_options()
        for request in ui._requests:
            request.result(timeout=5)
        ui.refresh()
        self.assertEqual([f['priority'] for f in ui.selected()['files']], [4, 0])
        self.assertFalse(ui.selected()['approved'])
        if os.environ.get('VELOGET_UI_SAMPLE'):
            ui.grab().save(os.environ['VELOGET_UI_SAMPLE'])
        self.window._close_torrents()


if __name__ == '__main__':
    unittest.main()
