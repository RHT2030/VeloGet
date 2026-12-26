"""Exercise cold and forwarded launches of the packaged app on the Windows desktop."""
import ctypes
from ctypes import wintypes
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
from threading import Event, Thread
import time

from verify_release import DATA, FileFixture


def visible_windows(process_id):
    user = ctypes.WinDLL('user32', use_last_error=True)
    visitor = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user.IsWindowVisible.argtypes = [wintypes.HWND]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    titles = {}

    @visitor
    def collect(handle, _):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        if pid.value == process_id and user.IsWindowVisible(handle):
            title = ctypes.create_unicode_buffer(256)
            user.GetWindowTextW(handle, title, len(title))
            if title.value:
                titles[title.value] = handle
        return True

    user.EnumWindows(collect, 0)
    return titles


def verify_windows(exe, work):
    profile = work/'native-window-profile'
    profile.mkdir()
    (profile/'queue.json').write_text(json.dumps({'jobs': [], 'settings': {
        'folder': str(profile/'files'), 'bridge_enabled': False, 'clipboard': False,
        'show_transfer_window': True, 'show_completion': True, 'close_to_tray': True,
    }}), encoding='utf-8')
    gates = {path: Event() for path in ('/cold.bin', '/forwarded.bin')}

    class GatedFile(FileFixture):
        def do_GET(self):
            if self.path in gates and gates[self.path].wait(35):
                super().do_GET()
            else:
                self.send_error(404)

    env = dict(os.environ, WAYLINE_DATA_DIR=str(profile), QT_QPA_PLATFORM='windows',
               NO_PROXY='127.0.0.1,localhost')
    user = ctypes.WinDLL('user32')
    user.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]

    with ThreadingHTTPServer(('127.0.0.1', 0), GatedFile) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}'
        process = subprocess.Popen([exe, '--add', url+'/cold.bin'], env=env)

        def wait_for(required=(), forbidden=()):
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                titles = visible_windows(process.pid)
                if all(name in titles for name in required) and not any(name in titles for name in forbidden):
                    return titles
                if process.poll() is not None:
                    raise AssertionError(f'VeloGet exited early ({process.returncode})')
                time.sleep(0.05)
            raise AssertionError(f'Expected {required}, excluded {forbidden}, found {tuple(titles)}')

        monitor, dashboard, done = 'VeloGet — Download Monitor', 'VeloGet', 'Download complete'
        try:
            previous_prompt = None
            for path in gates:
                if path == '/forwarded.bin':
                    subprocess.run([exe, '--add', url+path], env=env, check=True, timeout=20)
                    wait_for([monitor], [dashboard])
                    user.PostMessageW(previous_prompt, 0x10, 0, 0)
                wait_for([monitor], [dashboard, done])
                if path == '/cold.bin':
                    subprocess.run([exe], env=env, check=True, timeout=20)
                    windows = wait_for([dashboard, monitor])
                    user.PostMessageW(windows[dashboard], 0x10, 0, 0)  # WM_CLOSE
                    wait_for([monitor], [dashboard])
                gates[path].set()
                windows = wait_for([done], [dashboard, monitor])
                assert (profile/'files'/path[1:]).read_bytes() == DATA
                previous_prompt = windows[done]
            user.PostMessageW(previous_prompt, 0x10, 0, 0)
            wait_for(forbidden=[done, monitor])
            print('Native windows passed: cold and forwarded URL, dashboard close with a live monitor, '
                  'monitor-to-completion transition and file contents.', flush=True)
        finally:
            for gate in gates.values():
                gate.set()
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)
            server.shutdown()
