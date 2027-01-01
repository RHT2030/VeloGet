"""Verify the MSI payload, packaged application startup and a real download."""

from hashlib import file_digest, sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import marshal
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from types import CodeType
from xml.etree import ElementTree

from PyInstaller.archive.readers import CArchiveReader

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / 'release'
DATA = bytes(range(256)) * 32768


class FileFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        first, last = 0, len(DATA) - 1
        chunk = self.headers.get('Range')
        if chunk:
            match = re.fullmatch(r'bytes=(\d+)-(\d*)', chunk)
            if not match:
                self.send_error(416)
                return
            first = int(match[1])
            last = int(match[2]) if match[2] else last
        self.send_response(206 if chunk else 200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Length', str(last - first + 1))
        self.send_header('ETag', '"veloget-qa"')
        self.send_header('Accept-Ranges', 'bytes')
        if chunk:
            self.send_header('Content-Range', f'bytes {first}-{last}/{len(DATA)}')
        self.end_headers()
        self.wfile.write(DATA[first:last+1])

    def log_message(self, *args):
        pass


def digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def inventory(base):
    return {p.relative_to(base): digest(p) for p in base.rglob('*') if p.is_file()}


def literals(code):
    for item in code.co_consts:
        if isinstance(item, str):
            yield item
        elif isinstance(item, CodeType):
            yield from literals(item)
        elif isinstance(item, tuple):
            yield from (s for s in item if isinstance(s, str))


def verify_app(exe, profile, url):
    env = dict(os.environ, WAYLINE_DATA_DIR=str(profile), QT_QPA_PLATFORM='offscreen',
               NO_PROXY='127.0.0.1,localhost')
    subprocess.run([exe, '--smoke-test'], cwd=exe.parent, env=env, check=True, timeout=60)
    subprocess.run([exe, '--torrent-self-test'], cwd=profile.parent, env=env, check=True, timeout=150)
    print('Native torrent and magnet loopback test passed inside packaged app.', flush=True)
    profile.mkdir(exist_ok=True)
    (profile/'queue.json').write_text(json.dumps({'jobs': [], 'settings': {
        'show_completion': False, 'show_transfer_window': False, 'clipboard': False,
        'bridge_enabled': False, 'folder': str(profile/'files')}}), encoding='utf-8')
    subprocess.run([exe, '--smoke-test', '--add', url], cwd=exe.parent, env=env, check=True, timeout=90)
    job, = json.loads((profile/'queue.json').read_bytes())['jobs']
    assert job['status'] == 'Completed', job.get('error')
    file = Path(job['target'])
    assert file.parent == profile/'files' and digest(file) == sha256(DATA).hexdigest()
    assert b'ZoneId=3' in Path(str(file) + ':Zone.Identifier').read_bytes()
    archive = CArchiveReader(str(exe))
    pyz = archive.open_embedded_archive(next(n for n in archive.toc if n.endswith('.pyz')))
    assert any('Rahmat Rezaei' in s for s in literals(pyz.extract('dialogs')))
    for source in ROOT.glob('*.py'):
        name = source.stem
        if name == 'main':
            packaged = marshal.loads(archive.extract(name))
        elif name in pyz.toc:
            packaged = pyz.extract(name)
        else:
            continue
        expected = compile(source.read_bytes(), packaged.co_filename, 'exec', dont_inherit=True, optimize=0)
        assert packaged == expected, f'{name} differs between source and executable'


def main():
    package = ElementTree.parse(ROOT/'installer.wxs').find('{*}Package')
    version = package.attrib['Version']
    msi = RELEASE/f'VeloGet-Setup-{version}-x64.msi'
    with TemporaryDirectory(dir=ROOT/'build') as temp, ThreadingHTTPServer(('127.0.0.1', 0), FileFixture) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            work = Path(temp)
            installed = work/'msi'
            subprocess.run(f'msiexec.exe /a "{msi}" /qn /norestart TARGETDIR="{installed}"',
                           check=True, timeout=120)
            msi_exe, = installed.rglob('VeloGet.exe')
            expected = inventory(ROOT/'build'/'installer-payload'/'VeloGet')
            uri = f'http://127.0.0.1:{server.server_port}/fixture.bin'
            assert inventory(msi_exe.parent) == expected, 'Installer payload differs from staging.'
            verify_app(msi_exe, work/'profile', uri)
            if '--windows' in sys.argv:
                from verify_window_flow import verify_windows
                verify_windows(msi_exe, work)
            print(f'Installer {version}: {len(expected)} files matched, author credit found, empty launch and 8 MiB download passed.', flush=True)
            print(f'SHA-256 {digest(msi)}', flush=True)
        finally:
            server.shutdown()


if __name__ == '__main__':
    main()
