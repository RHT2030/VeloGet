"""Orbit's live transfer overview and accessible progress rings."""

from pathlib import Path

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from manager import ACTIVE, due_label, format_bytes
from theme import GlassPanel


def text_line(text='', role=''):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    if role:
        label.setObjectName(role)
    return label


def duration(seconds):
    seconds = max(1, round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f'{hours} h {minutes} min left'
    if minutes:
        return f'{minutes} min {seconds:02} s left'
    return f'{seconds} s left'


class ProgressRing(QWidget):
    def __init__(self, tones):
        super().__init__()
        self.tones = tones
        self.progress = None
        self.setFixedSize(58, 58)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def set_progress(self, progress):
        if self.progress != progress:
            self.progress = progress
            self.update()

    def paintEvent(self, event):
        palette = self.tones()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        bounds = QRectF(self.rect()).adjusted(5, 5, -5, -5)
        track = QColor(palette['ink'])
        track.setAlpha(49)
        painter.setPen(QPen(track, 4))
        painter.drawEllipse(bounds)
        if self.progress is not None and self.progress > 0:
            pen = QPen(QColor(palette['accent']), 4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawArc(bounds, 90 * 16, -round(self.progress * 360 * 16))
        font = QFont(self.font())
        font.setPointSize(10)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor(palette['ink']))
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, '—' if self.progress is None else f'{self.progress:.0%}')


class OrbitRow(QPushButton):
    activate = Signal(str)

    def __init__(self, tones, *, active=False):
        super().__init__()
        self.job_id = ''
        self.file_name = ''
        self.active = active
        self.setObjectName('orbitRow' if active else 'orbitFile')
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(77 if active else 45)
        self.clicked.connect(lambda: self.activate.emit(self.job_id))

        body = QHBoxLayout(self)
        body.setContentsMargins(10, 5, 10, 5)
        body.setSpacing(9)
        if active:
            self.ring = ProgressRing(tones)
            body.addWidget(self.ring)
        else:
            self.file_type = text_line('', 'orbitType')
            self.file_type.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.file_type.setFixedSize(31, 28)
            body.addWidget(self.file_type)
        lines = QVBoxLayout()
        lines.setContentsMargins(0, 0, 0, 0)
        lines.setSpacing(2)
        self.name = text_line('', 'orbitName')
        self.name.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.hint = text_line('', 'hint')
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        lines.addWidget(self.name)
        lines.addWidget(self.hint)
        body.addLayout(lines, 1)
        self.metrics = text_line('', 'orbitMetrics')
        self.metrics.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        if active:
            self.metrics.setMinimumWidth(110)
        body.addWidget(self.metrics)
        self.hide()

    def sizeHint(self):
        return QSize(240, 77 if self.active else 45)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._elide_name()

    def _elide_name(self):
        self.name.setText(self.name.fontMetrics().elidedText(
            self.file_name, Qt.TextElideMode.ElideMiddle, self.name.width()
        ))

    def update_job(self, job, speed=0):
        if job is None:
            self.job_id = ''
            self.hide()
            return
        if self.job_id != job.id or self.file_name != job.name or not self.isVisible():
            self.job_id = job.id
            self.file_name = job.name
            self.setToolTip(job.name)
        self._elide_name()
        if self.active:
            progress = min(1, job.received / job.total) if job.total else None
            self.ring.set_progress(progress)
            total = format_bytes(job.total)
            self.hint.setText(f'{format_bytes(job.received)} of {total}' if job.total else
                              f'{format_bytes(job.received)} received')
            details = duration((job.total - job.received) / speed) if speed and job.total and job.received < job.total else ''
            self.metrics.setText(f'{format_bytes(speed)}/s\n{details}'.rstrip() if speed else job.status)
        else:
            extension = Path(job.name).suffix.lstrip('.').upper()
            self.file_type.setText(extension if 1 <= len(extension) <= 4 else 'FILE')
            self.hint.setText(format_bytes(job.total) if job.status == 'Completed' else (
                due_label(job.due) if job.due else job.queue
            ))
            self.metrics.setText('' if job.status == 'Completed' else job.status)
        self.setAccessibleName(f'{job.name}, {job.status}, {self.hint.text()}')
        self.show()


class OrbitDashboard(QWidget):
    activate = Signal(str)
    view_all = Signal(str)
    add_requested = Signal()

    def __init__(self, tones, parent=None):
        super().__init__(parent)
        self._idle = True
        body = QVBoxLayout(self)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(11)

        self.idle = GlassPanel('panel')
        self.idle.setFixedHeight(205)
        introduction = QVBoxLayout(self.idle)
        introduction.setContentsMargins(25, 24, 25, 23)
        introduction.setSpacing(9)
        self.idle_title = text_line('Start a download', 'dialogTitle')
        introduction.addWidget(self.idle_title)
        self.idle_note = text_line('Add a file URL or drop a link into this window.\nYour progress and queue will appear here.', 'dialogNote')
        self.idle_note.setWordWrap(True)
        introduction.addWidget(self.idle_note)
        introduction.addStretch(1)
        idle_actions = QHBoxLayout()
        idle_actions.setSpacing(12)
        self.idle_add = QPushButton('Add download')
        self.idle_add.setObjectName('primary')
        self.idle_add.setCursor(Qt.CursorShape.PointingHandCursor)
        self.idle_add.clicked.connect(self.add_requested)
        idle_actions.addWidget(self.idle_add)
        idle_actions.addWidget(text_line('Ctrl+N', 'shortcut'))
        self.idle_review = QPushButton('Review transfers')
        self.idle_review.setObjectName('sectionLink')
        self.idle_review.setCursor(Qt.CursorShape.PointingHandCursor)
        self.idle_review.clicked.connect(lambda: self.view_all.emit('Attention'))
        self.idle_review.hide()
        idle_actions.addStretch(1)
        idle_actions.addWidget(self.idle_review)
        introduction.addLayout(idle_actions)
        body.addWidget(self.idle)

        self.work = QWidget()
        panels = QHBoxLayout(self.work)
        panels.setContentsMargins(0, 0, 0, 0)
        panels.setSpacing(11)
        body.addWidget(self.work)
        self.active, self.active_rows, self.active_empty, self.active_link = self._section(tones, 'In motion', 'In progress', 2, active=True)
        self.up_next, self.next_rows, self.next_empty, self.next_link = self._section(tones, 'Up next', 'Up next', 3)
        panels.addWidget(self.active, 7)
        panels.addWidget(self.up_next, 5)

        self.history = GlassPanel('panel')
        history_body = QVBoxLayout(self.history)
        history_body.setContentsMargins(18, 13, 18, 12)
        history_body.setSpacing(7)
        history_heading = QHBoxLayout()
        history_heading.addWidget(text_line('Recently saved', 'sectionHeading'))
        history_heading.addStretch(1)
        self.saved_link = QPushButton('History')
        self.saved_link.setObjectName('sectionLink')
        self.saved_link.setCursor(Qt.CursorShape.PointingHandCursor)
        self.saved_link.clicked.connect(lambda: self.view_all.emit('Completed'))
        history_heading.addWidget(self.saved_link)
        history_body.addLayout(history_heading)
        saved_files = QHBoxLayout()
        saved_files.setSpacing(15)
        self.saved_rows = self._rows(tones, 2)
        for item in self.saved_rows:
            saved_files.addWidget(item, 1)
        history_body.addLayout(saved_files)
        self.history.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        body.addWidget(self.history)

        # Keep tools next to the content they act on, rather than at the window's edge.
        self.dock_layout = QVBoxLayout()
        self.dock_layout.setContentsMargins(0, 1, 0, 0)
        self.dock_layout.setSpacing(0)
        body.addLayout(self.dock_layout)
        body.addStretch(1)

    @property
    def empty_add_visible(self):
        return self._idle

    def _rows(self, tones, count, *, active=False):
        rows = [OrbitRow(tones, active=active) for _ in range(count)]
        for row in rows:
            row.activate.connect(self.activate)
        return rows

    def _section(self, tones, heading, filter_name, count, *, active=False):
        panel = GlassPanel('panel')
        panel.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        body = QVBoxLayout(panel)
        body.setContentsMargins(16, 15, 16, 14)
        body.setSpacing(7)
        top = QHBoxLayout()
        title = text_line(heading, 'orbitTitle')
        top.addWidget(title)
        top.addStretch()
        action = QPushButton('View all')
        action.setObjectName('sectionLink')
        action.setCursor(Qt.CursorShape.PointingHandCursor)
        action.clicked.connect(lambda: self.view_all.emit(filter_name))
        action.hide()
        top.addWidget(action)
        body.addLayout(top)
        rows = self._rows(tones, count, active=active)
        for row in rows:
            body.addWidget(row)
        empty = text_line('No downloads in motion.' if active else 'Nothing waiting to start.', 'dialogNote')
        empty.setWordWrap(True)
        empty.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        body.addWidget(empty, 1)
        body.addStretch(1)
        return panel, rows, empty, action

    @staticmethod
    def _populate(rows, jobs, speed):
        for i, row in enumerate(rows):
            job = jobs[i] if i < len(jobs) else None
            row.update_job(job, speed(job) if job is not None else 0)

    def refresh(self, jobs, speed):
        active = [job for job in jobs if job.status in ACTIVE]
        upcoming = [job for job in jobs if job.status in {'Queued', 'Held', 'Scheduled'}]
        self._populate(self.active_rows, active, speed)
        self._populate(self.next_rows, upcoming, speed)
        self.active_empty.setVisible(not active)
        self.next_empty.setVisible(not upcoming)
        self._idle = not active and not upcoming
        self.idle.setVisible(self._idle)
        self.work.setVisible(not self._idle)
        # Size the preview to its real rows. An empty counterpart never dictates its height.
        height = max(164, 72 + min(2, len(active)) * 84, 72 + min(3, len(upcoming)) * 52)
        self.active.setFixedHeight(height)
        self.up_next.setFixedHeight(height)
        for action, entries, limit in ((self.active_link, active, 2), (self.next_link, upcoming, 3)):
            action.setText(f'View all ({len(entries)})')
            action.setVisible(len(entries) > limit)
        recent = sorted((job for job in jobs if job.status == 'Completed'),
                        key=lambda job: job.completed_at or job.created, reverse=True)
        self._populate(self.saved_rows, recent, speed)
        self.history.setVisible(bool(recent))
        self.saved_link.setText(f'History ({len(recent)})')
        attention = [job for job in jobs if job.status in {'Paused', 'Failed', 'Cancelled'}]
        self.idle_review.setVisible(bool(attention))
        if attention:
            self.idle_title.setText('No downloads in motion')
            self.idle_note.setText('Add a file URL to start a download, or review your paused and interrupted transfers.')
        elif recent:
            self.idle_title.setText('All caught up')
            self.idle_note.setText('Your recently saved files are below. Add a file URL to start your next download.')
        else:
            self.idle_title.setText('Start a download')
            self.idle_note.setText('Add a file URL or drop a link into this window.\nYour progress and queue will appear here.')
