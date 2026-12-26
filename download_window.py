"""Chronograph IV compact live monitor window for a single transfer."""

from pathlib import Path
import time

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QProgressBar,
    QPushButton, QVBoxLayout, QWidget,
)

from chronograph import ChronographDial, OscilloscopeGraph
from file_icons import FileIconWidget
from manager import RESUMABLE, due_label, format_bytes
from orbit import duration
from theme import GlassPanel, SPACE, colors
from windows_files import reveal_in_explorer


def plain_label(text='', name='', *, wrap=False):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(name)
    label.setWordWrap(wrap)
    return label


class DownloadWindow(QDialog):
    command = Signal(str, str)
    limit_requested = Signal()

    def __init__(self, job, parent=None):
        # Keep theme ownership separate from Qt/native window ownership. An
        # owned dialog follows its main window when Windows hides or minimizes it.
        super().__init__(None, Qt.WindowType.Window)
        self._orbit_owner = parent
        self.job_id = job.id
        self.setWindowTitle('VeloGet — Download Monitor')
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)
        self.setMinimumWidth(560)
        self.resize(620, 385)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._metric_panels = []
        self._last_spark_at = 0.0
        body = QVBoxLayout(self)
        body.setContentsMargins(SPACE['xl'], SPACE['xl'], SPACE['xl'], SPACE['xl'])
        body.setSpacing(SPACE['md'])

        def get_tones():
            owner = self._orbit_owner
            if owner is not None and hasattr(owner, 'surface'):
                return owner.surface.tones
            return colors('day')

        self._tones = get_tones

        hero = QHBoxLayout()
        hero.setSpacing(SPACE['lg'])
        self.dial = ChronographDial(get_tones, compact=True)
        hero.addWidget(self.dial, 0, Qt.AlignmentFlag.AlignVCenter)

        right = QVBoxLayout()
        right.setSpacing(SPACE['sm'])

        title_row = QHBoxLayout()
        title_row.setSpacing(SPACE['sm'])
        self.file_icon = FileIconWidget(get_tones, size=34)
        self.file_icon.set_file(job.name, job.url)
        title_row.addWidget(self.file_icon, 0, Qt.AlignmentFlag.AlignTop)
        name_box = QVBoxLayout()
        name_box.setSpacing(SPACE['xs'])
        self.filename = plain_label(job.name, 'downloadName', wrap=True)
        self.filename.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        name_box.addWidget(self.filename)
        self.state = plain_label('', 'downloadState')
        name_box.addWidget(self.state)
        title_row.addLayout(name_box, 1)
        right.addLayout(title_row)

        # Keep QProgressBar hidden-compatible for automated tests that read self.progress
        self.progress = QProgressBar()
        self.progress.setObjectName('downloadProgress')
        self.progress.setAccessibleName('Download progress')
        self.progress.setFixedHeight(8)
        self.progress.setTextVisible(False)
        self.percentage = plain_label('—', 'downloadMeta')
        self.percentage.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.percentage.setMinimumWidth(36)
        progress_row = QHBoxLayout()
        progress_row.addWidget(self.progress, 1)
        progress_row.addWidget(self.percentage)
        right.addLayout(progress_row)

        metrics = QHBoxLayout()
        metrics.setSpacing(SPACE['sm'])
        self.metrics = {
            key: self._add_metric(metrics, title, stretch)
            for key, title, stretch in [('bytes', 'Transferred', 2), ('rate', 'Speed', 1), ('eta', 'Time left', 1)]
        }
        right.addLayout(metrics)
        self.sparkline = OscilloscopeGraph(get_tones)
        self.sparkline.setFixedHeight(30)
        right.addWidget(self.sparkline)
        hero.addLayout(right, 1)
        body.addLayout(hero)

        self.warning = plain_label('', 'banner', wrap=True)
        self.warning.hide()
        body.addWidget(self.warning)

        options = QHBoxLayout()
        self.disclosure = self._button('Location && source', None)
        self.disclosure.setCheckable(True)
        options.addWidget(self.disclosure)
        self.auto_open_check = QCheckBox('Open when done')
        options.addWidget(self.auto_open_check)
        self.auto_close_check = QCheckBox('Auto-close')
        options.addWidget(self.auto_close_check)
        options.addStretch()
        self.limit = self._button('Speed limit', self.limit_requested.emit)
        self.limit.setObjectName('speedLimiter')
        options.addWidget(self.limit)
        body.addLayout(options)

        self.details = QWidget()
        metadata = QFormLayout(self.details)
        metadata.setContentsMargins(0, 0, 0, 0)
        metadata.setHorizontalSpacing(12)
        metadata.setVerticalSpacing(5)
        self.source = self._field(metadata, 'Source', job.url)
        self.destination = self._field(metadata, 'Save to', job.target)
        self.queue = plain_label('', 'downloadMeta')
        metadata.addRow('Queue', self.queue)
        self.details.hide()
        self.disclosure.toggled.connect(self._show_details)
        body.addWidget(self.details)
        body.addStretch()

        actions = QHBoxLayout()
        self.cancel_button = self._button('Cancel download', lambda: self.command.emit('cancel', job.id))
        actions.addWidget(self.cancel_button)
        self.folder_button = self._button('Open folder', self.open_folder)
        actions.addWidget(self.folder_button)
        self.refresh_button = self._button('Refresh link…', lambda: self.command.emit('refresh_link', job.id))
        self.refresh_button.hide()
        actions.addWidget(self.refresh_button)
        actions.addStretch()
        actions.addWidget(self._button('Close', self.close))
        self.main_button = self._button('Pause', self._perform_main)
        self.main_button.setObjectName('primary')
        actions.addWidget(self.main_button)
        body.addLayout(actions)
        self.operation = ''
        self.path_error = ''

    def sync_theme(self, tones, stylesheet: str):
        for panel in self._metric_panels:
            panel.tones = tones
            panel.update()
        self.setStyleSheet(stylesheet)
        self.dial.update()
        self.sparkline.update()
        self.file_icon.update()
        self.update()

    @staticmethod
    def _button(text, handler):
        control = QPushButton(text)
        control.setAutoDefault(False)
        control.setCursor(Qt.CursorShape.PointingHandCursor)
        if handler is not None:
            control.clicked.connect(handler)
        return control

    def _add_metric(self, layout, heading, stretch=1):
        panel = GlassPanel('activity', tones=self._tones())
        self._metric_panels.append(panel)
        content = QVBoxLayout(panel)
        content.setContentsMargins(SPACE['md'], SPACE['sm'], SPACE['md'], SPACE['sm'])
        content.setSpacing(SPACE['xs'])
        content.addWidget(plain_label(heading, 'chronoLabel'))
        value = plain_label('—', 'downloadValue')
        content.addWidget(value)
        layout.addWidget(panel, stretch)
        return value

    @staticmethod
    def _field(layout, title, text):
        field = QLineEdit(text)
        field.setReadOnly(True)
        field.setCursorPosition(0)
        field.setAccessibleName(title)
        layout.addRow(title, field)
        return field

    def _show_details(self, shown):
        self.details.setVisible(shown)
        self.adjustSize()

    def update_download(self, job, speed, *, limited=False, scanning=False, segments=None):
        if self.filename.text() != job.name:
            self.filename.setText(job.name)
            self.file_icon.set_file(job.name, job.url)
        if self.destination.text() != job.target:
            self.destination.setText(job.target)
        if self.source.text() != job.url:
            self.source.setText(job.url)
        status = {'Completed': 'Download complete', 'Queued': 'Waiting to start'}.get(job.status, job.status)
        if scanning:
            status = 'Scanning with antivirus'
        if job.due:
            status += f' · {due_label(job.due)}'
        if self.state.text() != status:
            self.state.setText(status)
        if job.status == 'Downloading' and not job.total:
            if self.progress.maximum() != 0 or self.progress.minimum() != 0:
                self.progress.setRange(0, 0)
            if self.percentage.text() != '—':
                self.percentage.setText('—')
            percent_val = None
        else:
            if self.progress.minimum() != 0 or self.progress.maximum() != 100:
                self.progress.setRange(0, 100)
            percent = 100 if job.status == 'Completed' else round(100 * job.received / job.total) if job.total else 0
            percent_val = max(0, min(100, percent))
            if self.progress.value() != percent_val:
                self.progress.setValue(percent_val)
            pct_text = f'{percent_val}%' if job.total or job.status == 'Completed' else '—'
            if self.percentage.text() != pct_text:
                self.percentage.setText(pct_text)
        amount = format_bytes(job.received)
        bytes_text = f'{amount} / {format_bytes(job.total)}' if job.total else amount
        if self.metrics['bytes'].text() != bytes_text:
            self.metrics['bytes'].setText(bytes_text)
        rate_str = f'{format_bytes(speed)}/s' if speed else '—'
        if self.metrics['rate'].text() != rate_str:
            self.metrics['rate'].setText(rate_str)
        eta = duration((job.total - job.received) / speed).removesuffix(' left') if speed and job.total and job.total > job.received else '—'
        if self.metrics['eta'].text() != eta:
            self.metrics['eta'].setText(eta)
        res_note = (' · Byte-range resumable' if job.resumable is True
                    else (' · Single stream' if job.resumable is False else ''))
        queue_text = f'{job.queue} · {job.category}{res_note}'
        if self.queue.text() != queue_text:
            self.queue.setText(queue_text)
        now = time.monotonic()
        if now - self._last_spark_at >= 0.9 and (speed > 0 or any(self.sparkline.samples)):
            self._last_spark_at = now
            self.sparkline.push(speed)
        warning = job.error or job.sync_error or self.path_error
        if self.warning.text() != warning:
            self.warning.setText(warning)
        if self.warning.isVisible() != bool(warning):
            self.warning.setVisible(bool(warning))
        limit_text = 'Speed limit · On' if limited else 'Speed limit'
        if self.limit.text() != limit_text:
            self.limit.setText(limit_text)
        self.cancel_button.setEnabled(job.status not in {'Completed', 'Cancelled', 'Cancelling'})
        self.refresh_button.setVisible(job.status in {'Paused', 'Failed'})

        segs = segments if segments else ([100] * 8 if job.status == 'Completed' else [percent_val or 0] * 8)
        self.dial.set_state(
            segments=segs,
            percent=percent_val,
            status='SCANNING' if scanning else job.status,
            speed_text=rate_str if speed else ('DONE' if job.status == 'Completed' else job.status.upper()),
            sub_text=eta,
            active=job.status == 'Downloading',
            failed=job.status == 'Failed',
            completed=job.status == 'Completed',
        )

        if job.status == 'Completed':
            self.operation, label = 'open', 'Open file'
        elif job.status in RESUMABLE | {'Scheduled'}:
            self.operation, label = 'resume', 'Start / Resume'
        elif job.status in {'Downloading', 'Queued'}:
            self.operation, label = 'pause', 'Pause'
        else:
            self.operation, label = '', 'Pause'
        self.main_button.setText(label)
        self.main_button.setEnabled(bool(self.operation))

    def _perform_main(self):
        if self.operation == 'open':
            self._open_path(Path(self.destination.text()), folder=False)
        elif self.operation:
            self.command.emit(self.operation, self.job_id)

    def open_folder(self):
        target = Path(self.destination.text())
        if target.is_file() and reveal_in_explorer(target):
            self.path_error = ''
            self.warning.hide()
            return
        self._open_path(target.parent, folder=True)

    def _open_path(self, path, *, folder):
        available = path.is_dir() if folder else path.is_file()
        self.path_error = ''
        if not available or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.path_error = 'The save folder could not be opened.' if folder else 'The saved file could not be opened.'
            self.warning.setText(self.path_error)
            self.warning.show()
        else:
            self.warning.hide()
