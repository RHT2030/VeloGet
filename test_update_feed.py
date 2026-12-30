"""Offline update-feed, installer integrity, cancellation, and path tests."""

from dataclasses import FrozenInstanceError
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request

import update_feed as feed


class Response(io.BytesIO):
    def __init__(self, data, url, headers=None, status=200, chunk=65536):
        super().__init__(data)
        self._url, self.status, self.chunk = url, status, chunk
        self.headers = headers or {}

    def geturl(self):
        return self._url

    def read1(self, size=-1):
        return self.read(min(size, self.chunk))


class UpdateFeedTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix=".update-test-", dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.payload = b"VeloGet MSI offline fixture\x00" * 6000
        self.release = feed.Release("2.0.6", len(self.payload), hashlib.sha256(self.payload).hexdigest(), "Release notes")
        # Any test that forgets to mock the transport must fail before a network request.
        network = patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("Network is forbidden in unit tests"))
        network.start()
        self.addCleanup(network.stop)
        marker = patch("update_feed._mark_download")
        self.marker = marker.start()
        self.addCleanup(marker.stop)

    def metadata(self, version="2.0.6"):
        release = feed.Release(version, self.release.size, self.release.sha256, "Notes")
        return {"tag_name": f"v{version}", "draft": False, "prerelease": False,
                "html_url": release.page, "url": "https://api.github.com/repos/RHT2030/VeloGet/releases/123",
                "body": "Notes", "assets": [{"name": release.filename, "size": release.size,
                "state": "uploaded", "digest": f"sha256:{release.sha256}", "browser_download_url": release.url,
                "url": "https://api.github.com/repos/RHT2030/VeloGet/releases/assets/456"}]}

    def check(self, metadata, current="2.0.5", **response_args):
        response = Response(json.dumps(metadata).encode(), feed._API,
                            {"Content-Type": "application/json"}, **response_args)
        opener = SimpleNamespace(open=Mock(return_value=response))
        with patch("update_feed._opener", return_value=opener):
            result = feed.check_latest(current)
        return result, opener

    def transport(self, payload=None, headers=None, url=None, status=200, chunk=65536):
        response = Response(self.payload if payload is None else payload, url or self.release.url,
                            headers or {}, status, chunk)
        opener = SimpleNamespace(open=Mock(return_value=response))
        return patch("update_feed._opener", return_value=opener), opener

    def download(self, stop=None, progress=None, folder=None):
        return feed.download_update(self.release, folder or self.directory / "updates",
                                    stop or threading.Event(), progress or (lambda _: None))

    def test_release_is_frozen_and_urls_are_derived_from_fixed_repository(self):
        self.assertEqual(self.release.filename, "VeloGet-Setup-2.0.6-x64.msi")
        self.assertEqual(self.release.url, "https://github.com/RHT2030/VeloGet/releases/download/v2.0.6/VeloGet-Setup-2.0.6-x64.msi")
        self.assertEqual(self.release.page, "https://github.com/RHT2030/VeloGet/releases/tag/v2.0.6")
        with self.assertRaises(FrozenInstanceError):
            self.release.version = "9.0.0"

    def test_versions_and_digest_must_be_canonical_and_fit_windows_installer(self):
        for version in ("v2.0.6", "2.0", "2.0.6.0", "2.0.6-beta", "2.0.6+build", "02.0.6",
                        "256.0.0", "2.256.0", "2.0.65536", "2.0.-1", "../2.0.6", "2.0.6\n", None):
            with self.subTest(version=version), self.assertRaises(ValueError):
                feed.Release(version, self.release.size, self.release.sha256, "")
        for digest in ("a" * 63, "A" * 64, "sha256:" + "a" * 64, None):
            with self.subTest(digest=digest), self.assertRaises(ValueError):
                feed.Release("2.0.6", self.release.size, digest, "")
        feed.Release("255.255.65535", self.release.size, self.release.sha256, "")

    def test_latest_newer_release_is_validated_with_numeric_comparison(self):
        result, opener = self.check(self.metadata("2.0.10"), "2.0.9")
        self.assertEqual(result.version, "2.0.10")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, feed._API)
        self.assertFalse(request.has_header("Authorization"))
        self.assertFalse(request.has_header("Cookie"))
        self.assertEqual(request.get_header("Accept-encoding"), "identity")
        self.assertLessEqual(opener.open.call_args.kwargs["timeout"], 5)

    def test_drafts_prereleases_equal_and_older_versions_do_not_update(self):
        for flag in ("draft", "prerelease"):
            metadata = self.metadata()
            metadata[flag] = True
            metadata["tag_name"] = "v2.0.6-beta"
            self.assertIsNone(self.check(metadata)[0])
        for version in ("2.0.5", "2.0.4", "1.255.65535"):
            metadata = self.metadata(version)
            metadata["assets"] = []
            self.assertIsNone(self.check(metadata)[0])
        self.assertIsNone(self.check(self.metadata("2.0.5"), "v2.0.5")[0])

    def test_release_repository_tag_and_flags_are_not_trusted(self):
        changes = [{"html_url": "https://github.com/attacker/VeloGet/releases/tag/v2.0.6"},
                   {"url": "https://api.github.com/repos/attacker/VeloGet/releases/123"},
                   {"tag_name": "2.0.6"}, {"tag_name": "v2.0.6-beta"}, {"tag_name": "v256.0.0"},
                   {"draft": "false"}, {"prerelease": 0}]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(self.metadata() | change)

    def test_asset_name_url_upload_state_and_digest_must_match_exactly(self):
        changes = [{"name": "VeloGet-Setup-2.0.6-x86.msi"}, {"name": "../VeloGet-Setup-2.0.6-x64.msi"},
                   {"browser_download_url": self.release.url + "?other=true"},
                   {"browser_download_url": self.release.url.replace("RHT2030", "attacker")},
                   {"url": "https://api.github.com/repos/attacker/VeloGet/releases/assets/456"},
                   {"digest": None}, {"digest": "sha512:" + "a" * 64}, {"digest": "sha256:" + "A" * 64},
                   {"state": "new"}]
        for change in changes:
            metadata = self.metadata()
            metadata["assets"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(metadata)
        metadata = self.metadata()
        metadata["assets"] *= 2
        with self.assertRaises(ValueError):
            self.check(metadata)

    def test_asset_sizes_are_bounded_and_booleans_are_not_numbers(self):
        for size in (-1, 0, 1023, True, 1.5, "1024", feed._MAX_SIZE + 1):
            metadata = self.metadata()
            metadata["assets"][0]["size"] = size
            with self.subTest(size=size), self.assertRaises(ValueError):
                self.check(metadata)

    def test_notes_are_bounded_plain_text_without_markup_or_display_controls(self):
        metadata = self.metadata()
        metadata["body"] = "<h1>Changes</h1>\n[Read](javascript:alert)\n&lt;img src='remote'&gt;\x00\u202e\x1b[31mRed\x1b[0m"
        notes = self.check(metadata)[0].notes
        self.assertIn("Changes", notes)
        self.assertIn("Read", notes)
        for value in ("<", ">", "javascript:", "\x00", "\u202e", "\x1b"):
            self.assertNotIn(value, notes)
        self.assertLessEqual(len(feed.Release("2.0.6", self.release.size, self.release.sha256, "x" * 40000).notes), 16000)

    def test_feed_size_content_type_redirect_and_duplicate_fields_are_rejected(self):
        for response in (
            Response(b"x" * (feed._MAX_METADATA + 1), feed._API, {"Content-Type": "application/json"}),
            Response(b"{}", feed._API, {"Content-Type": "text/html"}),
            Response(b"{}", "https://example.com/feed", {"Content-Type": "application/json"}),
            Response(b'{"draft":false,"draft":true}', feed._API, {"Content-Type": "application/json"}),
            Response(b"{}", feed._API, {"Content-Type": "application/json", "Content-Encoding": "gzip"}),
        ):
            with self.subTest(url=response.geturl()), patch("update_feed._opener", return_value=SimpleNamespace(open=Mock(return_value=response))):
                with self.assertRaises(ValueError):
                    feed.check_latest("2.0.5")

    def test_only_exact_github_asset_and_https_release_asset_redirects_are_allowed(self):
        request = Request(self.release.url)
        handler = feed._Redirects(self.release)
        allowed = "https://release-assets.githubusercontent.com/github-production-release-asset/123?sig=temporary"
        self.assertEqual(handler.redirect_request(request, None, 302, "Found", {}, allowed).full_url, allowed)
        for url in ("http://release-assets.githubusercontent.com/file", "https://release-assets.githubusercontent.com.evil/file",
                    "https://user:pass@release-assets.githubusercontent.com/file", "https://release-assets.githubusercontent.com:8443/file",
                    "https://github.com/attacker/VeloGet/file", "file:///tmp/installer.msi", allowed + "#fragment"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                handler.redirect_request(request, None, 302, "Found", {}, url)
        with self.assertRaises(ValueError):
            feed._Redirects().redirect_request(Request(feed._API), None, 302, "Found", {}, feed._API)

    def test_redirect_honors_cancellation(self):
        stop = threading.Event()
        stop.set()
        with self.assertRaises(InterruptedError):
            feed._Redirects(self.release, stop).redirect_request(Request(self.release.url), None, 302, "Found", {}, self.release.url)

    def test_download_verifies_marks_and_atomically_publishes_with_cumulative_progress(self):
        transport, opener = self.transport(headers={"Content-Length": str(self.release.size)},
                                           url="https://release-assets.githubusercontent.com/file?signature=temporary", chunk=32000)
        progress = []
        replace = os.replace
        def publish(source, target, **kwargs):
            self.assertTrue(self.marker.called)
            self.assertFalse((self.directory / "updates" / self.release.filename).exists())
            return replace(source, target, **kwargs)
        with transport, patch("update_feed.os.replace", side_effect=publish):
            target = self.download(progress=progress.append)
        self.assertEqual(target.read_bytes(), self.payload)
        self.assertEqual(target.name, self.release.filename)
        self.assertEqual(progress[0], 0)
        self.assertEqual(progress[-1], self.release.size)
        self.assertEqual(progress, sorted(set(progress)))
        self.assertIsNone(feed.verify_update(self.release, target))
        self.assertEqual(list(target.parent.iterdir()), [target])
        self.assertEqual(opener.open.call_args.args[0].full_url, self.release.url)

    def test_valid_cache_is_reverified_and_used_without_network(self):
        folder = self.directory / "updates"
        folder.mkdir()
        target = folder / self.release.filename
        target.write_bytes(self.payload)
        progress = []
        with patch("update_feed._opener") as opener:
            self.assertEqual(self.download(progress=progress.append), target)
        opener.assert_not_called()
        self.assertEqual(progress, [self.release.size])

    def test_corrupt_cache_is_replaced_only_after_successful_verification(self):
        folder = self.directory / "updates"
        folder.mkdir()
        target = folder / self.release.filename
        original = b"x" * self.release.size
        target.write_bytes(original)
        transport, _ = self.transport(payload=b"bad")
        with transport, self.assertRaises(ValueError):
            self.download()
        self.assertEqual(target.read_bytes(), original)
        transport, _ = self.transport()
        with transport:
            self.download()
        self.assertEqual(target.read_bytes(), self.payload)

    def test_wrong_hash_short_or_excess_bodies_never_publish_or_leave_staging_files(self):
        for payload in (b"x" * self.release.size, self.payload[:-1], self.payload + b"x"):
            with self.subTest(length=len(payload)):
                transport, _ = self.transport(payload=payload)
                with transport, self.assertRaises(ValueError):
                    self.download()
                self.assertEqual(list((self.directory / "updates").iterdir()), [])

    def test_bad_status_headers_or_final_host_never_publish(self):
        for kwargs in ({"status": 206}, {"headers": {"Content-Length": str(self.release.size - 1)}},
                       {"headers": {"Content-Encoding": "gzip"}}, {"url": "https://evil.example/file.msi"}):
            transport, _ = self.transport(**kwargs)
            with self.subTest(kwargs=kwargs), transport, self.assertRaises(ValueError):
                self.download()
            self.assertEqual(list((self.directory / "updates").iterdir()), [])

    def test_stop_before_download_does_not_create_directory_or_access_network(self):
        stop = threading.Event()
        stop.set()
        with patch("update_feed._opener") as opener, self.assertRaises(InterruptedError):
            self.download(stop=stop)
        opener.assert_not_called()
        self.assertFalse((self.directory / "updates").exists())

    def test_stop_during_transfer_cleans_partial_file(self):
        stop = threading.Event()
        transport, _ = self.transport(chunk=1024)
        with transport, self.assertRaises(InterruptedError):
            self.download(stop=stop, progress=lambda done: stop.set() if done else None)
        self.assertEqual(list((self.directory / "updates").iterdir()), [])

    def test_socket_timeout_and_deadline_clean_partial_file(self):
        response = Response(self.payload, self.release.url)
        response.read1 = Mock(side_effect=TimeoutError("socket timed out"))
        with patch("update_feed._opener", return_value=SimpleNamespace(open=Mock(return_value=response))):
            with self.assertRaises(TimeoutError):
                self.download()
        self.assertEqual(list((self.directory / "updates").iterdir()), [])
        with patch("update_feed._DOWNLOAD_SECONDS", 0), self.assertRaises(TimeoutError):
            self.download()
        self.assertEqual(list((self.directory / "updates").iterdir()), [])

    def test_verify_rechecks_filename_size_digest_and_regular_file(self):
        target = self.directory / self.release.filename
        target.write_bytes(self.payload)
        feed.verify_update(self.release, target)
        target.write_bytes(b"x" * self.release.size)
        with self.assertRaises(ValueError):
            feed.verify_update(self.release, target)
        target.write_bytes(b"x")
        with self.assertRaises(ValueError):
            feed.verify_update(self.release, target)
        wrong = self.directory / "other.msi"
        wrong.write_bytes(self.payload)
        with self.assertRaises(ValueError):
            feed.verify_update(self.release, wrong)
        target.unlink()
        target.mkdir()
        with self.assertRaises(ValueError):
            feed.verify_update(self.release, target)

    def test_parent_traversal_and_reparse_components_are_rejected_before_network(self):
        with patch("update_feed._opener") as opener, self.assertRaises(ValueError):
            self.download(folder=self.directory / "nested" / ".." / "outside")
        opener.assert_not_called()
        original = Path.lstat
        def inspect(path):
            if path == self.directory:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=feed._REPARSE, st_nlink=1)
            return original(path)
        with patch.object(Path, "lstat", autospec=True, side_effect=inspect), patch("update_feed._opener") as opener:
            with self.assertRaisesRegex(ValueError, "reparse"):
                self.download()
        opener.assert_not_called()

    def test_hardlinked_installers_are_never_accepted(self):
        target = self.directory / self.release.filename
        target.write_bytes(self.payload)
        try:
            os.link(target, self.directory / "alias.msi")
        except OSError as error:
            self.skipTest(str(error))
        with self.assertRaisesRegex(ValueError, "hard links"):
            feed.verify_update(self.release, target)

    def test_linked_folder_cannot_redirect_download_outside_destination(self):
        outside = self.directory / "outside"
        outside.mkdir()
        linked = self.directory / "updates"
        try:
            linked.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            if os.name != 'nt' or error.winerror != 1314:
                self.skipTest(str(error))
            # Non-admin Windows installations can create directory junctions
            # while symlinks require a separate developer privilege.
            import _winapi
            _winapi.CreateJunction(str(outside), str(linked))
        with patch("update_feed._opener") as opener, self.assertRaisesRegex(ValueError, "links"):
            self.download(folder=linked)
        opener.assert_not_called()
        self.assertEqual(list(outside.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
