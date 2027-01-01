"""Offline path checks and synthetic loopback native acceptance tests."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from torrent_engine import TorrentEngine, TorrentError, _component, _raw_paths
from tools.torrent_smoke import lt, fixture, ready, wait_for, run_loopback_smoke


class PathTests(unittest.TestCase):
    def test_windows_unsafe_components(self):
        for name in ("..", ".", "", "CON", "nul.txt", "LPT1", "COM¹.txt", "a:b", "a/b", "a\\b", "a.", "a ", "bad\0name", ".veloget-job.json"):
            with self.subTest(name=name), self.assertRaises((TorrentError, UnicodeError)):
                _component(name)

    def test_original_names_are_checked_before_native_sanitizing(self):
        for name in (b"..", b"CON", b"file:stream"):
            with self.subTest(name=name), self.assertRaises(TorrentError):
                _raw_paths({b"info": {b"name": b"safe", b"files": [{b"path": [name]}]}})

    def test_v2_links_are_rejected(self):
        with self.assertRaises(TorrentError):
            _raw_paths({b"name": b"safe", b"file tree": {b"link": {b"": {b"attr": b"l"}}}})

    def test_constructor_is_inert(self):
        with tempfile.TemporaryDirectory(prefix=".torrent-inert-", dir=Path(__file__).parent) as temporary:
            folder = Path(temporary) / "not-created"
            engine = TorrentEngine(folder)
            self.assertFalse(folder.exists())
            self.assertIsNone(engine._thread)
            engine.close()

    def test_busy_payload_retains_ownership_for_safe_removal_retry(self):
        with tempfile.TemporaryDirectory(prefix=".torrent-delete-", dir=Path(__file__).parent) as temporary:
            folder = Path(temporary)
            job_id = "a" * 32
            root = folder / ("VeloGet-" + job_id)
            root.mkdir()
            marker = root / ".veloget-job.json"
            marker.write_text(json.dumps({"id": job_id}))
            payload = root / "busy.bin"
            payload.write_bytes(b"synthetic")
            engine = TorrentEngine(folder / "state")
            job = dict(id=job_id, folder=str(folder), save_path=str(root))
            original = Path.unlink
            def busy(path, *args, **kwargs):
                if path == payload:
                    raise PermissionError("synthetic native file handle")
                return original(path, *args, **kwargs)
            with patch.object(Path, "unlink", autospec=True, side_effect=busy):
                with self.assertRaises(PermissionError):
                    engine._delete_tree(job)
            self.assertTrue(marker.is_file())
            self.assertEqual(payload.read_bytes(), b"synthetic")
            engine._delete_tree(job)
            self.assertFalse(root.exists())
            engine.close()


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.engine = TorrentEngine(Path("unused-torrent-state"))
        self.job_id = "b" * 32
        self.job = self.engine._blank(self.job_id, "synthetic", "synthetic", "torrent")
        self.job["status"] = "Downloading"
        self.handle = MagicMock()
        self.engine._jobs[self.job_id] = self.job
        self.engine._handles[self.job_id] = self.handle
        self.engine._session = MagicMock()
        self.engine._lt = SimpleNamespace(**{name: type(name, (), {}) for name in
            ("metadata_received_alert", "save_resume_data_alert", "cache_flushed_alert",
             "torrent_checked_alert", "file_error_alert", "torrent_error_alert")})
        self.engine._lt.torrent_flags = SimpleNamespace(stop_when_ready=1, disable_dht=2,
                                                       disable_pex=4, disable_lsd=8)
        self.engine._finishing.add(self.job_id)
        self.engine._flushing.add(self.job_id)

    def alert(self, name):
        alert = getattr(self.engine._lt, name)()
        alert.handle = self.handle
        self.engine._session.pop_alerts.return_value = [alert]

    def test_queued_completion_cannot_override_user_pause(self):
        with patch.object(self.engine, "_save"), patch.object(self.engine, "_complete") as complete:
            self.engine._command("pause", self.job_id)
            self.alert("cache_flushed_alert")
            self.engine._alerts()
        self.assertEqual(self.job["status"], "Paused")
        complete.assert_not_called()
        self.assertNotIn(self.job_id, self.engine._flushing)

    def test_recheck_ignores_old_flush_and_returns_paused(self):
        self.engine._session.pop_alerts.return_value = []
        with (patch.object(self.engine, "_save"), patch.object(self.engine, "_guard"),
              patch.object(self.engine, "_details"), patch.object(self.engine, "_complete") as complete):
            self.engine._command("recheck", self.job_id)
            self.alert("cache_flushed_alert")
            self.engine._alerts()
            self.assertEqual(self.job["status"], "Checking")
            self.alert("torrent_checked_alert")
            self.engine._alerts()
        self.assertEqual(self.job["status"], "Paused")
        self.assertFalse(self.job["completed"])
        complete.assert_not_called()


@unittest.skipUnless(lt, "libtorrent wheel is not installed")
class NativeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix=".torrent-test-", dir=Path(__file__).parent)
        self.root = Path(self.temporary.name)
        self.torrent, self.seed, self.payloads = fixture(self.root)
        self.engine = TorrentEngine(self.root / "state", loopback_only=True)

    def tearDown(self):
        self.engine.close()
        self.temporary.cleanup()

    def test_offline_duplicate_and_controls(self):
        job = self.engine.add_torrent(self.torrent, self.root / "downloads")
        view = ready(self.engine, job)
        self.assertEqual(view["status"], "Pending")
        self.assertEqual(self.engine.listen_port, 0)
        self.assertTrue(self.engine._handles[job].status().paused)
        duplicate = self.engine.add_magnet(lt.make_magnet_uri(lt.torrent_info(str(self.torrent))), self.root / "downloads")
        wait_for(lambda: self.engine.snapshot(duplicate)["status"] == "Error")
        self.assertEqual(self.engine.snapshot(duplicate)["duplicate_of"], job)
        self.assertEqual(self.engine.snapshot(duplicate)["save_path"], "")
        self.engine.configure(job, sequential=True, seed=True, ratio_limit=1.5, upload_limit=1234, download_limit=2345).result(30)
        self.assertEqual(self.engine.snapshot(job)["config"]["upload_limit"], 1234)
        self.assertEqual(self.engine._handles[job].upload_limit(), 1234)
        self.engine.set_priorities(job, [7, 0]).result(30)
        self.assertEqual(self.engine.snapshot(job)["selected_size"], len(self.payloads[0]))
        with self.assertRaises(TorrentError):
            self.engine.set_priorities(job, [8, 0]).result(30)
        with self.assertRaises(TorrentError):
            self.engine.configure(job, dht=True).result(30)
        with self.assertRaises(TorrentError):
            self.engine.connect_peer(job, "127.0.0.1", 1).result(30)
        self.engine.pause(job).result(30)
        self.assertEqual(self.engine.snapshot(job)["status"], "Paused")
        self.engine.recheck(job).result(30)
        self.assertEqual(self.engine.listen_port, 0)

    def test_low_disk_and_link_guards(self):
        job = self.engine.add_torrent(self.torrent, self.root / "downloads")
        ready(self.engine, job)
        with patch("torrent_engine.shutil.disk_usage", return_value=type("Disk", (), {"free": 1})()):
            with self.assertRaisesRegex(TorrentError, "free disk"):
                self.engine.start(job).result(30)
        self.assertEqual(self.engine.listen_port, 0)
        with patch("torrent_engine.has_link_component", return_value=True):
            with self.assertRaisesRegex(TorrentError, "symbolic link"):
                self.engine.start(job).result(30)
        self.assertEqual(self.engine.listen_port, 0)

    def test_malformed_metadata_never_starts_network(self):
        self.torrent.write_bytes(lt.bencode({b"info": {b"name": b"CON", b"length": 1, b"piece length": 16384, b"pieces": b"a" * 20}}))
        job = self.engine.add_torrent(self.torrent, self.root / "downloads")
        wait_for(lambda: self.engine.snapshot(job)["status"] == "Error")
        self.assertEqual(self.engine.listen_port, 0)
        self.assertFalse((self.root / "downloads").exists())

    def test_loopback_acceptance(self):
        result = run_loopback_smoke(self.root)
        self.assertTrue(result["magnet_metadata"])
        print("\nLoopback evidence:", json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
