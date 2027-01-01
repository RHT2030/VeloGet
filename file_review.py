"""Optional byte-for-byte duplicate review. Scan known completed files only."""
from collections import defaultdict
from hashlib import sha256
import os
from pathlib import Path
from queue import SimpleQueue
from threading import Event, Thread

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout)
from manager import format_bytes


def _stamp(stat):
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def find_copies(paths, stop, report):
    sizes = defaultdict(list)
    skipped = 0
    seen = set()
    for path in map(Path, paths):
        if stop.is_set():
            return
        try:
            if str(path).startswith(('\\\\', '//')) or path.is_symlink() or not path.is_file():
                skipped += 1
                continue
            stat = path.stat()
            if not stat.st_size or getattr(stat, 'st_file_attributes', 0) & 0x1000:
                skipped += 1
                continue
            identity = (stat.st_dev, stat.st_ino) if stat.st_ino else os.path.normcase(str(path))
            if identity in seen:
                continue
            seen.add(identity)
            sizes[stat.st_size].append((path, _stamp(stat)))
        except OSError:
            skipped += 1
    candidates = [(p, s) for group in sizes.values() if len(group) > 1 for p, s in group]
    hashes = defaultdict(list)
    for index, (path, stamp) in enumerate(candidates, 1):
        if stop.is_set():
            return
        digest = sha256()
        try:
            with path.open('rb') as source:
                while chunk := source.read(1024 * 1024):
                    if stop.is_set():
                        return
                    digest.update(chunk)
            if _stamp(path.stat()) != stamp:
                skipped += 1
            else:
                hashes[(stamp[2], digest.digest())].append((path, stamp))
        except OSError:
            skipped += 1
        report(('progress', index, len(candidates)))
    copies = []
    for (size, _), group in hashes.items():
        if len(group) < 2:
            continue
        existing = []
        for path, stamp in group:
            try:
                if _stamp(path.stat()) == stamp:
                    existing.append(path)
            except OSError:
                skipped += 1
        if len(existing) > 1:
            copies.append((size, existing))
    report(('done', sorted(copies, reverse=True), skipped))


class CopiesDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle('Find identical files')
        self.resize(690, 455)
        body = QVBoxLayout(self)
        self.note = QLabel('Check completed downloads for identical contents, even across different names or sites. '
                           'Only files of matching size are read. Nothing is deleted.')
        self.note.setWordWrap(True)
        body.addWidget(self.note)
        self.bar = QProgressBar()
        self.bar.hide()
        body.addWidget(self.bar)
        self.results = QTreeWidget()
        self.results.setHeaderLabels(['Matching files'])
        body.addWidget(self.results)
        row = QHBoxLayout()
        self.start = QPushButton('Scan completed files')
        self.start.clicked.connect(self.scan)
        self.reveal = QPushButton('Open folder')
        self.reveal.clicked.connect(self.open_folder)
        self.reveal.setEnabled(False)
        self.results.currentItemChanged.connect(lambda item, _: self.reveal.setEnabled(bool(item and item.parent())))
        self.cancel = QPushButton('Close')
        self.cancel.clicked.connect(self.reject)
        row.addWidget(self.start)
        row.addWidget(self.reveal)
        row.addStretch()
        row.addWidget(self.cancel)
        body.addLayout(row)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.drain)
        self.stop = Event()
        self.finished.connect(lambda _: self.stop.set())

    def scan(self):
        paths = [j.target for j in self.parent().manager.jobs.values() if j.status == 'Completed']
        self.results.clear()
        self.start.setEnabled(False)
        self.cancel.setText('Cancel scan')
        self.bar.setRange(0, 0)
        self.bar.show()
        self.note.setText('Checking sizes and comparing SHA-256 digests…')
        self.events = SimpleQueue()
        Thread(target=find_copies, args=(paths, self.stop, self.events.put), daemon=True).start()
        self.timer.start(120)

    def drain(self):
        while not self.events.empty():
            status, value, total = self.events.get_nowait()
            if status == 'progress':
                self.bar.setRange(0, total)
                self.bar.setValue(value)
            else:
                self.timer.stop()
                self.bar.hide()
                self.start.setEnabled(True)
                self.cancel.setText('Close')
                extra = sum(size * (len(paths) - 1) for size, paths in value)
                self.note.setText(f'{len(value)} matching groups · {format_bytes(extra)} in extra copies · {total} skipped. '
                                  'No files changed.')
                for size, paths in value:
                    group = QTreeWidgetItem(self.results, [f'{len(paths)} identical files · {format_bytes(size)} each'])
                    for path in paths:
                        item = QTreeWidgetItem(group, [str(path)])
                        item.setData(0, Qt.ItemDataRole.UserRole, str(path.parent))
                    group.setExpanded(True)

    def open_folder(self):
        item = self.results.currentItem()
        if item and item.parent():
            QDesktopServices.openUrl(QUrl.fromLocalFile(item.data(0, Qt.ItemDataRole.UserRole)))
