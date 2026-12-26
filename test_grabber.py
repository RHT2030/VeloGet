import base64
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

from grabber import GrabCancelled, GrabLimits, grab_site, validate_site_url


PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAFgAI/ScLttAAAAABJRU5ErkJggg=='
)


class SiteGrabberTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.requests = []
        self.routes = {}
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                test.requests.append((self.path, self.headers.get('Cookie'), self.headers.get('Authorization')))
                status, headers, data = test.routes.get(self.path, (404, {}, b''))
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server_thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        self.server_thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.origin = f'http://127.0.0.1:{self.server.server_port}'
        self.local_resolution = patch('grabber._is_public_address', side_effect=lambda value: value == '127.0.0.1')

    def route(self, path, content_type, body, **headers):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.routes[path] = (200, {'Content-Type': content_type, **headers}, body)

    def redirect(self, path, target):
        self.routes[path] = (302, {'Location': target}, b'')

    def test_saves_same_origin_readable_pages_and_static_assets(self):
        off_origin = f'http://localhost:{self.server.server_port}'
        self.redirect('/start', '/docs/index')
        self.redirect('/docs/second-alias', '/docs/second')
        self.route('/docs/index', 'text/html', f"""
            <html><head><title>Notes</title><base href="/docs/">
            <meta http-equiv="refresh" content="0;{off_origin}/external">
            <link rel="stylesheet" href="theme.css">
            <link rel="prefetch" href="/prefetch">
            <style>div {{ background: url('image.png'); }}</style>
            </head><body>
            <h1 onmouseover="alert(1)">Visit notes</h1>
            <a href="second-alias#read%20more">Second page</a><a href="second?mode=full">Full page</a>
            <a href="{off_origin}/external" ping="/ping">External</a>
            <a href="javascript:alert(1)">Script link</a>
            <a href="/redirect-out">External redirect</a>
            <img src="image.png" onerror="alert(1)">
            <img src="{off_origin}/external-img"><img src="file:///example.png">
            <script src="/active-script">run()</script><iframe src="/frame"></iframe>
            <form action="/form"><input></form><svg><a href="/svg-link"></a></svg>
            </body></html>
        """, **{'Set-Cookie': 'grabber=public-page-cookie'})
        self.route('/docs/second', 'text/html; charset=utf-8',
                   '<h1 id="read more">Next</h1><a href="/start">Back</a><a href="/too-deep">Later</a>')
        self.route('/docs/second?mode=full', 'text/html', '<h1>Full content</h1>')
        self.route('/docs/theme.css', 'text/css', f'''
            @import "extra.css" screen;
            @import "{off_origin}/external-css";
            main {{ background: url("image.png"); }}
            aside {{ background: image-set("{off_origin}/external-img" 1x, "image.png" 2x); }}
            p {{ background: url('file:///example.png'); }}
        ''')
        self.route('/docs/extra.css', 'text/css', 'p { color: blue; }')
        self.route('/docs/image.png', 'image/png', PNG)
        self.redirect('/redirect-out', f'{off_origin}/external-redirect-target')
        existing = self.root / '127-0-0-1-offline-existing'
        existing.mkdir()
        sentinel = existing / 'index.html'
        sentinel.write_text('existing copy', encoding='utf-8')

        progress = []
        with self.local_resolution:
            result = grab_site(self.origin + '/start', self.root, on_progress=progress.append)
        self.assertEqual((result.pages, result.assets, result.skipped, result.limited), (3, 3, 1, False))
        self.assertEqual(sentinel.read_text(encoding='utf-8'), 'existing copy')
        self.assertEqual(list(self.root.glob('.wayline-grab-*')), [])
        self.assertEqual(progress[-1].assets, 3)
        self.assertEqual(result.index.name, 'index.html')
        html = result.index.read_text(encoding='utf-8')
        self.assertIn('Content-Security-Policy', html)
        self.assertIn("default-src 'none'", html)
        self.assertIn('<h1>Visit notes</h1>', html)
        self.assertIn('<a>External</a>', html)
        self.assertIn('<a>Script link</a>', html)
        for term in ('<script', '<iframe', '<form', '<svg', '<base', 'onmouseover', 'onerror', 'ping=', off_origin):
            self.assertNotIn(term, html)
        relative_page = re.search(r'href="(pages/[^"]+)#read%20more"', html)[1]
        next_page = (result.index.parent / relative_page).read_text(encoding='utf-8')
        self.assertIn('href="../index.html"', next_page)
        self.assertIn('<a>Later</a>', next_page)
        local_image = re.search(r'src="(assets/[^"]+\.png)"', html)[1]
        self.assertEqual((result.index.parent / local_image).read_bytes(), PNG)
        relative_css = re.search(r'href="(assets/[^"]+\.css)"', html)[1]
        css_path = result.index.parent / relative_css
        css = css_path.read_text(encoding='utf-8')
        self.assertIn(f'url("{Path(local_image).name}")', css)
        self.assertNotIn(off_origin, css)
        self.assertNotIn('file://', css)
        css_import = re.search(r'@import "([^"]+)"', css)[1]
        self.assertIn('color: blue', (css_path.parent / css_import).read_text(encoding='utf-8'))
        self.assertEqual({item[0] for item in self.requests}, {
            '/start', '/docs/index', '/docs/second-alias', '/docs/second', '/docs/second?mode=full',
            '/docs/theme.css', '/docs/extra.css', '/docs/image.png', '/redirect-out',
        })
        self.assertTrue(all(cookie is None and auth is None for _, cookie, auth in self.requests))

    def test_public_validation_rejects_local_bindings_and_embedded_credentials(self):
        self.route('/', 'text/html', '<h1>Private fixture</h1>')
        with self.assertRaisesRegex(ValueError, 'public internet'):
            grab_site(self.origin, self.root)
        with self.assertRaisesRegex(ValueError, 'without embedded credentials'):
            validate_site_url('https://user:secret@example.com/')
        self.assertEqual(self.requests, [])

    def test_page_and_output_limits(self):
        self.route('/', 'text/html', '<a href="/one">One</a><a href="/two">Two</a>')
        self.route('/one', 'text/html', '<p>One</p>')
        self.route('/two', 'text/html', '<p>Two</p>')
        with self.local_resolution:
            result = grab_site(self.origin, self.root, limits=replace(GrabLimits(), pages=2))
            self.assertEqual((result.pages, result.limited), (2, True))
            self.assertNotIn('/two', {item[0] for item in self.requests})
            with self.assertRaisesRegex(ValueError, 'output size limit'):
                grab_site(self.origin, self.root, depth=0, limits=replace(GrabLimits(), output_bytes=10))
        self.assertEqual(list(self.root.glob('.wayline-grab-*')), [])
        self.assertEqual(list(self.root.iterdir()), [result.directory])

    def test_cancellation_after_root_leaves_no_snapshot(self):
        self.route('/', 'text/html', '<a href="/one">One</a>')
        cancel = Event()
        with self.local_resolution, self.assertRaises(GrabCancelled):
            grab_site(self.origin, self.root, cancel_event=cancel, on_progress=lambda _: cancel.set())
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual([item[0] for item in self.requests], ['/'])

    def test_timeout_closes_an_incomplete_response(self):
        self.route('/', 'text/html', '<h1>Read me</h1>')
        original = socket.getaddrinfo

        def slow(*args, **kwargs):
            time.sleep(0.2)
            return original(*args, **kwargs)

        with self.local_resolution, patch('grabber.socket.getaddrinfo', side_effect=slow):
            with self.assertRaisesRegex(ValueError, 'resolved in time'):
                grab_site(self.origin, self.root, limits=replace(GrabLimits(), seconds=0.04))
        self.assertEqual(self.requests, [])


if __name__ == '__main__':
    unittest.main()
