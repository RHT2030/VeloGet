"""Loopback coverage for safe conditional refresh of completed HTTP files."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from sync_downloads import run_refresh
from transfer import BandwidthPool, DownloadOptions, DownloadPaused, RollingQuota


OLD = b"previous complete download" * 4096
NEW = b"new remote version" * 8192


class Fixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        state = self.server.fixture
        state["requests"].append(dict(self.headers))
        if state.get("redirect"):
            self.send_response(302)
            self.send_header("Location", state["redirect"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        unchanged = (state.get("etag") and self.headers.get("If-None-Match") == state["etag"])
        if not state.get("etag") and state.get("modified"):
            unchanged = self.headers.get("If-Modified-Since") == state["modified"]
        status = state.get("status", 304 if unchanged else 200)
        body = b"" if status == 304 else state["body"]
        self.send_response(status)
        if state.get("etag"):
            self.send_header("ETag", state["etag"])
        if state.get("modified"):
            self.send_header("Last-Modified", state["modified"])
        if state.get("partial"):
            self.send_header("Content-Range", f"bytes 0-{len(body)-1}/{len(body)}")
        if state.get("unknown"):
            self.send_header("Connection", "close")
            self.close_connection = True
        else:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if state.get("truncate") or state.pop("truncate_once", False):
            body = body[:1024]
            self.close_connection = True
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class RefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/file?private-token=secret"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix=".refresh-test-", dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.target = self.directory / "completed.bin"
        self.target.write_bytes(OLD)
        self.metadata = self.directory / "private-state"
        self.server.fixture = {"body": OLD, "etag": '"old"', "requests": []}
        self.events = []

    def refresh(self, **kwargs):
        return run_refresh(kwargs.pop("url", self.url), self.target,
                           kwargs.pop("options", DownloadOptions(retries=0)),
                           kwargs.pop("stop", threading.Event()),
                           kwargs.pop("progress", lambda *event: self.events.append(event)),
                           metadata_dir=self.metadata, job_id=kwargs.pop("job_id", "job-1"), **kwargs)

    def assert_no_staging(self):
        self.assertEqual(list(self.directory.glob(".wayline-refresh-*")), [])
        if self.metadata.exists():
            self.assertEqual(list(self.metadata.glob(".refresh-state-*")), [])

    def test_scan_failure_preserves_original_and_validators(self):
        self.refresh()
        self.server.fixture.update(body=b'changed file', etag='"changed"')
        def reject(path):
            self.assertEqual(path.read_bytes(), b'changed file')
            raise ValueError('Scan failed')
        with self.assertRaisesRegex(ValueError, 'Scan failed'):
            self.refresh(options=DownloadOptions(before_publish=reject))
        self.assertEqual(self.target.read_bytes(), OLD)
        self.refresh()
        self.assertEqual(self.target.read_bytes(), b'changed file')

    def test_first_run_compares_then_etag_304_preserves_file(self):
        before = self.target.stat().st_mtime_ns
        self.assertEqual(self.refresh(), self.target)
        self.assertEqual(self.target.stat().st_mtime_ns, before)
        self.assertNotIn("If-None-Match", self.server.fixture["requests"][0])
        self.refresh()
        self.assertEqual(self.server.fixture["requests"][-1]["If-None-Match"], '"old"')
        self.assertEqual(self.target.read_bytes(), OLD)
        self.assertEqual(self.events[-1], (len(OLD), len(OLD)))
        state_text = next(self.metadata.glob("*.json")).read_text(encoding="utf-8")
        self.assertNotIn("private-token", state_text)
        self.assertNotIn(str(self.target), state_text)
        if os.name != "nt":
            self.assertEqual(next(self.metadata.glob("*.json")).stat().st_mode & 0o077, 0)
        self.assert_no_staging()

    def test_first_run_fetches_and_atomically_replaces_changed_bytes(self):
        self.server.fixture.update(body=NEW, etag='"new"')
        self.refresh()
        self.assertEqual(self.target.read_bytes(), NEW)
        self.refresh()
        self.assertEqual(self.server.fixture["requests"][-1]["If-None-Match"], '"new"')
        self.assert_no_staging()

    def test_modified_since_fallback_and_unknown_length(self):
        self.server.fixture.update(etag="", modified="Thu, 26 Nov 2026 12:00:00 GMT", unknown=True)
        self.refresh()
        self.refresh()
        self.assertEqual(self.server.fixture["requests"][-1]["If-Modified-Since"],
                         self.server.fixture["modified"])
        self.server.fixture.update(body=NEW, modified="Thu, 26 Nov 2026 13:00:00 GMT")
        self.refresh()
        self.assertEqual(self.target.read_bytes(), NEW)

    def test_changed_local_file_invalidates_saved_validators(self):
        self.refresh()
        self.target.write_bytes(b"locally changed before refresh")
        self.refresh()
        self.assertNotIn("If-None-Match", self.server.fixture["requests"][-1])
        self.assertEqual(self.target.read_bytes(), OLD)

    def test_changed_remote_without_validators_is_compared_every_time(self):
        self.server.fixture["etag"] = ""
        self.refresh()
        self.server.fixture["body"] = NEW
        self.refresh()
        self.assertEqual(self.target.read_bytes(), NEW)
        self.assertTrue(all("If-None-Match" not in request for request in self.server.fixture["requests"]))

    def test_truncated_or_partial_response_keeps_previous_file(self):
        for changes in ({"truncate": True}, {"partial": True}, {"status": 206}):
            with self.subTest(changes=changes):
                self.server.fixture = {"body": NEW, "etag": '"new"', "requests": [], **changes}
                with self.assertRaises((EOFError, ValueError)):
                    self.refresh()
                self.assertEqual(self.target.read_bytes(), OLD)
                self.assert_no_staging()

    def test_pause_preserves_previous_file_and_metadata_baseline(self):
        self.refresh()
        saved = next(self.metadata.glob("*.json")).read_bytes()
        self.server.fixture.update(body=NEW, etag='"new"')
        stop = threading.Event()
        def pause(done, total):
            if done:
                stop.set()
        with self.assertRaises(DownloadPaused):
            self.refresh(stop=stop, progress=pause)
        self.assertEqual(self.target.read_bytes(), OLD)
        self.assertEqual(next(self.metadata.glob("*.json")).read_bytes(), saved)
        self.assert_no_staging()

    def test_external_change_during_download_is_preserved(self):
        self.server.fixture.update(body=NEW, etag='"new"')
        def edit(done, total):
            if done:
                self.target.write_bytes(b"user edit during refresh")
        with self.assertRaisesRegex(ValueError, "local file changed"):
            self.refresh(progress=edit)
        self.assertEqual(self.target.read_bytes(), b"user edit during refresh")
        self.assert_no_staging()

    def test_external_change_during_304_is_preserved(self):
        self.refresh()
        def edit(done, total):
            self.target.write_bytes(b"user edit during unchanged response")
        with self.assertRaisesRegex(ValueError, "local file changed"):
            self.refresh(progress=edit)
        self.assertEqual(self.target.read_bytes(), b"user edit during unchanged response")

    def test_truncated_response_retries_without_publishing_partial_bytes(self):
        self.server.fixture.update(body=NEW, etag='"new"', truncate_once=True)
        self.refresh(options=DownloadOptions(retries=1))
        self.assertEqual(len(self.server.fixture["requests"]), 2)
        self.assertEqual(self.target.read_bytes(), NEW)
        self.assert_no_staging()

    def test_metadata_or_publication_failure_keeps_previous_file(self):
        self.server.fixture.update(body=NEW, etag='"new"')
        with patch("sync_downloads._save_metadata", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.refresh()
        self.assertEqual(self.target.read_bytes(), OLD)
        original_replace = os.replace
        def fail_publication(source, destination):
            if Path(destination) == self.target:
                raise OSError("target is locked")
            return original_replace(source, destination)
        with patch("sync_downloads.os.replace", side_effect=fail_publication):
            with self.assertRaises(OSError):
                self.refresh()
        self.assertEqual(self.target.read_bytes(), OLD)
        self.refresh()
        self.assertNotIn("If-None-Match", self.server.fixture["requests"][-1])
        self.assertEqual(self.target.read_bytes(), NEW)
        self.assert_no_staging()

    def test_cross_origin_redirect_drops_authentication_and_validators(self):
        self.refresh()
        second = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        second.fixture = {"body": NEW, "etag": '"new"', "requests": []}
        thread = threading.Thread(target=second.serve_forever, daemon=True)
        thread.start()
        try:
            self.server.fixture["redirect"] = f"http://127.0.0.1:{second.server_port}/new"
            self.refresh(options=DownloadOptions(username="user", password="secret", retries=0))
            request = second.fixture["requests"][-1]
            self.assertNotIn("Authorization", request)
            self.assertNotIn("If-None-Match", request)
            self.assertEqual(self.target.read_bytes(), NEW)
        finally:
            second.shutdown()
            second.server_close()
            thread.join()

    def test_corrupt_metadata_reestablishes_baseline_and_unverified_304_is_rejected(self):
        self.refresh()
        state = next(self.metadata.glob("*.json"))
        state.write_text("{broken", encoding="utf-8")
        self.refresh()
        self.assertNotIn("If-None-Match", self.server.fixture["requests"][-1])
        self.assertEqual(json.loads(state.read_text())["etag"], '"old"')
        self.server.fixture["status"] = 304
        with self.assertRaisesRegex(ValueError, "unverified unchanged"):
            self.refresh(job_id="fresh-job")
        self.assertEqual(self.target.read_bytes(), OLD)

    def test_quota_accounts_received_refresh_bytes(self):
        quota = RollingQuota(self.directory / "quota.json")
        quota.configure(len(NEW) * 2, 60)
        self.server.fixture.update(body=NEW, etag='"new"')
        self.refresh(options=DownloadOptions(retries=0, shared_bandwidth=BandwidthPool(quota)))
        self.assertEqual(quota.snapshot()["used_bytes"], len(NEW))
        self.refresh(options=DownloadOptions(retries=0, shared_bandwidth=BandwidthPool(quota)))
        self.assertEqual(quota.snapshot()["used_bytes"], len(NEW))

    def test_refresh_requests_identity_encoding_and_discover_handles_corrupt_gzip(self):
        from sources import discover
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.server.fixture.update(body=NEW, etag='"id-enc"')
        self.refresh()
        last_headers = {k.lower(): v for k, v in self.server.fixture["requests"][-1].items()}
        self.assertEqual(last_headers.get("accept-encoding"), "identity")

        class BadGzipHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", "8")
                self.end_headers()
                self.wfile.write(b"not-gzip")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), BadGzipHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with self.assertRaisesRegex(ValueError, "Could not read that public page"):
                discover(f"http://127.0.0.1:{srv.server_port}/")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
