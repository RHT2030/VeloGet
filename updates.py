"""Daily update checks, release notifications and Windows Installer handoff."""
import ctypes
import logging
import re
from pathlib import Path
from queue import Empty, SimpleQueue
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QObject, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QProgressBar, QPushButton,
    QSystemTrayIcon, QVBoxLayout,
)

from theme import GlassPanel
from update_feed import check_latest, download_update, verify_update

DAY = 24 * 60 * 60


def seconds_until_check(last, now):
    # A corrected system clock must not postpone checks indefinitely.
    return max(0, last + DAY - now) if 0 < last <= now else 0


def launch_installer(release, path, automatic):
    """Called only after Qt has closed the queue, workers and browser bridge."""
    if sys.platform != 'win32' or not getattr(sys, 'frozen', False):
        raise RuntimeError('Only the Windows app can run its installer.')
    directory = ctypes.create_unicode_buffer(32768)
    if not 0 < ctypes.windll.kernel32.GetSystemDirectoryW(directory, len(directory)) < len(directory):
        raise OSError('Windows Installer is unavailable.')
    verify_update(release, path)
    command = [str(Path(directory.value) / 'msiexec.exe'), '/i', str(path), '/norestart']
    if automatic:
        command.append('/passive')
    subprocess.Popen(command, cwd=directory.value, close_fds=True)


def _label(text=''):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class UpdateController(QObject):
    def __init__(self, window, version):
        super().__init__(window)
        self.window = window
        self.version = version
        self.folder = window.manager.directory / 'updates'
        self.release = self.path = self.pending_install = None
        self.dialog = None
        self.active = self.shutdown = self.closed = False
        self.phase = 'idle'
        self.progress = 0
        self.cancel = threading.Event()
        self.events = SimpleQueue()
        self.daily = QTimer(self)
        self.daily.setSingleShot(True)
        self.daily.timeout.connect(self.check_due)
        self.poll = QTimer(self)
        self.poll.setInterval(125)
        self.poll.timeout.connect(self._drain)
        self.strip = GlassPanel('rail')
        layout = QHBoxLayout(self.strip)
        layout.setContentsMargins(16, 5, 10, 5)
        self.notice = _label()
        layout.addWidget(self.notice, 1)
        review = QPushButton('View update')
        review.setObjectName('primary')
        review.clicked.connect(lambda: self.show_details(check=self.release is None))
        layout.addWidget(review)
        self.strip.hide()

    @property
    def settings(self):
        return self.window.manager.settings

    def _persist(self):
        try:
            self.window.manager.changed()
        except OSError:
            logging.warning('Could not save the update preferences.')

    def start(self):
        self.active = True
        self.mode_changed()

    def mode_changed(self):
        self.daily.stop()
        if self.settings.update_mode == 'manual':
            self.strip.hide()
        if self.settings.update_mode == 'manual' or (
                self.settings.update_mode == 'notify' and self.phase == 'downloading'):
            self.cancel.set()
        if not self.active or self.closed or self.settings.update_mode == 'manual':
            return
        if self.release:
            self.strip.show()
            if self.settings.update_mode in ('download', 'install') and self.phase == 'available':
                self.download()
            self._render()
        else:
            # Never launch an installer based on saved queue metadata.
            notified = self.settings.notified_release
            if notified and tuple(map(int, notified.split('.'))) > tuple(map(int, self.version.split('.'))):
                self.notice.setText(f'VeloGet {notified} is available')
                self.strip.show()
        self.daily.start(12_000)

    def check_due(self):
        if not self.active or self.closed or self.settings.update_mode == 'manual':
            return
        remaining = seconds_until_check(self.settings.last_update_check, int(time.time()))
        if remaining:
            self.daily.start(remaining * 1000)
        elif self.phase in ('checking', 'downloading'):
            self.daily.start(60_000)
        else:
            self.check()

    def _run(self, task):
        self.cancel = threading.Event()
        stop, events = self.cancel, self.events

        def work():
            try:
                result = task(stop, lambda n: events.put(('progress', n)))
            except Exception as exc:
                if not stop.is_set():
                    logging.warning('Update operation failed (%s)', type(exc).__name__)
                events.put(('failed', None))
            else:
                events.put(('done', result))

        self.poll.start()
        threading.Thread(target=work, daemon=True, name='veloget-updates').start()

    def check(self):
        if self.closed or self.phase in ('checking', 'downloading'):
            return
        self.phase = 'checking'
        self.settings.last_update_check = int(time.time())
        self._persist()
        if self.active and self.settings.update_mode != 'manual':
            self.daily.start(DAY * 1000)
        self._render()
        version = self.version
        self._run(lambda _stop, _progress: check_latest(version))

    def download(self):
        if not self.release or self.closed or self.phase in ('checking', 'downloading'):
            return
        self.phase = 'downloading'
        self.progress = 0
        self._render()
        release, folder = self.release, self.folder
        self._run(lambda stop, progress: download_update(release, folder, stop, progress))

    def _drain(self):
        while not self.closed:
            try:
                kind, value = self.events.get_nowait()
            except Empty:
                return
            if kind == 'progress':
                self.progress = value
                self._render()
                continue
            self.poll.stop()
            if self.cancel.is_set():
                self.phase = 'available' if self.release else 'idle'
            elif kind == 'failed':
                self.phase = 'check_failed' if self.phase == 'checking' else 'download_failed'
            elif self.phase == 'checking':
                self._found(value)
            else:
                self.path = value
                self.phase = 'ready'
            self._render()
            return

    def _found(self, release):
        self.release = release
        self.path = None
        if not release:
            self.phase = 'current'
            self.strip.hide()
            self.settings.notified_release = ''
            self._persist()
            return
        self.phase = 'available'
        self.strip.show()
        if release.version != self.settings.notified_release:
            self.settings.notified_release = release.version
            self._persist()
            if self.window.tray:
                self.window.tray.showMessage(
                    f'VeloGet {release.version} is available',
                    'Open VeloGet to review the changes and update.',
                    QSystemTrayIcon.MessageIcon.Information, 10000)
        if self.settings.update_mode in ('download', 'install'):
            self.download()

    def show_details(self, *, check=False):
        if self.dialog is None:
            self.dialog = QDialog(self.window)
            self.dialog.setWindowTitle('VeloGet updates')
            self.dialog.resize(540, 380)
            body = QVBoxLayout(self.dialog)
            body.setContentsMargins(24, 20, 24, 20)
            body.setSpacing(12)
            self.title = _label()
            self.title.setObjectName('dialogTitle')
            body.addWidget(self.title)
            body.addWidget(_label(f'Installed version  {self.version}   ·   Stable releases from GitHub'))
            self.status = _label()
            body.addWidget(self.status)
            self.bar = QProgressBar()
            body.addWidget(self.bar)
            self.notes = QPlainTextEdit()
            self.notes.setReadOnly(True)
            self.notes.setAccessibleName('Release notes')
            body.addWidget(self.notes, 1)
            body.addStretch()
            actions = QHBoxLayout()
            self.more = QPushButton('GitHub release')
            self.more.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self.release.page)))
            actions.addWidget(self.more)
            actions.addStretch()
            close = QPushButton('Close')
            close.clicked.connect(self.dialog.close)
            actions.addWidget(close)
            self.action = QPushButton()
            self.action.setObjectName('primary')
            self.action.clicked.connect(self._act)
            actions.addWidget(self.action)
            body.addLayout(actions)
        if check:
            self.check()
        self._render()
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def _act(self):
        if self.phase == 'downloading':
            self.cancel.set()
        elif self.phase in ('available', 'download_failed'):
            self.download()
        elif self.phase == 'ready':
            if self._busy():
                self.status.setText('Finish your downloads, site captures and open download prompts before installing.')
                return
            self.pending_install = (self.release, self.path, False)
            self.dialog.close()
            self.window.quit()
        else:
            self.check()

    def _busy(self):
        w = self.window
        return bool(w.background_busy or w.takeover_jobs or w.takeover_prompts or w._browser_dialogs
                    or not w.bridge_queue.empty() or not w.takeover_events.empty() or w._shutdown_prompt_open)

    def _render(self):
        release = self.release
        name = f'VeloGet {release.version}' if release else 'VeloGet'
        percent = min(100, self.progress * 100 // release.size) if release else 0
        ready = ('The verified update will install when you quit VeloGet while idle.'
                 if self.settings.update_mode == 'install' else 'Choose Install and quit to open the verified Windows installer.')
        states = {
            'idle': ('VeloGet updates', 'Check for a new version on GitHub.', 'Check now'),
            'checking': ('Checking for updates…', 'You can close this window while VeloGet checks.', 'Checking…'),
            'current': ('You’re up to date', 'You have the latest stable version.', 'Check again'),
            'check_failed': ('Couldn’t check for updates', 'Check your connection or try again later.', 'Try again'),
            'available': (f'{name} is available', 'Download the Windows installer to continue.', 'Download update'),
            'downloading': (f'{name} is available', f'Downloading the update… {percent}%', 'Cancel download'),
            'download_failed': (f'{name} is available', 'The download or verification failed. No update was installed.', 'Retry download'),
            'ready': (f'{name} is ready to install', ready, 'Install and quit'),
        }
        title, status, action = states[self.phase]
        if release:
            self.notice.setText(title + (f'   ·   {percent}%' if self.phase == 'downloading' else ''))
        if not self.dialog:
            return
        self.title.setText(title)
        self.status.setText(status)
        self.action.setText(action)
        self.action.setEnabled(self.phase != 'checking')
        self.bar.setVisible(self.phase == 'downloading')
        self.bar.setValue(percent)
        self.more.setVisible(bool(release))
        self.notes.setVisible(bool(release))
        if release and self.notes.property('version') != release.version:
            text = re.sub(r'(?m)^#{1,6} +', '', release.notes)
            text = re.sub(r'(?m)^[-*] +', '• ', text).replace('**', '').replace('`', '')
            self.notes.setPlainText(text or 'Open the GitHub release for details.')
            self.notes.setProperty('version', release.version)

    def stop(self):
        self.closed = True
        self.cancel.set()
        self.poll.stop()
        self.daily.stop()
        if (not self.pending_install and self.active and self.phase == 'ready'
                and self.settings.update_mode == 'install' and not self.shutdown
                and not self.window.quit_requested and not self._busy()):
            self.pending_install = (self.release, self.path, True)
