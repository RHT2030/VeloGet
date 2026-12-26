import os
from pathlib import Path
import tempfile
import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from archive_preview import RemoteDirectory
from manager import filename_for
from transfer import DownloadOptions
from windows_files import _safe_zone_url, mark_download


class ReleaseRegressions(unittest.TestCase):
    def test_zone_metadata_omits_tokens_but_keeps_download_path(self):
        self.assertEqual(_safe_zone_url('https://example.org/file.zip?token=private#section'),
                         'https://example.org/file.zip')
        self.assertEqual(_safe_zone_url('https://name:password@example.org/file.zip'), '')
        self.assertEqual(_safe_zone_url('https://[broken'), '')

    def test_redirected_zip_range_uses_original_authentication_scope(self):
        info = SimpleNamespace(total=100, ranges=True, validator='"1"', resolved_url='https://cdn.invalid/file')
        options = DownloadOptions(username='user', password='private', cookies='id=123',
                                  referer='https://source.invalid/private')
        with patch('archive_preview._probe_http', return_value=(info, None)), patch('archive_preview._opener') as opener:
            opener.return_value.open.side_effect = OSError('test complete')
            with RemoteDirectory('https://source.invalid/file', options, Event()) as remote:
                with self.assertRaisesRegex(OSError, 'test complete'):
                    remote.read(1)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.get_header('Range'), 'bytes=0-0')
            for name in ('Authorization', 'Cookie', 'Referer'):
                self.assertFalse(request.has_header(name))

    def test_unsafe_display_controls_are_removed_from_download_names(self):
        self.assertEqual(filename_for('https://example.org/video%E2%80%AEtxt.exe'), 'video_txt.exe')
        self.assertEqual(filename_for('https://example.org/a', 'گزارش.pdf'), 'گزارش.pdf')

    @unittest.skipUnless(os.name == 'nt', 'Windows file provenance')
    def test_internet_marker_survives_atomic_publication(self):
        with tempfile.TemporaryDirectory() as directory:
            staged = Path(directory) / 'pending'
            staged.write_bytes(b'fixture')
            mark_download(staged)
            final = staged.rename(staged.with_name('file.bin'))
            self.assertEqual(final.read_bytes(), b'fixture')
            self.assertIn(b'ZoneId=3', Path(str(final) + ':Zone.Identifier').read_bytes())

    def test_dial_stops_animating_when_hidden(self):
        from PySide6.QtWidgets import QApplication
        from chronograph import ChronographDial
        from theme import colors
        app = QApplication.instance() or QApplication([])
        dial = ChronographDial(lambda: colors('light'))
        dial.show()
        app.processEvents()
        dial.set_state(segments=[20]*8, percent=20, status='Downloading', speed_text='', sub_text='', active=True)
        self.assertTrue(dial._sweep_timer.isActive())
        dial.hide()
        self.assertFalse(dial._sweep_timer.isActive())
        dial.show()
        self.assertTrue(dial._sweep_timer.isActive())
        dial.close()

    def test_installer_forces_all_files_on_upgrade(self):
        wxs = (Path(__file__).resolve().parent / 'installer.wxs').read_text(encoding='utf-8')
        self.assertIn('AllowSameVersionUpgrades="yes"', wxs)
        self.assertIn('<Property Id="REINSTALLMODE" Value="amus"/>', wxs)
