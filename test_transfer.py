"""Loopback integration checks; run with python -m unittest test_transfer -v."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import random
import socket
import socketserver
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zlib

from transfer import (BandwidthPool, DownloadOptions, DownloadPaused, RollingQuota,
                      _check_disk_space, _retry_delay, discard_partial,
                      parse_content_disposition_filename, probe_url_metadata, run_download)


PAYLOAD = bytes(range(256)) * 8192
CHANGED = bytes(reversed(range(256))) * 8192


class Fixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):
        state = self.server.fixture
        with state["lock"]:
            state["requests"].append((self.path, self.headers.get("Range"),
                                      self.headers.get("Authorization"), self.headers.get("If-Range"),
                                      self.headers.get("Cookie"), self.headers.get("Referer")))
        path = self.path.split("?", 1)[0]
        if path in {"/redirect", "/redirect-hop"}:
            self.send_response(302)
            self.send_header("Location", state["redirect" if path == "/redirect" else "redirect_hop"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/auth" and self.headers.get("Authorization") != "Basic " + base64.b64encode(b"user:secret").decode():
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/retry":
            with state["lock"]:
                state["failures"] += 1
                failure = state["failures"] == 1
            if failure:
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        data = state.get("routes", {}).get(path, state.get("data", PAYLOAD))
        if path == "/empty":
            data = b""
        if path == "/compressed":
            body = state["compressed_body"]
            self.send_response(200)
            self.send_header("Content-Encoding", state["compressed_encoding"])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/gzip-srt":
            plain = b"1\n00:00:00,000 --> 00:00:02,000\nSubtitles v2\n"
            gz = gzip.compress(plain)
            self.send_response(200)
            self.send_header("Content-Type", "application/x-subrip")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(gz)))
            self.end_headers()
            self.wfile.write(gz)
            return
        if path == "/gzip-bomb":
            gz = gzip.compress(b"Z" * 16384)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(gz)))
            self.end_headers()
            self.wfile.write(gz)
            return
        ranges = path not in {"/single", "/unknown", "/single-truncated"}
        range_header = self.headers.get("Range")
        if path == "/flaky-range" and range_header != "bytes=0-0":
            ranges = False
        if path == "/change-midway" and range_header != "bytes=0-0":
            with state["lock"]:
                state["data"] = CHANGED
                state["etag"] = '"v2"'
            data = CHANGED
        if_range = self.headers.get("If-Range")
        if if_range and if_range != state["etag"]:
            ranges = False
        start, end = 0, len(data) - 1
        code = 200
        if ranges and range_header:
            start_text, end_text = range_header.removeprefix("bytes=").split("-")
            start, end = int(start_text), min(int(end_text), len(data) - 1)
            if start >= len(data):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(data)}")
                self.send_header("Content-Length", "0")
                self.send_header("ETag", state["etag"])
                self.end_headers()
                return
            code = 206
        body = data[start:end + 1]
        self.send_response(code)
        if path != "/no-validator" and not (path == "/validator-lost" and range_header != "bytes=0-0"):
            self.send_header("ETag", state["etag"])
        if code == 206:
            if path == "/bad-range" and range_header != "bytes=0-0":
                self.send_header("Content-Range", f"bytes {start + 1}-{end + 1}/{len(data)}")
            else:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        if path == "/unknown":
            self.send_header("Connection", "close")
        else:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        truncate = False
        if path == "/single-truncated" or (path == "/truncate" and range_header != "bytes=0-0"):
            with state["lock"]:
                if not state["truncated"]:
                    state["truncated"] = True
                    truncate = True
        try:
            if path == "/uneven" and range_header != "bytes=0-0":
                if 0 < start < len(data) // 4:
                    state["donated"].set()
                if start == 0:
                    self.wfile.write(body[:65536])
                    self.wfile.flush()
                    state["donated"].wait(3)
                    for position in range(65536, len(body), 65536):
                        self.wfile.write(body[position:position + 65536])
                        self.wfile.flush()
                        time.sleep(0.002)
                    return
            if truncate:
                self.wfile.write(body[:65536])
                self.wfile.flush()
                self.close_connection = True
                return
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class FTPFixture(socketserver.StreamRequestHandler):
    def reply(self, text):
        self.wfile.write((text + "\r\n").encode("ascii"))
        self.wfile.flush()

    def handle(self):
        state = self.server.fixture
        passive = None
        offset = 0
        self.reply("220 Loopback fixture")
        try:
            while line := self.rfile.readline():
                command, _, argument = line.decode("utf-8").rstrip("\r\n").partition(" ")
                with state["lock"]:
                    state["commands"].append((command, argument))
                if command == "USER":
                    self.reply("331 Password required")
                elif command == "PASS":
                    if state.get("password") is not None and argument != state["password"]:
                        self.reply("530 Login incorrect")
                    else:
                        self.reply("230 Login accepted")
                elif command in {"TYPE", "NOOP"}:
                    self.reply("200 OK")
                elif command == "SIZE":
                    self.reply(f"213 {len(state['data'])}")
                elif command == "MDTM":
                    self.reply("213 " + state["modified"])
                elif command == "PASV":
                    if passive is not None:
                        passive.close()
                    passive = socket.socket()
                    passive.bind(("127.0.0.1", 0))
                    passive.listen(1)
                    passive.settimeout(5)
                    port = passive.getsockname()[1]
                    self.reply(f"227 Entering Passive Mode (127,0,0,1,{port // 256},{port % 256})")
                elif command == "REST":
                    if state.get("reject_rest"):
                        self.reply("502 REST is unavailable")
                    else:
                        offset = int(argument)
                        self.reply("350 Restart accepted")
                elif command == "RETR":
                    self.reply("150 Opening binary data connection")
                    data, _ = passive.accept()
                    try:
                        with data:
                            data.sendall(state["data"][offset:])
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        pass
                    offset = 0
                    passive.close()
                    passive = None
                    self.reply("226 Transfer complete")
                elif command == "QUIT":
                    self.reply("221 Goodbye")
                    return
                else:
                    self.reply("502 Unsupported command")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            if passive is not None:
                passive.close()


class TransferTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix=".transfer-test-", dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.target = Path(self.temp.name) / "file.bin"
        self.server.fixture = {"lock": threading.Lock(), "requests": [], "etag": '"v1"',
                               "data": PAYLOAD, "failures": 0, "truncated": False}
        self.events = []

    def download(self, path="/range", options=None, stop=None, callback=None):
        return run_download(self.base + path, self.target, options or DownloadOptions(),
                            stop or threading.Event(), callback or (lambda a, b: self.events.append((a, b))))

    def assert_payload(self, expected=PAYLOAD):
        self.assertEqual(self.target.read_bytes(), expected)
        self.assertFalse(self.target.with_name("." + self.target.name + ".wayline-part").exists())

    def pause(self, path="/range"):
        stop = threading.Event()
        def callback(done, total):
            self.events.append((done, total))
            if done >= 128 * 1024:
                stop.set()
        with self.assertRaises(DownloadPaused):
            self.download(path, DownloadOptions(limit_kib=1024), stop, callback)
        self.assertFalse(self.target.exists())

    def test_parallel_ranges_and_monotonic_progress(self):
        self.assertEqual(self.download(), self.target)
        self.assert_payload()
        requests = self.server.fixture["requests"]
        self.assertGreaterEqual(len(requests), 5)
        self.assertTrue(all(r[1] is not None for r in requests))
        self.assertEqual([a for a, b in self.events], sorted(a for a, b in self.events))
        self.assertEqual(self.events[-1], (len(PAYLOAD), len(PAYLOAD)))

    def test_host_connection_cap_resumes_previously_parallel_file(self):
        self.pause()
        work = self.target.with_name(".file.bin.wayline-part")
        retained = sum(item["size"] for item in json.loads((work / "state.json").read_text())["checkpoints"])
        self.events.clear()
        with patch("transfer.concurrent.futures.ThreadPoolExecutor", wraps=ThreadPoolExecutor) as pool:
            self.download(options=DownloadOptions(host_connections={"127.0.0.1": 1}))
        self.assertEqual(pool.call_args.kwargs["max_workers"], 1)
        self.assertEqual(self.events[0][0], retained)
        self.assert_payload()

    def test_host_connection_cap_matches_requested_and_probed_host(self):
        self.server.fixture["redirect"] = f"http://localhost:{self.server.server_port}/range"
        for host in ("127.0.0.1", "localhost"):
            with self.subTest(host=host):
                self.server.fixture["requests"].clear()
                self.download("/redirect", DownloadOptions(host_connections={host: 1, "example.org": 2}))
                self.assert_payload()
                self.assertEqual([item[1] for item in self.server.fixture["requests"] if item[0] == "/range"],
                                 ["bytes=0-0", f"bytes=0-{len(PAYLOAD) - 1}"])
                self.target.unlink()

    def test_lower_limit_on_intermediate_redirect_uses_a_single_stream(self):
        self.server.fixture["redirect"] = f"http://localhost:{self.server.server_port}/redirect-hop"
        self.server.fixture["redirect_hop"] = self.base + "/range"
        self.download("/redirect", DownloadOptions(host_connections={"localhost": 1}))
        self.assert_payload()
        self.assertEqual([item[1] for item in self.server.fixture["requests"] if item[0] == "/redirect-hop"],
                         ["bytes=0-0"])

    def test_pause_resume_verified_parts(self):
        self.pause()
        work = self.target.with_name("." + self.target.name + ".wayline-part")
        metadata = json.loads((work / "state.json").read_text())
        done = sum(c["size"] for c in metadata["checkpoints"])
        self.assertGreater(done, 0)
        self.assertNotIn(self.base, (work / "state.json").read_text())
        self.events.clear()
        self.server.fixture["requests"].clear()
        self.download()
        self.assertEqual(self.events[0][0], done)
        self.assert_payload()
        self.assertTrue(any(r[1] and not r[1].endswith("-0") and int(r[1].split("=")[1].split("-")[0]) > 0
                            for r in self.server.fixture["requests"]))

    def test_idle_connections_redistribute_slow_range_and_resume(self):
        data = random.Random(17).randbytes(8 * 1024 * 1024)
        self.server.fixture.update(data=data, donated=threading.Event())
        stop = threading.Event()
        def progress(done, total):
            if self.server.fixture["donated"].is_set():
                stop.set()
        with self.assertRaises(DownloadPaused):
            self.download("/uneven", stop=stop, callback=progress)
        self.assertTrue(self.server.fixture["donated"].is_set())
        work = self.target.with_name(".file.bin.wayline-part")
        metadata = json.loads((work / "state.json").read_text())
        self.assertGreater(len(metadata["segments"]), 4)
        self.assertEqual(metadata["format"], "wayline-partial-v3")
        self.assertTrue((work / "data.bin").is_file())
        retained = sum(checkpoint["size"] for checkpoint in metadata["checkpoints"])
        self.events.clear()
        self.download("/uneven", DownloadOptions(connections=2))
        self.assertEqual(self.events[0][0], retained)
        self.assertEqual([done for done, _ in self.events], sorted(done for done, _ in self.events))
        self.assert_payload(data)

    def test_uncheckpointed_tails_and_orphan_ranges_are_discarded(self):
        self.pause()
        work = self.target.with_name(".file.bin.wayline-part")
        metadata = json.loads((work / "state.json").read_text())
        retained = sum(checkpoint["size"] for checkpoint in metadata["checkpoints"])
        with (work / "part-00.bin").open("ab") as stream:
            stream.write(b"uncheckpointed response bytes")
        (work / "part-99.bin").write_bytes(b"uncheckpointed donated tail")
        self.events.clear()
        self.download()
        self.assertEqual(self.events[0][0], retained)
        self.assert_payload()

    def test_range_workers_reuse_openers_when_claiming_additional_parts(self):
        import transfer

        data = random.Random(19).randbytes(8 * 1024 * 1024)
        self.server.fixture.update(data=data, donated=threading.Event())
        with (patch("transfer._opener", wraps=transfer._opener) as build,
              patch("urllib.request.getproxies", return_value={})):
            self.download("/uneven")
        segment_builds = [call for call in build.call_args_list if call.kwargs.get("segment")]
        ranges = [request for request in self.server.fixture["requests"]
                  if request[1] and request[1] != "bytes=0-0"]
        self.assertGreater(len(ranges), 4)
        self.assertLessEqual(len(segment_builds), 4)
        self.assert_payload(data)

    def test_periodic_checkpoints_are_written_while_ranges_are_active(self):
        stop = threading.Event()
        observed = []
        work = self.target.with_name(".file.bin.wayline-part")
        def progress(done, total):
            metadata = json.loads((work / "state.json").read_text())
            retained = sum(checkpoint["size"] for checkpoint in metadata["checkpoints"])
            if retained:
                observed.append(retained)
                stop.set()
        with patch("transfer._CHECKPOINT_SECONDS", 0):
            with self.assertRaises(DownloadPaused):
                self.download(stop=stop, callback=progress)
        self.assertTrue(observed)
        self.download()
        self.assert_payload()

    def test_legacy_checkpoints_migrate_and_overlaps_restart(self):
        self.pause()
        work = self.target.with_name(".file.bin.wayline-part")
        path = work / "state.json"
        metadata = json.loads(path.read_text())
        retained = sum(checkpoint["size"] for checkpoint in metadata["checkpoints"])
        metadata["format"] = "wayline-partial-v1"
        path.write_text(json.dumps(metadata))
        self.events.clear()
        self.download()
        self.assertEqual(self.events[0][0], retained)
        self.assert_payload()
        self.target.unlink()
        self.pause()
        metadata = json.loads(path.read_text())
        metadata["segments"][1][0] = 0
        path.write_text(json.dumps(metadata))
        self.events.clear()
        self.download()
        self.assertEqual(self.events[0][0], 0)
        self.assert_payload()

    def test_changed_remote_restarts_partials(self):
        self.pause()
        self.server.fixture["data"] = CHANGED
        self.server.fixture["etag"] = '"v2"'
        self.events.clear()
        self.download()
        self.assertEqual(self.events[0][0], 0)
        self.assert_payload(CHANGED)

    def test_modified_partial_is_discarded(self):
        self.pause()
        work = self.target.with_name("." + self.target.name + ".wayline-part")
        metadata = json.loads((work / "state.json").read_text())
        data_file = work / "data.bin"
        content = bytearray(data_file.read_bytes())
        for (start, _end), cp in zip(metadata["segments"], metadata["checkpoints"]):
            if cp["size"]:
                content[start] ^= 255
        data_file.write_bytes(content)
        self.events.clear()
        self.download()
        self.assertEqual(self.events[0][0], 0)
        self.assert_payload()

    def test_server_ignores_range(self):
        self.download("/single")
        self.assert_payload()

    def test_server_stops_honoring_range(self):
        self.download("/flaky-range")
        self.assert_payload()
        self.assertTrue(any(r[1] is None for r in self.server.fixture["requests"]))

    def test_bad_content_range_falls_back(self):
        self.download("/bad-range")
        self.assert_payload()

    def test_missing_range_validator_falls_back_to_complete_stream(self):
        self.download("/validator-lost")
        self.assert_payload()
        self.assertTrue(any(request[1] is None for request in self.server.fixture["requests"]))

    def test_mid_transfer_identity_change_recovers(self):
        self.download("/change-midway")
        self.assert_payload(CHANGED)

    def test_truncated_range_resumes(self):
        self.download("/truncate")
        self.assert_payload()
        self.assertTrue(self.server.fixture["truncated"])

    def test_transient_probe_retries(self):
        self.download("/retry")
        self.assert_payload()

    def test_unknown_length(self):
        self.download("/unknown")
        self.assert_payload()
        self.assertEqual(self.events[0][1], None)
        self.assertEqual(self.events[-1], (len(PAYLOAD), len(PAYLOAD)))

    def test_browser_stream_without_length_is_checked_at_completion(self):
        self.download("/unknown", DownloadOptions(expected_bytes=len(PAYLOAD), direct_source=True))
        self.assert_payload()

    def test_browser_size_is_checked_before_publication(self):
        for path in ("/range", "/unknown"):
            with self.subTest(path=path):
                with self.assertRaisesRegex(ValueError, "differs from the browser download"):
                    self.download(path, DownloadOptions(expected_bytes=len(PAYLOAD) - 1, direct_source=True))
                self.assertFalse(self.target.exists())
                self.assertFalse(self.target.with_name(".file.bin.wayline-part").exists())
        self.download(options=DownloadOptions(expected_bytes=len(PAYLOAD)))
        self.assert_payload()

    def test_no_validator_uses_safe_ranges_for_large_files(self):
        self.download("/no-validator")
        self.assert_payload()
        ranges = [r[1] for r in self.server.fixture["requests"] if r[1] and r[1] != "bytes=0-0"]
        self.assertGreaterEqual(len(ranges), 1)

    def test_gzip_decompression_single_probe_reuse_and_cross_origin_cookie_strip(self):
        # Gzipped .srt subtitle uses single-request 200 GET without double request and decompresses cleanly
        self.download("/gzip-srt")
        self.assertEqual(self.target.read_bytes(), b"1\n00:00:00,000 --> 00:00:02,000\nSubtitles v2\n")
        self.assertEqual(len([r for r in self.server.fixture["requests"] if r[0] == "/gzip-srt"]), 1)
        self.target.unlink()

        # Cookies and Referer are sent to origin and stripped across origins on redirect
        self.server.fixture["requests"].clear()
        self.server.fixture["redirect"] = f"http://localhost:{self.server.server_port}/range"
        self.download("/redirect", DownloadOptions(referer="https://origin.example/page", cookies="sid=secret"))
        self.assert_payload()
        first_hop = next(r for r in self.server.fixture["requests"] if r[0] == "/redirect")
        second_hop = next(r for r in self.server.fixture["requests"] if r[0] == "/range")
        self.assertEqual((first_hop[4], first_hop[5]), ("sid=secret", "https://origin.example/page"))
        self.assertIsNone(second_hop[4])
        self.assertTrue(all(request[5] is None for request in self.server.fixture["requests"]
                            if request[0] == "/range"))

        # Bounded decompression rejects gzip bombs exceeding _MAX_DECOMPRESSED
        self.target.unlink(missing_ok=True)
        with patch("transfer._MAX_DECOMPRESSED", 4096):
            with self.assertRaisesRegex(ValueError, "maximum decompressed size"):
                self.download("/gzip-bomb", DownloadOptions(retries=0))
        self.assertFalse(self.target.exists())

    def test_bandwidth_pool_dynamic_burst_supports_high_speed_preset(self):
        pool = BandwidthPool()
        pool.set_limit(25 * 1024)
        self.assertEqual(pool.rate, 25 * 1024 * 1024)
        # First take of >64 KiB (up to 4 MiB burst) is granted dynamically once tokens accumulate
        pool.updated = time.monotonic() - 0.5
        started = time.monotonic()
        pool.take(512 * 1024, threading.Event())
        self.assertLess(time.monotonic() - started, 0.25)

    def test_empty_file(self):
        self.download("/empty")
        self.assert_payload(b"")

    def test_existing_destination_is_not_overwritten(self):
        self.target.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            self.download()
        self.assertEqual(self.target.read_bytes(), b"keep")

    def test_destination_created_during_transfer_is_not_overwritten(self):
        def callback(done, total):
            if done == total:
                self.target.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            self.download(callback=callback)
        self.assertEqual(self.target.read_bytes(), b"keep")

    def test_before_publish_sees_complete_file_and_can_block_publication(self):
        inspected = []
        def inspect(path):
            inspected.append(path.read_bytes())
            self.assertFalse(self.target.exists())
            raise ValueError("File blocked by scanner")
        with self.assertRaisesRegex(ValueError, "blocked by scanner"):
            self.download(options=DownloadOptions(before_publish=inspect))
        self.assertEqual(inspected, [PAYLOAD])
        self.assertFalse(self.target.exists())
        self.download(options=DownloadOptions(before_publish=lambda path: inspected.append(path.read_bytes())))
        self.assertEqual(inspected, [PAYLOAD, PAYLOAD])
        self.assert_payload()

    def test_pause_after_before_publish_retains_partials(self):
        stop = threading.Event()
        with self.assertRaises(DownloadPaused):
            self.download(options=DownloadOptions(before_publish=lambda path: stop.set()), stop=stop)
        self.assertFalse(self.target.exists())
        self.download()
        self.assert_payload()

    def test_shared_bandwidth_limit(self):
        self.server.fixture["data"] = PAYLOAD[:1024 * 1024]
        started = time.monotonic()
        self.download(options=DownloadOptions(limit_kib=2048))
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.47)
        self.assertLess(elapsed, 5)
        self.assert_payload(PAYLOAD[:1024 * 1024])
        self.assertEqual(len(self.server.fixture["requests"]), 5)

    def test_persisted_quota_pause_and_automatic_resume(self):
        payload = PAYLOAD[:128 * 1024]
        self.server.fixture["data"] = payload
        for path in ("/range", "/single", "/unknown"):
            with self.subTest(path=path):
                self.target = Path(self.temp.name) / (path[1:] + ".bin")
                ledger = self.target.with_suffix(".quota.json")
                quota = RollingQuota(ledger)
                quota.configure(64 * 1024, 0.2)
                stop = threading.Event()
                def progress(done, total):
                    if done >= 64 * 1024:
                        stop.set()
                with self.assertRaises(DownloadPaused):
                    self.download(path, DownloadOptions(connections=1, shared_bandwidth=BandwidthPool(quota)),
                                  stop, progress)
                self.assertFalse(self.target.exists())
                # Simulate reopening immediately after the final persisted charge,
                # independently of the time Windows takes to stop the worker.
                instant = json.loads(ledger.read_text())["updated"]
                with patch.object(RollingQuota, "_now", return_value=instant) as clock:
                    restored = RollingQuota(ledger)
                    self.assertGreater(restored.snapshot()["used_bytes"], 0)
                    retry_after = restored.snapshot()["retry_after"]
                    started = time.monotonic()
                    clock.side_effect = lambda: instant + (time.monotonic() - started)
                    self.download(path, DownloadOptions(connections=1, shared_bandwidth=BandwidthPool(restored)))
                # Ranged partials reuse their first chunk. Ordinary/unknown-size
                # endpoints restart and correctly charge their repeated bytes.
                minimum = retry_after + (0 if path == "/range" else 0.2)
                self.assertGreaterEqual(time.monotonic() - started, max(0, minimum - 0.04))
                self.assert_payload(payload)

    def test_parallel_range_workers_share_one_quota(self):
        self.server.fixture["data"] = PAYLOAD[:1024 * 1024]
        quota = RollingQuota(Path(self.temp.name) / "quota.json")
        quota.configure(512 * 1024, 0.15)
        observed = []
        def progress(done, total):
            observed.append(quota.snapshot()["used_bytes"])
        started = time.monotonic()
        self.download(options=DownloadOptions(shared_bandwidth=BandwidthPool(quota)), callback=progress)
        self.assertGreaterEqual(time.monotonic() - started, 0.12)
        self.assertTrue(all(0 <= used <= 512 * 1024 for used in observed))
        self.assert_payload(PAYLOAD[:1024 * 1024])

    def test_http_and_hls_share_quota_including_playlist_bytes(self):
        from hls import run_hls
        self.server.fixture["data"] = PAYLOAD[:4096]
        quota = RollingQuota(Path(self.temp.name) / "quota.json")
        quota.configure(4096, 0.5)
        options = DownloadOptions(shared_bandwidth=BandwidthPool(quota))
        self.download(options=options)
        segment = (bytes((0x47, 0x01, 0x20, 0x10)) + bytes(184)) * 3
        playlist = b"#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\nsegment.ts\n#EXT-X-ENDLIST\n"
        self.server.fixture["routes"] = {"/video.m3u8": playlist, "/segment.ts": segment}
        target = Path(self.temp.name) / "video.ts"
        retry_after = quota.snapshot()["retry_after"]
        started = time.monotonic()
        run_hls(self.base + "/video.m3u8", target, options, threading.Event(), lambda a, b: None)
        self.assertGreaterEqual(time.monotonic() - started, max(0, retry_after - 0.03))
        self.assertEqual(target.read_bytes(), segment)
        self.assertEqual(quota.snapshot()["used_bytes"], len(playlist) + len(segment))

    def test_http_auth_and_no_credentials_in_metadata(self):
        stop = threading.Event()
        options = DownloadOptions(username="user", password="secret", limit_kib=1024)
        def callback(done, total):
            if done >= 128 * 1024:
                stop.set()
        with self.assertRaises(DownloadPaused):
            self.download("/auth", options, stop, callback)
        work = self.target.with_name("." + self.target.name + ".wayline-part")
        metadata = (work / "state.json").read_text()
        self.assertNotIn("secret", metadata)
        self.assertNotIn("user", metadata)
        self.download("/auth", DownloadOptions(username="user", password="secret"))
        self.assert_payload()
        self.assertTrue(any(r[2] for r in self.server.fixture["requests"] if r[0] == "/auth"))

    def test_changed_credentials_discard_old_authenticated_prefixes(self):
        stop = threading.Event()
        options = DownloadOptions(username="first", password="secret", limit_kib=1024)
        with self.assertRaises(DownloadPaused):
            self.download(options=options, stop=stop,
                          callback=lambda done, total: stop.set() if done >= 128 * 1024 else None)
        self.server.fixture["data"] = CHANGED
        self.events.clear()
        self.download(options=DownloadOptions(username="second", password="other"))
        self.assertEqual(self.events[0][0], 0)
        self.assert_payload(CHANGED)

    def test_cross_origin_redirect_strips_authorization(self):
        second = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        second.fixture = {"lock": threading.Lock(), "requests": [], "etag": '"v1"', "data": PAYLOAD}
        thread = threading.Thread(target=second.serve_forever, daemon=True)
        thread.start()
        try:
            self.server.fixture["redirect"] = f"http://127.0.0.1:{second.server_port}/range"
            self.download("/redirect", DownloadOptions(username="user", password="secret"))
            self.assert_payload()
            self.assertTrue(second.fixture["requests"])
            self.assertTrue(all(r[2] is None for r in second.fixture["requests"]))
        finally:
            second.shutdown()
            second.server_close()
            thread.join()

    def test_cross_origin_single_retry_keeps_credentials_on_original_origin(self):
        self.server.fixture["redirect"] = f"http://localhost:{self.server.server_port}/single-truncated"
        self.download("/redirect", DownloadOptions(username="user", password="secret", cookies="sid=secret",
                                                    referer="https://origin.example/page"))
        self.assert_payload()
        requests = self.server.fixture["requests"]
        origin = [request for request in requests if request[0] == "/redirect"]
        redirected = [request for request in requests if request[0] == "/single-truncated"]
        self.assertTrue(origin[0][2])
        self.assertEqual(origin[0][4], "sid=secret")
        self.assertEqual(origin[0][5], "https://origin.example/page")
        self.assertEqual(len(redirected), 2)
        self.assertTrue(all(request[2] is None and request[4] is None and request[5] is None
                            for request in redirected))

    def test_compressed_stream_requires_complete_footer(self):
        for encoding, encoded in (("gzip", gzip.compress(PAYLOAD)),
                                  ("deflate", zlib.compress(PAYLOAD))):
            with self.subTest(encoding=encoding):
                self.server.fixture["compressed_encoding"] = encoding
                self.server.fixture["compressed_body"] = encoded[:-1]
                with self.assertRaisesRegex(EOFError, "compressed.*before.*complete"):
                    self.download("/compressed", DownloadOptions(retries=0))
                self.assertFalse(self.target.exists())
                self.server.fixture["compressed_body"] = encoded
                self.download("/compressed", DownloadOptions(retries=0))
                self.assert_payload()
                self.target.unlink()

    def test_insecure_auth_is_rejected_before_network(self):
        with self.assertRaisesRegex(ValueError, "requires HTTPS"):
            run_download("http://example.invalid/file", self.target, DownloadOptions(username="u"),
                         threading.Event(), lambda a, b: None)

    def test_discard_partial(self):
        self.pause()
        discard_partial(self.target)
        self.assertFalse(self.target.with_name("." + self.target.name + ".wayline-part").exists())

    def test_discard_refuses_unrecognized_content(self):
        work = self.target.with_name("." + self.target.name + ".wayline-part")
        work.mkdir()
        (work / "important.txt").write_text("keep")
        with self.assertRaises(ValueError):
            discard_partial(self.target)
        self.assertTrue((work / "important.txt").exists())

    def ftp_server(self):
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), FTPFixture)
        server.daemon_threads = True
        server.fixture = {"lock": threading.Lock(), "commands": [], "data": PAYLOAD,
                          "modified": "20261126120000"}
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def cleanup():
            server.shutdown()
            server.server_close()
            thread.join()
        self.addCleanup(cleanup)
        return server, f"ftp://127.0.0.1:{server.server_address[1]}/file.bin"

    def ftp_pause(self, url):
        stop = threading.Event()
        def callback(done, total):
            if done >= 128 * 1024:
                stop.set()
        with self.assertRaises(DownloadPaused):
            run_download(url, self.target, DownloadOptions(limit_kib=1024), stop, callback)

    def test_passive_anonymous_ftp(self):
        server, url = self.ftp_server()
        run_download(url, self.target, DownloadOptions(), threading.Event(), lambda a, b: None)
        self.assert_payload()
        self.assertTrue(any(command == "PASV" for command, argument in server.fixture["commands"]))
        self.assertTrue(any((command, argument) == ("USER", "anonymous")
                            for command, argument in server.fixture["commands"]))

    def test_authenticated_passive_ftp_and_safe_resume(self):
        server, url = self.ftp_server()
        server.fixture["password"] = "ftp-secret"
        stop = threading.Event()
        options = DownloadOptions(username="download-user", password="ftp-secret", limit_kib=1024)
        with self.assertRaises(DownloadPaused):
            run_download(url, self.target, options, stop,
                         lambda done, total: stop.set() if done >= 128 * 1024 else None)
        work = self.target.with_name(".file.bin.wayline-part")
        metadata = (work / "state.json").read_text()
        self.assertNotIn("download-user", metadata)
        self.assertNotIn("ftp-secret", metadata)
        run_download(url, self.target, DownloadOptions(username="download-user", password="ftp-secret"),
                     threading.Event(), lambda done, total: None)
        self.assert_payload()
        self.assertIn(("USER", "download-user"), server.fixture["commands"])
        self.assertIn(("PASS", "ftp-secret"), server.fixture["commands"])
        self.assertTrue(any(command == "REST" and int(argument) > 0
                            for command, argument in server.fixture["commands"]))

    def test_ftp_login_failure_keeps_destination_unpublished(self):
        server, url = self.ftp_server()
        server.fixture["password"] = "ftp-secret"
        with self.assertRaisesRegex(Exception, "530"):
            run_download(url, self.target, DownloadOptions(username="download-user", password="wrong"),
                         threading.Event(), lambda done, total: None)
        self.assertFalse(self.target.exists())

    def test_ftp_uses_shared_rolling_quota(self):
        server, url = self.ftp_server()
        server.fixture["data"] = PAYLOAD[:128 * 1024]
        quota = RollingQuota(Path(self.temp.name) / "quota.json")
        quota.configure(64 * 1024, 0.15)
        started = time.monotonic()
        run_download(url, self.target, DownloadOptions(shared_bandwidth=BandwidthPool(quota)),
                     threading.Event(), lambda a, b: None)
        self.assertGreaterEqual(time.monotonic() - started, 0.12)
        self.assert_payload(PAYLOAD[:128 * 1024])

    def test_ftp_pause_and_rest_resume(self):
        server, url = self.ftp_server()
        self.ftp_pause(url)
        run_download(url, self.target, DownloadOptions(), threading.Event(), lambda a, b: None)
        self.assert_payload()
        self.assertTrue(any(command == "REST" and int(argument) > 0
                            for command, argument in server.fixture["commands"]))

    def test_ftp_rest_rejected_restarts(self):
        server, url = self.ftp_server()
        self.ftp_pause(url)
        server.fixture["reject_rest"] = True
        run_download(url, self.target, DownloadOptions(), threading.Event(), lambda a, b: None)
        self.assert_payload()
        self.assertTrue(any(command == "REST" for command, argument in server.fixture["commands"]))

    def test_ftp_changed_file_discards_partial(self):
        server, url = self.ftp_server()
        self.ftp_pause(url)
        server.fixture["data"] = CHANGED
        server.fixture["modified"] = "20261126120100"
        events = []
        run_download(url, self.target, DownloadOptions(), threading.Event(), lambda a, b: events.append((a, b)))
        self.assert_payload(CHANGED)
        self.assertEqual(events[0][0], 0)


class RollingQuotaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix=".quota-test-", dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "quota.json"

    def test_large_chunk_spans_rolling_windows_and_persists(self):
        quota = RollingQuota(self.path)
        started = now = time.time()
        def advance(delay, *_):
            nonlocal now
            now += delay
        with patch.object(RollingQuota, "_now", side_effect=lambda: now), patch("transfer._wait", side_effect=advance):
            quota.configure(10, 0.08)
            quota.take(21, threading.Event())
            self.assertGreaterEqual(now - started, 0.15)
            restored = RollingQuota(self.path).snapshot()
        self.assertEqual(restored["limit_bytes"], 10)
        self.assertEqual(restored["used_bytes"], 1)
        self.assertEqual(restored["remaining_bytes"], 9)

    def test_concurrent_consumers_never_exceed_allowance(self):
        quota = RollingQuota(self.path)
        quota.configure(10, 0.1)
        barrier = threading.Barrier(4)
        observed, errors = [], []
        def consume():
            try:
                barrier.wait()
                quota.take(5, threading.Event())
                observed.append(quota.snapshot()["used_bytes"])
            except Exception as error:
                errors.append(error)
        threads = [threading.Thread(target=consume) for _ in range(4)]
        started = time.monotonic()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(3)
            self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(observed), 4)
        self.assertTrue(all(0 <= amount <= 10 for amount in observed))
        self.assertGreaterEqual(time.monotonic() - started, 0.08)

    def test_waiting_can_pause_and_disabled_quota_releases_waiters(self):
        quota = RollingQuota(self.path)
        quota.configure(1, 10)
        quota.take(1, threading.Event())
        stop = threading.Event()
        timer = threading.Timer(0.03, stop.set)
        timer.start()
        with self.assertRaises(DownloadPaused):
            quota.take(1, stop)
        timer.join()
        completed = threading.Event()
        def consume():
            quota.take(1, threading.Event())
            completed.set()
        thread = threading.Thread(target=consume)
        thread.start()
        self.assertFalse(completed.wait(0.03))
        quota.configure(0, 10)
        self.assertTrue(completed.wait(1))
        thread.join()
        self.assertIsNone(quota.snapshot()["remaining_bytes"])

    def test_limit_edits_keep_usage_and_backward_clock_does_not_refill(self):
        quota = RollingQuota(self.path)
        quota.configure(10, 60)
        quota.take(7, threading.Event())
        quota.configure(20, 60)
        with patch("transfer.time.time", return_value=1):
            restored = RollingQuota(self.path).snapshot()
        self.assertEqual(restored["used_bytes"], 7)
        self.assertEqual(restored["remaining_bytes"], 13)

    def test_corrupt_or_unwritable_ledger_fails_closed(self):
        self.path.write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "could not be read safely"):
            RollingQuota(self.path)
        self.path.unlink()
        quota = RollingQuota(self.path)
        quota.configure(10, 60)
        with patch("transfer.os.replace", side_effect=OSError("denied")):
            with self.assertRaisesRegex(ValueError, "could not be saved safely"):
                quota.take(1, threading.Event())


class UpgradeFeatureTests(unittest.TestCase):
    def test_auto_rename_on_collision_publishes_numbered_copy_without_losing_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "report.bin"

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    if self.headers.get("Range") == "bytes=0-0":
                        self.send_response(206)
                        self.send_header("Content-Range", "bytes 0-0/12")
                        self.send_header("Content-Length", "1")
                        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''my%20report.bin")
                        self.send_header("ETag", '"v1"')
                        self.end_headers()
                        self.wfile.write(b"h")
                        return
                    # Create a colliding file right before download finishes
                    target.write_bytes(b"existing")
                    self.send_response(200)
                    self.send_header("Content-Length", "12")
                    self.send_header("Content-Disposition", "attachment; filename*=UTF-8''my%20report.bin")
                    self.end_headers()
                    self.wfile.write(b"hello-world!")

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{srv.server_port}/report.bin"
                with patch("urllib.request.getproxies", return_value={}):
                    meta = probe_url_metadata(url, DownloadOptions())
                    self.assertEqual(meta["filename"], "my report.bin")
                    self.assertEqual(meta["total"], 12)
                    self.assertTrue(meta["resumable"])
                    published = run_download(
                        url, target,
                        DownloadOptions(connections=1, retries=0, auto_rename_on_collision=True),
                        threading.Event(), lambda *_: None,
                    )
                self.assertEqual(published.name, "report (2).bin")
                self.assertEqual(target.read_bytes(), b"existing")
                self.assertEqual(published.read_bytes(), b"hello-world!")
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2)

    def test_disk_space_check_retry_after_and_content_disposition_parser(self):
        from collections import namedtuple
        import urllib.error

        Usage = namedtuple("usage", "total used free")
        with tempfile.TemporaryDirectory() as tmp:
            with patch("transfer.shutil.disk_usage", return_value=Usage(1000, 900, 100)):
                _check_disk_space(Path(tmp), 100)
                with self.assertRaisesRegex(ValueError, "Not enough free disk space"):
                    _check_disk_space(Path(tmp), 500)

        self.assertEqual(parse_content_disposition_filename('attachment; filename="setup (1).exe"'), "setup (1).exe")
        self.assertEqual(parse_content_disposition_filename("attachment; filename*=UTF-8''caf%C3%A9.zip"), "café.zip")
        self.assertEqual(parse_content_disposition_filename("inline"), "")

        err = urllib.error.HTTPError("https://example.com/a", 429, "Too Many Requests", {"Retry-After": "12"}, None)
        with patch("transfer._wait") as wait_mock:
            _retry_delay(0, threading.Event(), error=err)
        wait_mock.assert_called_once()
        self.assertEqual(wait_mock.call_args.args[0], 12.0)


if __name__ == "__main__":
    unittest.main()
