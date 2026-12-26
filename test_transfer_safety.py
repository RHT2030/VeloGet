"""Defensive path validation checks without creating linked filesystem paths."""

import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from manager import Manager
from transfer import DownloadOptions, _publish, _work_dir, run_download
from windows_files import has_link_component


class TransferPathSafetyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix=".path-test-", dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def test_relative_path_validation_includes_current_directory_ancestors(self):
        ancestor = Path.cwd().parent
        with (patch.object(Path, "is_symlink", autospec=True,
                           side_effect=lambda path: path == ancestor),
              patch.object(Path, "is_junction", return_value=False)):
            self.assertTrue(has_link_component("nested/file.bin"))

    def test_destination_ancestor_is_checked_before_network_or_directory_creation(self):
        target = self.directory / "downloads" / "nested" / "file.bin"
        with (patch("windows_files.has_link_component", return_value=True) as check,
              patch("transfer._probe_http") as probe):
            with self.assertRaisesRegex(ValueError, "symbolic link or junction"):
                run_download("https://example.invalid/file.bin", target, DownloadOptions(),
                             threading.Event(), lambda *_: None)
        check.assert_called_once_with(target.parent)
        probe.assert_not_called()
        self.assertFalse(target.parent.exists())

    def test_custom_parts_ancestor_is_checked_before_network_or_directory_creation(self):
        target = self.directory / "file.bin"
        parts = self.directory / "parts" / "nested"
        options = DownloadOptions(partial_folder=str(parts))
        with (patch("windows_files.has_link_component", side_effect=lambda path: path == parts),
              patch("transfer._probe_http") as probe):
            with self.assertRaisesRegex(ValueError, "symbolic link or junction"):
                run_download("https://example.invalid/file.bin", target, options,
                             threading.Event(), lambda *_: None)
        probe.assert_not_called()
        self.assertFalse(parts.exists())

    def test_custom_parts_folder_expands_home_consistently(self):
        variable = "USERPROFILE" if os.name == "nt" else "HOME"
        with patch.dict(os.environ, {variable: str(self.directory)}):
            work = _work_dir(self.directory / "file.bin", "~/parts")
        self.assertEqual(work.parent, self.directory / "parts")

    def test_publication_rechecks_destination_and_work_ancestors(self):
        target = self.directory / "file.bin"
        work = self.directory / "work"
        work.mkdir()
        part = work / "part-00.bin"
        part.write_bytes(b"fixture")
        for linked in (target.parent, work):
            with self.subTest(path=linked):
                with (patch("windows_files.has_link_component", side_effect=lambda path: path == linked),
                      patch("windows_files.mark_download") as marker):
                    with self.assertRaisesRegex(ValueError, "symbolic link or junction"):
                        _publish(target, work, {"segments": [[0, 6]]}, 7, threading.Event())
                marker.assert_not_called()
                self.assertEqual(part.read_bytes(), b"fixture")
                self.assertFalse(target.exists())


class ManagerPathSafetyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix=".manager-path-test-", dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.manager = Manager(self.directory / "state")
        self.addCleanup(self.manager.close)
        self.manager.settings.folder = str(self.directory / "downloads")

    def test_delete_refuses_linked_ancestors_and_retains_queue_entry(self):
        job, = self.manager.add(["https://example.invalid/file.bin"], hold=True)
        target = Path(job.target)
        target.write_bytes(b"fixture")
        job.status = "Completed"
        with patch("manager.has_link_component", return_value=True) as check:
            with self.assertRaisesRegex(OSError, "symbolic link or junction"):
                self.manager.delete_with_file([job])
        check.assert_called_once_with(target)
        self.assertIs(self.manager.jobs[job.id], job)
        self.assertEqual(target.read_bytes(), b"fixture")

    def test_target_selection_reserves_existing_link_names(self):
        destination = self.directory / "downloads"
        with (patch.object(Path, "is_symlink", autospec=True,
                           side_effect=lambda path: path.name == "file.bin"),
              patch.object(Path, "is_junction", return_value=False)):
            target = self.manager._target(destination, "file.bin")
        self.assertEqual(target.name, "file (2).bin")


if __name__ == "__main__":
    unittest.main()
