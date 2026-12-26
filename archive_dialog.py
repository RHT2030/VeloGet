from queue import Empty, SimpleQueue
from threading import Event, Thread

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QTableWidget, QTableWidgetItem, QVBoxLayout

from archive_preview import archive_entries
from manager import format_bytes


class ArchiveDialog(QDialog):
    def __init__(self, url, options, parent):
        super().__init__(parent)
        self.setWindowTitle('ZIP contents')
        self.resize(660, 440)
        layout = QVBoxLayout(self)
        self.status = QLabel('Reading the archive directory…')
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(['File in archive', 'Size', 'Compressed'])
        self.table.horizontalHeader().setSectionResizeMode(0, self.table.horizontalHeader().ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self.table)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        layout.addWidget(close)
        self.stop = Event()
        self.finished.connect(lambda _result: self.stop.set())
        self.result_queue = SimpleQueue()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.read_result)
        self.timer.start(100)
        # Only use Python objects on the worker thread.
        def read(queue, stop):
            try:
                queue.put((archive_entries(url, options, stop), ''))
            except Exception as exc:
                queue.put(([], str(exc) or 'Could not preview this archive.'))
        Thread(target=read, args=(self.result_queue, self.stop), daemon=True).start()

    def read_result(self):
        try:
            rows, error = self.result_queue.get_nowait()
        except Empty:
            return
        self.timer.stop()
        self.status.setText(error or f'{len(rows):,} entries')
        self.table.setRowCount(len(rows))
        for row, (name, size, packed) in enumerate(rows):
            for column, value in enumerate((name, format_bytes(size), format_bytes(packed))):
                self.table.setItem(row, column, QTableWidgetItem(value))
