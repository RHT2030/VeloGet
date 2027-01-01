"""Repeatable loopback-only before/after benchmark; no third-party services.

python tools/benchmark_transfers.py --large-gib 1 10 --repeat 1
The original transfer.py and hls.py must be frozen in build/speed300/baseline.
Server generation is bounded to a 1 MiB block; files are hashed then deleted.
Each trial uses a fresh child process, so peak RSS does not carry across trials.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / 'build' / 'speed300'
BLOCK = bytes(range(256)) * 4096
PACKET = bytes((0x47, 0x01, 0x20, 0x10)) + b'V' * 184
MEDIA = PACKET * 1024


class GeneratedFTP(socketserver.StreamRequestHandler):
    """Minimal passive FTP fixture that streams the same bounded payload."""

    def reply(self, text):
        self.wfile.write((text + '\r\n').encode('ascii'))
        self.wfile.flush()

    def handle(self):
        passive = None
        offset = 0
        self.reply('220 Loopback benchmark')
        try:
            while line := self.rfile.readline():
                command, _, argument = line.decode().rstrip('\r\n').partition(' ')
                if command == 'USER':
                    self.reply('331 Password required')
                elif command == 'PASS':
                    self.reply('230 Logged in')
                elif command == 'TYPE':
                    self.reply('200 Binary')
                elif command == 'SIZE':
                    self.reply(f'213 {int(argument.rsplit("/", 1)[-1])}')
                elif command == 'MDTM':
                    self.reply('213 20261229000000')
                elif command == 'PASV':
                    if passive:
                        passive.close()
                    passive = socket.socket()
                    passive.bind(('127.0.0.1', 0))
                    passive.listen(1)
                    passive.settimeout(10)
                    port = passive.getsockname()[1]
                    self.reply(f'227 Passive (127,0,0,1,{port//256},{port%256})')
                elif command == 'REST':
                    offset = int(argument)
                    self.reply('350 Restart accepted')
                elif command == 'RETR':
                    size = int(argument.rsplit('/', 1)[-1])
                    self.reply('150 Sending payload')
                    data, _ = passive.accept()
                    try:
                        with data:
                            while offset < size:
                                count = min(size-offset, len(BLOCK)-offset % len(BLOCK))
                                data.sendall(memoryview(BLOCK)[offset % len(BLOCK):offset % len(BLOCK)+count])
                                offset += count
                    finally:
                        passive.close()
                        passive = None
                    offset = 0
                    self.reply('226 Complete')
                elif command == 'QUIT':
                    self.reply('221 Goodbye')
                    return
                else:
                    self.reply('502 Unsupported')
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            if passive:
                passive.close()


class Fixture(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_GET(self):
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        latency = float(query.get('latency', ['0'])[0])
        delay = float(query.get('delay', ['0'])[0])
        if latency:
            time.sleep(latency)
        if parsed.path == '/hls.m3u8':
            body = ('#EXTM3U\n#EXT-X-TARGETDURATION:1\n' + ''.join(
                f'#EXTINF:1,\n/segment/{i}?latency={latency}\n' for i in range(64)
            ) + '#EXT-X-ENDLIST\n').encode()
        elif parsed.path.startswith('/segment/'):
            body = MEDIA
        else:
            body = None
        size = len(body) if body is not None else int(parsed.path.rsplit('/', 1)[-1])
        start, end = 0, size - 1
        status = 200
        if self.headers.get('Range') and body is None:
            first, last = self.headers['Range'].removeprefix('bytes=').split('-')
            start, end = int(first), min(int(last), end)
            status = 206
        self.send_response(status)
        self.send_header('Content-Length', str(end - start + 1))
        self.send_header('ETag', '"benchmark-v1"')
        if status == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.end_headers()
        try:
            if body is not None:
                self.wfile.write(body)
                return
            fragment = 16384 if delay else len(BLOCK)
            while start <= end:
                count = min(fragment, end - start + 1, len(BLOCK) - start % len(BLOCK))
                self.wfile.write(memoryview(BLOCK)[start % len(BLOCK):start % len(BLOCK) + count])
                start += count
                if delay:
                    time.sleep(delay)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


def expected_hash(size, media=False):
    digest = hashlib.sha256()
    block = MEDIA if media else BLOCK
    while size:
        count = min(size, len(block))
        digest.update(memoryview(block)[:count])
        size -= count
    return digest.hexdigest()


def worker(args):
    sys.path.insert(0, str(ROOT))
    if args.engine == 'baseline':
        sys.path.insert(0, str(RESULTS / 'baseline'))
    try:
        sys.path.insert(0, str(ROOT / 'build' / 'native300'))
        import psutil
        process = psutil.Process()
    except ImportError:
        process = None
    import transfer
    import hls
    baseline = args.engine == 'baseline'
    assert ('baseline' in str(transfer.__file__)) == baseline
    case = json.loads(args.case)
    size, files = case['size'], case.get('files', 1)
    media = case.get('hls', False)
    expected = expected_hash(size, media)
    peak = [0]
    stop_sampling = threading.Event()

    def sample():
        while not stop_sampling.wait(.01):
            if process is not None:
                peak[0] = max(peak[0], process.memory_info().rss)

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    callbacks = [0]
    callback_lock = threading.Lock()

    def progress(done, total):
        with callback_lock:
            callbacks[0] += 1

    wall = time.perf_counter()
    cpu = time.process_time()
    with tempfile.TemporaryDirectory(prefix='bench-', dir=RESULTS) as folder:
        def download(index):
            target = Path(folder) / f'{index}.bin'
            options = transfer.DownloadOptions(connections=case['connections'], retries=1)
            path = ('/hls.m3u8' if media else f'/payload/{size}')
            url = args.base + path + case.get('query', '')
            runner = hls.run_hls if media else transfer.run_download
            started = time.perf_counter()
            runner(url, target, options, threading.Event(), progress)
            elapsed = time.perf_counter() - started
            with target.open('rb') as stream:
                actual = hashlib.file_digest(stream, 'sha256').hexdigest()
            if actual != expected:
                raise AssertionError(f'Hash mismatch: {actual} != {expected}')
            target.unlink()
            return elapsed
        with ThreadPoolExecutor(max_workers=case.get('files_parallel', 1)) as executor:
            times = list(executor.map(download, range(files)))
    cpu = time.process_time() - cpu
    wall = time.perf_counter() - wall
    stop_sampling.set()
    sampler.join()
    if process is not None:
        # Windows peak_wset catches allocations shorter than the sampler period.
        peak[0] = max(peak[0], getattr(process.memory_info(), 'peak_wset', 0))
    print(json.dumps({'engine': args.engine, 'case': case['name'], 'wall_seconds': wall,
        'transfer_seconds_sum': sum(times), 'cpu_seconds': cpu, 'peak_rss_bytes': peak[0] or None,
        'bytes': size * files, 'mib_per_second': size * files / wall / 2**20,
        'callbacks': callbacks[0], 'sha256': expected, 'hashes_verified': files,
        'module': str(transfer.__file__)}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('--engine', choices=['baseline', 'current'])
    parser.add_argument('--base')
    parser.add_argument('--case')
    parser.add_argument('--large-gib', nargs='+', type=int, default=[1])
    parser.add_argument('--repeat', type=int, default=1)
    parser.add_argument('--output', default='results.json')
    parser.add_argument('--only', default='', help='Run only case names containing this text')
    args = parser.parse_args()
    RESULTS.mkdir(parents=True, exist_ok=True)
    if args.worker:
        worker(args)
        return
    cases = []
    for gib in args.large_gib:
        for connections in (1, 8):
            cases.append(dict(name=f'http-{gib}GiB-{connections}conn', size=gib * 2**30,
                              connections=connections))
    for parallel in (1, 4):
        cases.append(dict(name=f'small-80x64KiB-{parallel}files', size=64 * 1024,
                          files=80, files_parallel=parallel, connections=8))
    cases.append(dict(name='ftp-64MiB', size=64 * 2**20, connections=1, ftp=True))
    for connections in (1, 8):
        cases.append(dict(name=f'latency-32MiB-{connections}conn', size=32 * 2**20,
            connections=connections, query='?latency=0.04&delay=0.001'))
        cases.append(dict(name=f'hls-64segments-{connections}conn', size=len(MEDIA) * 64,
            hls=True, connections=connections, query='?latency=0.005'))
    if args.only:
        cases = [case for case in cases if args.only in case['name']]
    server = ThreadingHTTPServer(('127.0.0.1', 0), Fixture)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    ftp = socketserver.ThreadingTCPServer(('127.0.0.1', 0), GeneratedFTP)
    ftp.daemon_threads = True
    ftp_thread = threading.Thread(target=ftp.serve_forever, daemon=True)
    ftp_thread.start()
    result = {'python': sys.version, 'platform': platform.platform(), 'clock': time.ctime(),
              'notes': 'Loopback generated data, fresh child per trial; wall includes final SHA256 verification; CPU/RSS are client only. No public traffic.',
              'cases': cases, 'trials': []}
    output = RESULTS / args.output
    try:
        for repetition in range(args.repeat):
            for case in cases:
                engines = ('baseline', 'current') if repetition % 2 == 0 else ('current', 'baseline')
                for engine in engines:
                    base = (f'ftp://127.0.0.1:{ftp.server_address[1]}' if case.get('ftp') else
                            f'http://127.0.0.1:{server.server_port}')
                    command = [sys.executable, str(Path(__file__).resolve()), '--worker', '--engine', engine,
                               '--base', base, '--case', json.dumps(case)]
                    completed = subprocess.run(command, capture_output=True, text=True, cwd=ROOT, timeout=900)
                    if completed.returncode:
                        raise RuntimeError(completed.stderr + completed.stdout)
                    trial = json.loads(completed.stdout.strip().splitlines()[-1])
                    trial['repetition'] = repetition
                    result['trials'].append(trial)
                    output.write_text(json.dumps(result, indent=2), encoding='utf-8')
                    print(f"{case['name']:32s} {engine:8s} {trial['wall_seconds']:7.3f}s "
                          f"{trial['mib_per_second']:8.1f}MiB/s CPU {trial['cpu_seconds']:.3f}s "
                          f"RSS {(trial['peak_rss_bytes'] or 0)/2**20:.1f}MiB hash OK", flush=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
        ftp.shutdown()
        ftp.server_close()
        ftp_thread.join()


if __name__ == '__main__':
    main()
