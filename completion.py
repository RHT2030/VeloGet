"""Chronograph IV completion prompt with file-format icon."""

from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QVBoxLayout, QWidget,
)

from file_icons import FileIconWidget
from manager import Job, format_bytes
from theme import colors


class CompletionPrompt(QDialog):
    def __init__(self, parent: QWidget, jobs: Iterable[Job]):
        # An owned dialog can disappear with a hidden or minimized main window.
        super().__init__(None, Qt.WindowType.Dialog)
        self._orbit_owner = parent
        self.setWindowTitle('Download complete')
        self.setMinimumWidth(520)
        self._items: dict[str, QListWidgetItem] = {}

        def get_tones():
            if parent is not None and hasattr(parent, 'surface'):
                return parent.surface.tones
            return colors('day')

        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 22, 26, 22)
        layout.setSpacing(12)

        badge_row = QHBoxLayout()
        badge = QLabel('✓ TRANSFER COMPLETE')
        badge.setObjectName('chronoOk')
        badge_row.addWidget(badge)
        badge_row.addStretch(1)
        layout.addLayout(badge_row)

        header = QHBoxLayout()
        header.setSpacing(12)
        self.file_icon = FileIconWidget(get_tones, size=40)
        header.addWidget(self.file_icon, 0, Qt.AlignmentFlag.AlignTop)
        titles = QVBoxLayout()
        titles.setSpacing(3)
        self.heading = QLabel()
        self.heading.setObjectName('dialogTitle')
        self.heading.setTextFormat(Qt.TextFormat.PlainText)
        self.heading.setWordWrap(True)
        titles.addWidget(self.heading)

        self.note = QLabel()
        self.note.setObjectName('dialogNote')
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        titles.addWidget(self.note)
        header.addLayout(titles, 1)
        layout.addLayout(header)

        self.filename = QLabel()
        self.filename.setObjectName('dialogSectionTitle')
        self.filename.setTextFormat(Qt.TextFormat.PlainText)
        self.filename.setWordWrap(True)
        self.filename.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.filename)

        self.files = QListWidget()
        self.files.setAccessibleName('Completed downloads')
        self.files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.files.hide()
        layout.addWidget(self.files)

        self.file_size = QLabel()
        self.file_size.setObjectName('dialogNote')
        self.file_size.setAccessibleName('File size')
        self.file_size.setTextFormat(Qt.TextFormat.PlainText)
        self.file_size.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.file_size)

        self.destination = QLineEdit()
        self.destination.setReadOnly(True)
        self.destination.setAccessibleName('Save location')
        destination_label = QLabel('Save &location')
        destination_label.setBuddy(self.destination)
        layout.addWidget(destination_label)
        layout.addWidget(self.destination)

        self.message = QLabel()
        self.message.setObjectName('banner')
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.message.hide()
        layout.addWidget(self.message)

        self.open_file = QPushButton('&Open file')
        self.open_file.setAutoDefault(False)
        self.open_file.clicked.connect(lambda: self._open_selected(folder=False))
        self.open_folder = QPushButton('Open &folder')
        self.open_folder.setAutoDefault(False)
        self.open_folder.clicked.connect(lambda: self._open_selected(folder=True))
        dismiss = QPushButton('&Done')
        dismiss.setObjectName('primary')
        dismiss.setDefault(True)
        dismiss.clicked.connect(self.reject)

        actions = QHBoxLayout()
        actions.addWidget(self.open_file)
        actions.addWidget(self.open_folder)
        actions.addStretch()
        actions.addWidget(dismiss)
        layout.addSpacing(6)
        layout.addLayout(actions)

        self.files.currentItemChanged.connect(self._update_location)
        self.add_jobs(jobs)
        dismiss.setFocus()

    def add_jobs(self, jobs: Iterable[Job]):
        for job in jobs:
            item = self._items.get(job.id)
            if item is None:
                item = QListWidgetItem()
                self._items[job.id] = item
                self.files.addItem(item)
            item.setText(job.name)
            item.setData(Qt.ItemDataRole.UserRole, job.target)
            item.setData(Qt.ItemDataRole.UserRole + 1, job.url)
            try:
                size = Path(job.target).stat().st_size
            except OSError:
                size = job.total if job.total is not None else job.received
            item.setData(Qt.ItemDataRole.UserRole + 2, size)

        count = self.files.count()
        if self.files.currentRow() < 0 and count:
            self.files.setCurrentRow(0)
        self.files.setVisible(count > 1)
        self.filename.setVisible(count == 1)
        if count > 1:
            row_height = max(self.files.sizeHintForRow(0), self.fontMetrics().height() + 8)
            self.files.setFixedHeight(min(count, 5) * row_height + 10)
            self.heading.setText(f'{count} downloads complete')
            self.note.setText('Your files are ready. Select a download to open it or its folder.')
            self.setWindowTitle('Downloads complete')
        elif count == 1:
            self.heading.setText('Download complete')
            self.note.setText('Your file is ready.')
            self.filename.setText(self.files.item(0).text())
            self.setWindowTitle('Download complete')
        else:
            self.heading.setText('Downloads complete')
            self.note.setText('New completed downloads will appear here.')
        self._update_location(self.files.currentItem())

    def _update_location(self, current):
        self.destination.setText(current.data(Qt.ItemDataRole.UserRole) if current else '')
        self.destination.setCursorPosition(0)
        self.file_size.setText(f'Size: {format_bytes(current.data(Qt.ItemDataRole.UserRole + 2))}' if current else '')
        if current is not None:
            self.file_icon.set_file(current.text(), current.data(Qt.ItemDataRole.UserRole + 1) or '')
        self.open_file.setEnabled(current is not None)
        self.open_folder.setEnabled(current is not None)
        self.message.hide()

    def _open_selected(self, *, folder: bool):
        item = self.files.currentItem()
        if item is None:
            return
        target = Path(item.data(Qt.ItemDataRole.UserRole))
        path = target.parent if folder else target
        try:
            available = path.is_dir() if folder else path.is_file()
        except OSError:
            available = False
        if not available or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.message.setText(f'The download {"folder" if folder else "file"} could not be opened.')
            self.message.show()
            return
        self.message.hide()
        if self.files.count() == 1:
            self.accept()
