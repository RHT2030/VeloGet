"""Benign local fixtures for browser handoff security and bounded discovery."""

from __future__ import annotations

import gzip
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
from unittest.mock import patch
from urllib.request import Request

from bridge import BrowserBridge, _SafeRedirects, verify_direct_download
from sources import discover

CHROMIUM_ORIGIN = "chrome-extension://" + "a" * 32
FIREFOX_ORIGIN = "moz-extension://e4e6aef1-0194-4ecb-89bd-6e3bece8dd09"


class ProbeRedirectTests(unittest.TestCase):
    def test_redirect_keeps_context_only_on_the_same_origin(self):
        request = Request("https://files.example/archive.zip", headers={
            "Cookie": "session=test", "Authorization": "Bearer test",
            "Referer": "https://files.example/private?access=test",
        })
        handler = _SafeRedirects()
        for target, same_origin in [
            ("https://files.example/next.zip", True),
            ("https://cdn.example/next.zip", False),
            ("http://files.example/next.zip", False),
            ("https://files.example:8443/next.zip", False),
        ]:
            with self.subTest(target=target):
                redirected = handler.redirect_request(request, None, 302, "Found", {}, target)
                for name in ("Cookie", "Authorization", "Referer"):
                    self.assertEqual(redirected.get_header(name),
                                     request.get_header(name) if same_origin else None)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.received = []
        self.queued = []
        self.abandoned = []
        self.activated = []
        self.bridge = BrowserBridge("local-test-token", self.received.append, port=0,
                                    on_magnet=self.received.append,
                                    on_takeover=lambda *args: self.queued.append(args),
                                    on_abandon=self.abandoned.append,
                                    verify_takeover=lambda _url, expected: expected == 100,
                                    on_activate=self.activated.append)
        self.port = self.bridge.start()

    def tearDown(self):
        self.bridge.close()

    def request(self, payload=None, *, headers=None, method="POST", path="/v1/urls", raw=None):
        values = {"Content-Type": "application/json", "X-Wayline-Token": "local-test-token"}
        values.update(headers or {})
        body = raw if raw is not None else json.dumps(payload or {"urls": ["https://example.com/file.zip"]})
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(method, path, body=body, headers=values)
            response = connection.getresponse()
            return response.status, response.getheaders(), response.read()
        finally:
            connection.close()

    def test_magnet_is_separate_authenticated_review_only(self):
        url = "magnet:?xt=urn:btih:" + "a" * 40
        for bad in ("file:///C:/a.torrent", "magnet:?xt=bad", url + "\r\n", None):
            self.assertEqual(self.request({"magnet": bad}, path="/v1/magnet")[0], 400)
        self.assertNotEqual(self.request({"magnet": url}, path="/v1/magnet",
                                         headers={"X-Wayline-Token": "wrong"})[0], 200)
        self.assertFalse(self.received)
        self.assertEqual(self.request({"magnet": url}, path="/v1/magnet")[0], 200)
        self.assertEqual(self.received, [url])
        self.assertFalse(self.queued)

    def test_drive_requires_token_and_owning_extension_origin(self):
        arrivals = []
        self.bridge._drive.callback = lambda *args: arrivals.append(args)
        def send(data, origin=CHROMIUM_ORIGIN, **headers):
            return self.request(data, path='/v1/drive', headers={'Origin': origin, **headers})
        request = dict(op='open', url='https://drive.usercontent.google.com/download?id=Sample',
                       filename='sample.pdf', bytes=3)
        self.assertEqual(send(request, **{'X-Wayline-Token': 'incorrect'})[0], 401)
        self.assertEqual(send(request, 'https://example.invalid')[0], 403)
        self.assertFalse(arrivals)
        status, _, data = send(request)
        self.assertEqual(status, 200)
        receipt = json.loads(data)['receipt']
        abort = dict(op='abort', receipt=receipt)
        self.assertEqual(send(abort, FIREFOX_ORIGIN)[0], 404)
        self.assertEqual(arrivals[0][2].state, 'pending')
        self.assertEqual(send(abort)[0], 200)
        self.assertEqual(arrivals[0][2].state, 'stopped')

    def test_extension_handoff_deduplicates_and_removes_fragment(self):
        for origin in (CHROMIUM_ORIGIN, FIREFOX_ORIGIN):
            with self.subTest(origin=origin):
                self.received.clear()
                status, headers, _ = self.request(
                    {"urls": ["https://example.com/file.zip#part", "https://example.com/file.zip"]},
                    headers={"Origin": origin},
                )
                self.assertEqual(status, 200)
                self.assertEqual(self.received, ["https://example.com/file.zip"])
                self.assertIn(("Access-Control-Allow-Origin", origin), headers)
        self.assertEqual(self.bridge.start(), self.port)

    def test_page_origins_and_rebinding_are_rejected_even_with_token(self):
        for headers in [
            {"Origin": "https://untrusted.example"},
            {"Origin": "null"},
            {"Origin": "moz-extension://wayline-downloads@wayline.local"},
            {"Origin": FIREFOX_ORIGIN + "/popup.html"},
            {"Origin": "chrome-extension://" + "q" * 32},
            {"Host": f"untrusted.example:{self.port}"},
            {"Sec-Fetch-Site": "cross-site"},
        ]:
            with self.subTest(headers=headers):
                status, response_headers, _ = self.request(headers=headers)
                self.assertEqual(status, 403)
                self.assertNotIn("Access-Control-Allow-Origin", dict(response_headers))
        self.assertEqual(self.received, [])

    def test_token_and_json_required(self):
        self.assertEqual(self.request(headers={"X-Wayline-Token": "wrong"})[0], 401)
        self.assertEqual(self.request(headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request(raw="{broken")[0], 400)
        self.assertEqual(self.request(method="GET")[0], 405)
        self.assertEqual(self.received, [])

    def test_url_batch_is_validated_before_any_callback(self):
        for value in ["javascript:alert(1)", "file:///C:/secret", "https://u:p@example.com/a", "https://example.com:0/a", "https://example.com/a\r\nb"]:
            with self.subTest(value=value):
                self.assertEqual(self.request({"urls": ["https://example.com/good", value]})[0], 400)
        self.assertEqual(self.request({"urls": ["https://example.com/a"] * 101})[0], 400)
        self.assertEqual(self.request(raw=" " * 65537)[0], 413)
        self.assertEqual(self.received, [])

    def test_preflight_only_allows_extension_origin(self):
        headers = {
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-wayline-token",
        }
        for origin in (CHROMIUM_ORIGIN, FIREFOX_ORIGIN):
            with self.subTest(origin=origin):
                headers["Origin"] = origin
                status, response_headers, _ = self.request(method="OPTIONS", headers=headers)
                self.assertEqual(status, 204)
                self.assertIn(("Access-Control-Allow-Origin", origin), response_headers)
        headers["Origin"] = "https://ordinary.example"
        self.assertEqual(self.request(method="OPTIONS", headers=headers)[0], 403)

    def takeover(self, op, **payload):
        status, _, body = self.request({"op": op, **payload}, path="/v1/takeover",
                                       headers={"Origin": CHROMIUM_ORIGIN})
        return status, json.loads(body)

    def prepare(self, **overrides):
        payload = {"url": "https://example.com/file.zip", "filename": "file.zip", "bytes": 100}
        payload.update(overrides)
        return self.takeover("prepare", **payload)

    def test_drive_files_require_verification_and_confirmation_on_both_browsers(self):
        for mode in (None, 'exclusive'):
            for url in ('https://drive.usercontent.google.com/download?id=abc&export=download',
                        'https://drive.google.com/uc?export=download&id=abc',
                        'https://doc-12-ac.googleusercontent.com/docs/securesc/file'):
                with self.subTest(mode=mode, url=url):
                    self.assertEqual(self.prepare(url=url, mode=mode, bytes=99)[0], 409)
                    status, result = self.prepare(url=url, mode=mode)
                    self.assertEqual(status, 200)
                    self.assertTrue(result['confirm'])
        _, foreign = self.prepare(url='https://drive.google.com.example.org/uc?id=abc')
        self.assertNotIn('confirm', foreign)

    def test_strict_handoff_requires_valid_file_and_desktop_confirmation(self):
        self.assertEqual(self.prepare(strict="yes")[0], 400)
        self.assertEqual(self.prepare(strict=True, bytes=99)[0], 409)
        status, data = self.prepare(strict=True, confirm=False, mode="exclusive")
        self.assertEqual(status, 200)
        self.assertTrue(data["confirm"])
        self.takeover("commit", receipt=data["receipt"])
        self.assertEqual(self.queued[0][-2:], (True, True))

    def test_blocked_transfer_only_notifies_paired_desktop_and_never_queues(self):
        signals = []
        self.bridge._on_blocked = lambda: signals.append(True)
        status, _, _ = self.request({"op": "blocked"}, path="/v1/takeover",
                                    headers={"Origin": CHROMIUM_ORIGIN, "X-Wayline-Token": "bad"})
        self.assertIn(status, (401, 403))
        self.assertEqual(signals, [])
        self.assertEqual(self.takeover("blocked", filename="sample.zip"), (200, {"state":"blocked"}))
        self.assertEqual(signals, [True])
        self.assertEqual(self.queued, [])

    def test_takeover_commit_is_idempotent_and_ack_follows_completion(self):
        status, result = self.prepare()
        self.assertEqual(status, 200)
        receipt = result["receipt"]
        self.assertEqual(self.queued, [])
        for _ in range(2):
            self.assertEqual(self.takeover("commit", receipt=receipt), (200, {"state": "queued"}))
        self.assertEqual(self.queued, [(receipt, "https://example.com/file.zip", "file.zip", 100)])
        self.assertTrue(self.bridge.finish_takeover(receipt, 100))
        self.assertEqual(self.takeover("status", receipt=receipt), (200, {"state": "complete", "bytes": 100}))
        self.assertEqual(self.takeover("ack", receipt=receipt), (200, {"state": "closed"}))
        self.assertEqual(self.takeover("status", receipt=receipt)[0], 404)
        self.assertEqual(self.abandoned, [])

    def test_takeover_size_mismatch_and_abandon(self):
        _, result = self.prepare()
        receipt = result["receipt"]
        self.takeover("commit", receipt=receipt)
        self.assertTrue(self.bridge.finish_takeover(receipt, 99))
        self.assertEqual(self.takeover("status", receipt=receipt), (200, {"state": "failed"}))
        self.takeover("abandon", receipt=receipt)
        _, result = self.prepare()
        receipt = result["receipt"]
        self.takeover("commit", receipt=receipt)
        self.assertEqual(self.takeover("abandon", receipt=receipt), (200, {"state": "closed"}))
        self.assertEqual(self.abandoned, [receipt])
        self.assertFalse(self.bridge.finish_takeover(receipt, 100))

    def test_ping_endpoint_reports_v2_capabilities(self):
        status, _, body = self.request({}, path="/v1/ping", headers={"Origin": CHROMIUM_ORIGIN})
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload, {"ok": True, "version": "3.0.0", "takeover": True})

    def test_takeover_rejects_ineligible_inputs_and_expired_prepare(self):
        for values in ({"filename": "bad.bat"}, {"filename": "page.html"}, {"filename": "app.application"},
                       {"filename": "../file.zip"}, {"bytes": True}, {"bytes": 0}):
            with self.subTest(values=values):
                self.assertEqual(self.prepare(**values)[0], 400)
        status, signed = self.prepare(url="https://example.com/a.zip?signature=abc")
        self.assertEqual(status, 200)
        self.assertIn("receipt", signed)
        status, exe_reply = self.prepare(filename="bad.exe")
        self.assertEqual(status, 200)
        self.assertTrue(exe_reply.get("confirm"))
        status, srt_reply = self.prepare(filename="movie.srt", bytes=None, captureAll=True)
        self.assertEqual(status, 200)
        self.assertIn("receipt", srt_reply)
        with patch("bridge._PREPARE_TIMEOUT", 0):
            _, result = self.prepare()
        self.assertEqual(self.takeover("commit", receipt=result["receipt"])[0], 404)
        self.assertEqual(self.queued, [])

    def test_custom_capture_suffixes_match_compound_data_rules(self):
        for suffix in ("cache", "tar.zst", "asset_v2", "file+data", "chunks-v2"):
            with self.subTest(suffix=suffix):
                status, _ = self.prepare(filename="file." + suffix, customSuffix=suffix)
                self.assertEqual(status, 200)
        for suffix in ("data.sh", "application", "chm", "xll", "html", "ps1",
                       "data..set", "a" * 17):
            with self.subTest(suffix=suffix):
                status, _ = self.prepare(filename="file." + suffix, customSuffix=suffix)
                self.assertEqual(status, 400)
        self.assertEqual(self.queued, [])

    def test_takeover_forwards_referer_user_agent_and_cookies_when_supported(self):
        verified, taken = [], []
        self.bridge.close()
        self.bridge = BrowserBridge(
            "local-test-token", self.received.append, port=0,
            on_takeover=lambda receipt, url, filename, expected, confirm=False, exclusive=False, *,
            referer="", user_agent="", cookies="": taken.append((referer, user_agent, cookies)),
            on_abandon=self.abandoned.append,
            verify_takeover=lambda url, expected, *, referer="", user_agent="", cookies="": (
                verified.append((referer, user_agent, cookies)) or True
            ),
            on_activate=self.activated.append,
        )
        self.port = self.bridge.start()
        status, result = self.prepare(
            filename="ubuntu.iso",
            mode="exclusive",
            referer="https://releases.example.com/download",
            userAgent="CustomBrowser/2.0",
            cookies="session=xyz",
        )
        self.assertEqual(status, 200)
        self.assertTrue(result.get("confirm"))
        self.assertEqual(verified, [("https://releases.example.com/download", "CustomBrowser/2.0", "session=xyz")])
        self.assertEqual(self.takeover("commit", receipt=result["receipt"], mode="exclusive")[0], 200)
        self.assertEqual(taken, [("https://releases.example.com/download", "CustomBrowser/2.0", "session=xyz")])

    def test_exclusive_takeover_stages_and_activates_in_separate_steps(self):
        mode = {"mode": "exclusive"}
        self.assertEqual(self.prepare(bytes=99, **mode)[0], 409)
        status, result = self.prepare(**mode)
        self.assertEqual((status, result["mode"]), (200, "exclusive"))
        receipt = {"receipt": result["receipt"], **mode}
        self.assertEqual(self.takeover("activate", **receipt), (200, {"state": "prepared"}))
        self.assertEqual(self.takeover("commit", **receipt), (200, {"state": "queued"}))
        self.assertEqual(self.takeover("commit", **receipt), (200, {"state": "queued"}))
        self.assertEqual(len(self.queued), 1)
        self.assertEqual(self.queued[0][-2:], (False, True))
        self.assertEqual(self.activated, [])
        self.assertTrue(self.bridge.mark_ready(result["receipt"]))
        with patch("bridge.time.monotonic", return_value=10 ** 12):
            self.assertEqual(self.takeover("status", **receipt), (200, {"state": "ready"}))
            self.assertEqual(self.takeover("activate", **receipt), (200, {"state": "activating"}))
        self.assertEqual(self.activated, [result["receipt"]])
        self.bridge.mark_active(result["receipt"])
        self.assertEqual(self.takeover("activate", **receipt), (200, {"state": "active"}))
        self.assertEqual(self.takeover("abandon", **receipt), (200, {"state": "active"}))
        self.assertEqual(self.activated, [result["receipt"]])

    def test_restored_exclusive_stage_can_be_discarded_without_activating(self):
        receipt = "a" * 32
        self.bridge.restore_takeover(receipt, "https://example.com/file.zip", "file.zip", 100, activated=False)
        options = {"receipt": receipt, "mode": "exclusive"}
        self.assertEqual(self.takeover("status", **options), (200, {"state": "ready"}))
        self.assertEqual(self.takeover("abandon", **options), (200, {"state": "discarding"}))
        self.assertEqual(self.takeover("activate", **options), (200, {"state": "discarding"}))
        self.bridge.finish_discard(receipt)
        self.assertEqual(self.takeover("status", **options), (200, {"state": "missing"}))
        self.assertEqual(self.activated, [])

    def test_pairing_requires_an_open_unused_setup_session(self):
        def pair():
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
            try:
                connection.request("POST", "/v1/pair", body="{}", headers={
                    "Content-Type": "application/json", "Origin": CHROMIUM_ORIGIN,
                    "X-Wayline-Client": "veloget-extension"})
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        self.assertEqual(pair()[0], 403)
        self.bridge.set_pairing_enabled(True)
        self.assertEqual(pair()[0], 200)
        status, data = pair()
        self.assertEqual(status, 403)
        self.assertNotIn("token", data)
        self.bridge.set_pairing_enabled(True)
        self.bridge.set_pairing_enabled(False)
        self.assertEqual(pair()[0], 403)

    def test_pair_endpoint_grants_token_only_to_extension_origins_and_sets_paired(self):
        self.assertFalse(self.bridge.extension_paired)
        for headers in (
            {},
            {"Origin": "https://untrusted.example", "X-Wayline-Client": "veloget-extension"},
            {"Origin": CHROMIUM_ORIGIN},
            {"Origin": CHROMIUM_ORIGIN, "X-Wayline-Client": "wrong-client"},
        ):
            with self.subTest(headers=headers):
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
                try:
                    req_headers = {"Content-Type": "application/json", **headers}
                    connection.request("POST", "/v1/pair", body="{}", headers=req_headers)
                    resp = connection.getresponse()
                    self.assertEqual(resp.status, 403)
                finally:
                    connection.close()
        self.assertFalse(self.bridge.extension_paired)

        for origin in (CHROMIUM_ORIGIN, FIREFOX_ORIGIN):
            with self.subTest(origin=origin):
                self.bridge.set_pairing_enabled(True)
                connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
                try:
                    connection.request(
                        "POST", "/v1/pair", body="{}",
                        headers={"Content-Type": "application/json", "Origin": origin,
                                 "X-Wayline-Client": "veloget-extension"},
                    )
                    resp = connection.getresponse()
                    body = json.loads(resp.read())
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(body, {"ok": True, "token": "local-test-token",
                                            "version": "3.0.0", "port": self.port, "takeover": True})
                finally:
                    connection.close()
        self.assertTrue(self.bridge.extension_paired)

    def test_claim_and_cancel_takeover_prevent_browser_fallback(self):
        _, result = self.prepare()
        receipt = result["receipt"]
        self.takeover("commit", receipt=receipt)
        self.assertTrue(self.bridge.claim_for_prompt(receipt))
        self.assertEqual(self.takeover("status", receipt=receipt), (200, {"state": "claimed"}))
        self.assertEqual(self.takeover("ack", receipt=receipt), (200, {"state": "closed"}))

        _, second = self.prepare(filename="subtitle.srt", bytes=128)
        receipt2 = second["receipt"]
        self.takeover("commit", receipt=receipt2)
        self.assertTrue(self.bridge.cancel_takeover(receipt2))
        self.assertEqual(self.takeover("status", receipt=receipt2), (200, {"state": "cancelled"}))
        self.assertEqual(self.takeover("ack", receipt=receipt2), (200, {"state": "closed"}))
        self.assertEqual(self.abandoned, [])

    def test_claimed_abandon_notifies_desktop_and_claimed_ack_records_cancellation(self):
        acked = []
        self.bridge.close()
        self.bridge = BrowserBridge(
            "local-test-token", self.received.append, port=0,
            on_takeover=lambda *args: self.queued.append(args),
            on_abandon=self.abandoned.append,
            verify_takeover=lambda _url, expected: True,
            on_activate=self.activated.append,
            on_claimed_ack=acked.append,
            status_provider=lambda: {"active": 2, "queued": 1, "speedText": "1.0 MB/s"},
        )
        self.port = self.bridge.start()

        # 1. Abandon while claimed MUST invoke on_abandon so desktop closes its dialog.
        _, prep1 = self.prepare(filename="zoom.exe", mode="exclusive")
        r1 = prep1["receipt"]
        self.takeover("commit", receipt=r1, mode="exclusive")
        self.assertTrue(self.bridge.claim_for_prompt(r1))
        self.assertEqual(self.takeover("abandon", receipt=r1, mode="exclusive"), (200, {"state": "closed"}))
        self.assertEqual(self.abandoned, [r1])
        self.assertEqual(acked, [])

        # 2. Ack while claimed invokes on_claimed_ack and records browser cancellation.
        _, prep2 = self.prepare(filename="drive.zip", mode="exclusive")
        r2 = prep2["receipt"]
        self.takeover("commit", receipt=r2, mode="exclusive")
        self.assertTrue(self.bridge.claim_for_prompt(r2))
        self.assertEqual(self.takeover("ack", receipt=r2, mode="exclusive"), (200, {"state": "closed"}))
        self.assertEqual(acked, [r2])
        self.assertTrue(self.bridge.is_browser_cancelled(r2))
        self.assertTrue(self.bridge.consume_browser_cancelled(r2))
        self.assertFalse(self.bridge.is_browser_cancelled(r2))

        # 3. /v1/status requires valid token + origin and exposes status_provider fields.
        self.assertEqual(self.request({}, path="/v1/status", headers={"X-Wayline-Token": "wrong"})[0], 401)
        st_code, _, st_body = self.request({}, path="/v1/status", headers={"Origin": CHROMIUM_ORIGIN})
        self.assertEqual(st_code, 200)
        self.assertEqual(json.loads(st_body), {"ok": True, "active": 2, "queued": 1, "speedText": "1.0 MB/s"})
        # /v1/ping stays backward-compatible.
        ping_code, _, ping_body = self.request({}, path="/v1/ping", headers={"Origin": CHROMIUM_ORIGIN})
        self.assertEqual(ping_code, 200)
        self.assertEqual(json.loads(ping_body), {"ok": True, "version": "3.0.0", "takeover": True})


class DiscoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.requests = []

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                if self.path == "/ranged":
                    self.send_error(405)
                    return
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/binary")
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "4")
                    self.send_header("Content-Type", "text/html" if self.path == "/html" else "application/zip")
                self.end_headers()

            def do_GET(self):
                cls.requests.append(self.path)
                if self.path == "/ranged-unknown":
                    if self.headers.get("Range") == "bytes=0-0":
                        self.send_response(206)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Range", "bytes 0-0/*")
                        self.send_header("Content-Length", "1")
                        self.end_headers()
                        self.wfile.write(b"x")
                        return
                if self.path == "/ranged-416-fallback":
                    if self.headers.get("Range") == "bytes=0-0":
                        self.send_response(416)
                        self.send_header("Content-Range", "bytes */4")
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"file")
                    return
                if self.path in ("/ranged", "/protected") and self.headers.get("Range") == "bytes=0-0":
                    self.send_response(206)
                    self.send_header("Content-Range", "bytes 0-0/4")
                    self.send_header("Content-Length", "1")
                    self.end_headers()
                    self.wfile.write(b"f")
                    return
                if self.path == "/protected":
                    self.send_error(403)
                    return
                if self.path == "/redirect-file":
                    self.send_response(302)
                    self.send_header("Location", "/binary")
                    self.end_headers()
                    return
                if self.path == "/gzip-srt":
                    raw_srt = gzip.compress(b"1\n00:00:00,000 --> 00:00:01,000\nHello\n")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-subrip")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(raw_srt)))
                    self.end_headers()
                    self.wfile.write(raw_srt)
                    return
                if self.path in ("/binary", "/ranged", "/html"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html" if self.path == "/html" else "application/octet-stream")
                    self.send_header("Content-Disposition", 'attachment; filename="report.bin"')
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"file")
                    return
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/child")
                    self.end_headers()
                    return
                if self.path == "/external-redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://localhost:1/forbidden")
                    self.end_headers()
                    return
                if self.path == "/":
                    body = '''<!doctype html><a href="/one.zip#x">zip</a>
                        <a href="/one.zip">duplicate</a><a href="/child">next page</a>
                        <a href="https://files.example.org/external.pdf">external file</a>
                        <a href="http://localhost:1/not-crawled">external page</a>
                        <video src="/media?id=1"><source src="/clip.mp4"></video>
                        <img src="/cover.png"><a download href="/download?id=2">file</a>
                        <a href="javascript:alert(1)">bad</a><a href="data:text/plain,secret">bad</a>
                        <a href="https://user:pass@example.org/private.zip">bad</a>'''
                elif self.path == "/child":
                    body = '<a href="/two.zip">second archive</a><a href="/grandchild">deeper</a>'
                elif self.path == "/grandchild":
                    body = '<a href="/three.zip">third archive</a>'
                else:
                    self.send_error(404)
                    return
                encoded = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def setUp(self):
        self.requests.clear()

    def test_default_collects_direct_files_media_and_external_candidates(self):
        urls = discover(self.base)
        self.assertIn(self.base + "/one.zip", urls)
        self.assertEqual(urls.count(self.base + "/one.zip"), 1)
        self.assertIn(self.base + "/media?id=1", urls)
        self.assertIn(self.base + "/cover.png", urls)
        self.assertIn(self.base + "/download?id=2", urls)
        self.assertIn("https://files.example.org/external.pdf", urls)
        self.assertFalse(any("private" in url or url.startswith(("javascript:", "data:")) for url in urls))
        self.assertEqual(self.requests, ["/"])

    def test_custom_suffix_depth_and_page_bounds(self):
        self.assertEqual(discover(self.base, "*.zip", depth=1), [self.base + "/one.zip", self.base + "/two.zip"])
        self.assertEqual(self.requests, ["/", "/child"])
        self.requests.clear()
        self.assertEqual(discover(self.base, "zip", depth=3, max_pages=1), [self.base + "/one.zip"])
        self.assertEqual(self.requests, ["/"])
        self.assertEqual(len(discover(self.base, max_results=2)), 2)

    def test_direct_candidate_does_not_fetch_file(self):
        self.assertEqual(discover(self.base + "/big.zip"), [self.base + "/big.zip"])
        self.assertEqual(self.requests, [])

    def test_response_types_and_redirect_boundaries(self):
        self.assertEqual(discover(self.base + "/binary"), [self.base + "/binary"])
        self.assertEqual(discover(self.base + "/redirect", "zip"), [self.base + "/two.zip"])
        with self.assertRaises(ValueError):
            discover(self.base + "/external-redirect")

    def test_exclusive_probe_is_bounded_and_allows_redirects_and_refuses_html(self):
        self.assertTrue(verify_direct_download(self.base + "/binary", 4))
        self.assertFalse(verify_direct_download(self.base + "/binary", 5))
        self.assertFalse(verify_direct_download(self.base + "/html", 4))
        self.assertFalse(verify_direct_download(self.base + "/redirect", 4))
        self.assertTrue(verify_direct_download(self.base + "/redirect-file", 4))
        self.assertTrue(verify_direct_download(self.base + "/ranged", 4))
        self.assertTrue(verify_direct_download(self.base + "/ranged-unknown", None))
        self.assertFalse(verify_direct_download(self.base + "/ranged-unknown", 10))
        self.assertTrue(verify_direct_download(self.base + "/ranged-416-fallback", 4))
        self.assertTrue(verify_direct_download(self.base + "/gzip-srt", None))
        self.assertEqual(self.requests, ["/binary", "/binary", "/html", "/redirect", "/child",
                                         "/redirect-file", "/binary", "/ranged",
                                         "/ranged-unknown", "/ranged-unknown",
                                         "/ranged-416-fallback", "/ranged-416-fallback",
                                         "/gzip-srt"])

    def test_invalid_inputs(self):
        for url in ["file:///etc/passwd", "javascript:alert(1)", "https://user:pass@example.com"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                discover(url)
        with self.assertRaises(ValueError):
            discover(self.base, "zip;../secret")


if __name__ == "__main__":
    unittest.main()
