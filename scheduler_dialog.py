"""Chronograph IV queue scheduler with 24-hour timeline bar and per-queue completion actions."""

from collections.abc import Iterable
from datetime import datetime

from PySide6.QtCore import QRectF, QTime, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QFileDialog, QHeaderView, QHBoxLayout,
    QLineEdit, QPushButton, QSpinBox, QStackedWidget, QTableWidget, QTableWidgetItem,
    QTimeEdit, QVBoxLayout, QWidget,
)

from dialogs import _buttons, _field, _form, _label
from manager import Settings
from scheduling import (
    EVERY_DAY, MAX_QUEUE_CONCURRENT, MAX_QUEUE_RETRIES, MAX_SYNC_MINUTES,
    QUEUE_COMPLETION_ACTIONS, QueueSchedule,
)
from theme import colors, ui_font


DAY_NAMES = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')


def _clock_time(minute: int) -> QTime:
    hour, minute = divmod(minute, 60)
    return QTime(hour, minute)


class _TimelineBar(QWidget):
    """Compact 24-hour Chronograph window visualization for all scheduled queues."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.schedules: dict[str, QueueSchedule] = {}
        self.setMinimumHeight(64)

    def set_schedules(self, schedules: dict[str, QueueSchedule]):
        self.schedules = dict(schedules)
        self.setFixedHeight(min(180, max(56, 26 + len(self.schedules) * 18)))
        self.update()

    def paintEvent(self, event):
        owner = self.parentWidget()
        p = owner.parentWidget().surface.tones if (owner and owner.parentWidget() and hasattr(owner.parentWidget(), 'surface')) else colors('day')
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        left = 86.0
        right = float(self.width() - 10)
        span = max(40.0, right - left)

        painter.setFont(ui_font(7.5, QFont.Weight.DemiBold))
        painter.setPen(QColor(p['muted']))
        for hour in (0, 6, 12, 18, 24):
            x = left + (hour / 24.0) * span
            painter.drawText(QRectF(x - 18, 0, 36, 14), Qt.AlignmentFlag.AlignCenter, f'{hour:02d}:00')

        now = datetime.now()
        now_x = left + ((now.hour * 60 + now.minute) / 1440.0) * span

        y = 22.0
        for idx, (name, rule) in enumerate(sorted(self.schedules.items(), key=lambda item: item[0].casefold())):
            painter.setPen(QColor(p['muted']))
            painter.drawText(QRectF(2, y - 2, left - 10, 14), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, name[:11])
            track = QRectF(left, y + 1, span, 8)
            track_col = QColor(p['ink'])
            track_col.setAlpha(26)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(track_col)
            painter.drawRoundedRect(track, 4, 4)

            fill_col = QColor(p['success'] if rule.sync_minutes else (p['accent'] if idx % 2 == 0 else p['accent2']))
            painter.setBrush(fill_col)
            s_frac = rule.start / 1440.0
            e_frac = rule.end / 1440.0
            if rule.start == rule.end:
                painter.drawRoundedRect(track, 4, 4)
            elif rule.start < rule.end:
                painter.drawRoundedRect(QRectF(left + s_frac * span, y + 1, max(4.0, (e_frac - s_frac) * span), 8), 4, 4)
            else:
                painter.drawRoundedRect(QRectF(left + s_frac * span, y + 1, max(4.0, (1.0 - s_frac) * span), 8), 4, 4)
                painter.drawRoundedRect(QRectF(left, y + 1, max(4.0, e_frac * span), 8), 4, 4)
            y += 18.0

        # Current local-time hairline
        painter.setPen(QPen(QColor(p['ink']), 1.4))
        painter.drawLine(int(now_x), 16, int(now_x), int(max(30, y)))
        painter.end()


class _ScheduleEditor(QDialog):
    def __init__(self, parent: QWidget, available: Iterable[str], existing: set[str],
                 name: str = '', rule: QueueSchedule | None = None):
        super().__init__(parent)
        self.setWindowTitle('Edit queue schedule' if name else 'Add queue schedule')
        self.setMinimumWidth(540)
        self._existing = existing
        self.name = name
        self.rule = rule or QueueSchedule()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 19, 22, 17)
        layout.setSpacing(12)
        form = _form()
        self.queue = QComboBox()
        self.queue.setEditable(not name)
        self.queue.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.queue.addItems([name] if name else sorted(set(available) - existing, key=str.casefold))
        if self.queue.isEditable():
            self.queue.lineEdit().setPlaceholderText('Choose or enter a queue name')
        _field(form, '&Queue', self.queue)

        days = QHBoxLayout()
        days.setSpacing(8)
        self.day_checks = [QCheckBox(day[:3]) for day in DAY_NAMES]
        for index, checkbox in enumerate(self.day_checks):
            checkbox.setAccessibleName(DAY_NAMES[index])
            checkbox.setChecked(index in self.rule.days)
            days.addWidget(checkbox)
        days.addStretch()
        form.addRow('Days', days)

        self.start = QTimeEdit(_clock_time(self.rule.start))
        self.start.setDisplayFormat('HH:mm')
        _field(form, 'St&art time', self.start)
        self.end = QTimeEdit(_clock_time(self.rule.end))
        self.end.setDisplayFormat('HH:mm')
        _field(form, '&End time', self.end)
        self.concurrent = QSpinBox()
        self.concurrent.setRange(1, MAX_QUEUE_CONCURRENT)
        self.concurrent.setValue(self.rule.concurrent)
        _field(form, 'Simultaneous &downloads', self.concurrent)
        self.retry_limit = QSpinBox()
        self.retry_limit.setRange(0, MAX_QUEUE_RETRIES)
        self.retry_limit.setValue(self.rule.retry_limit)
        self.retry_limit.setSpecialValueText('No automatic retries')
        _field(form, 'Failed download &retries', self.retry_limit)
        self.sync_minutes = QSpinBox()
        self.sync_minutes.setRange(0, MAX_SYNC_MINUTES)
        self.sync_minutes.setValue(self.rule.sync_minutes)
        self.sync_minutes.setSuffix(' min')
        self.sync_minutes.setSpecialValueText('Off')
        _field(form, 'Refresh &saved HTTP files every', self.sync_minutes)

        # Per-queue completion action (IDM parity)
        self.completion_action = QComboBox()
        for key, label in QUEUE_COMPLETION_ACTIONS.items():
            self.completion_action.addItem(label, key)
        self.completion_action.setCurrentIndex(max(0, self.completion_action.findData(self.rule.completion_action)))
        _field(form, 'When &queue finishes', self.completion_action)

        self.completion_path = QLineEdit(self.rule.completion_path)
        self.completion_path.setPlaceholderText('Absolute path to file or program to open')
        browse_action = QPushButton('Browse…')
        browse_action.setAutoDefault(False)

        def pick_target():
            selected, _ = QFileDialog.getOpenFileName(self, 'Choose file or program to open')
            if selected:
                self.completion_path.setText(selected)

        browse_action.clicked.connect(pick_target)
        path_row = QHBoxLayout()
        path_row.addWidget(self.completion_path, 1)
        path_row.addWidget(browse_action)
        _field(form, 'Target &file / program', self.completion_path, path_row)

        def update_action_visibility():
            is_open = self.completion_action.currentData() == 'open'
            form.setRowVisible(path_row, is_open)

        self.completion_action.currentIndexChanged.connect(update_action_visibility)
        update_action_visibility()

        layout.addLayout(form)
        layout.addWidget(_label('An earlier end time falls on the next day. Matching times run for 24 hours.',
                                'hint', wrap=True))
        layout.addWidget(_label('Temporary connection failures retry after 30 seconds, then wait twice as long '
                                'each time, up to 15 minutes. Retries respect the queue window.', 'hint', wrap=True))
        layout.addWidget(_label('Refresh checks completed direct HTTP(S) files in this queue during its window. '
                                'Keep this off for files you edit locally.', 'hint', wrap=True))

        self.message = _label('', 'banner', wrap=True)
        self.message.hide()
        layout.addWidget(self.message)
        _buttons(self, layout, 'Update schedule' if name else 'Add schedule')

    def accept(self):
        name = self.queue.currentText().strip()
        days = tuple(index for index, check in enumerate(self.day_checks) if check.isChecked())
        if not name or (name != self.name and name in self._existing):
            self.message.setText('This queue already has a schedule.' if name else 'Enter a queue name.')
            self.message.show()
            self.queue.setFocus()
            return
        if not days:
            self.message.setText('Choose at least one day of the week.')
            self.message.show()
            self.day_checks[0].setFocus()
            return
        start, end = self.start.time(), self.end.time()
        action = self.completion_action.currentData() or 'none'
        path = self.completion_path.text().strip() if action == 'open' else ''
        try:
            rule = QueueSchedule(
                days, start.hour() * 60 + start.minute(), end.hour() * 60 + end.minute(),
                self.concurrent.value(), self.retry_limit.value(), self.sync_minutes.value(),
                action, path,
            )
        except ValueError as error:
            self.message.setText(str(error))
            self.message.show()
            self.completion_path.setFocus()
            return
        self.name = name
        self.rule = rule
        super().accept()


class SchedulerDialog(QDialog):
    def __init__(self, settings: Settings, *, queues: Iterable[str], parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle('Queue scheduler — VeloGet')
        self.setMinimumSize(700, 420)
        self.schedules = dict(settings.queue_schedules)
        self._queues = {'Main', *queues, *settings.held_queues, *self.schedules}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 19, 22, 17)
        layout.setSpacing(12)
        layout.addWidget(_label('Queue windows use local time while VeloGet is running. Downloads pause at the end '
                                'of a window and resume when it opens again. Completion actions run when a queue drains.',
                                'muted', wrap=True))

        self.timeline = _TimelineBar(self)
        layout.addWidget(self.timeline)

        self.table = QTableWidget(0, 8)
        self.table.setAccessibleName('Queue schedules')
        self.table.setHorizontalHeaderLabels(['Queue', 'Days', 'Start', 'End', 'Limit', 'Retries', 'Refresh', 'When done'])
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.itemSelectionChanged.connect(self._update_actions)
        self.table.doubleClicked.connect(self._edit)

        empty = _label('No queue schedules', 'muted')
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pages = QStackedWidget()
        self.pages.addWidget(empty)
        self.pages.addWidget(self.table)
        layout.addWidget(self.pages, 1)

        actions = QHBoxLayout()
        add_button = QPushButton('&Add schedule…')
        add_button.clicked.connect(self._add)
        self.edit_button = QPushButton('&Edit schedule…')
        self.edit_button.clicked.connect(self._edit)
        self.remove_button = QPushButton('&Remove schedule')
        self.remove_button.clicked.connect(self._remove)
        for button in (add_button, self.edit_button, self.remove_button):
            button.setAutoDefault(False)
            actions.addWidget(button)
        actions.addStretch()
        layout.addLayout(actions)
        _buttons(self, layout, 'Save')
        self._refresh()

    def _refresh(self, queue=''):
        rows = sorted(self.schedules.items(), key=lambda item: item[0].casefold())
        self.timeline.setVisible(bool(rows))
        self.timeline.set_schedules(self.schedules)
        self.table.setRowCount(len(rows))
        selected = 0
        for row, (name, schedule) in enumerate(rows):
            days = ('Daily' if schedule.days == EVERY_DAY
                    else ', '.join(DAY_NAMES[day][:3] for day in schedule.days))
            values = (
                name, days, _clock_time(schedule.start).toString('HH:mm'),
                _clock_time(schedule.end).toString('HH:mm'), str(schedule.concurrent), str(schedule.retry_limit),
                f'{schedule.sync_minutes} min' if schedule.sync_minutes else 'Off',
                QUEUE_COMPLETION_ACTIONS.get(schedule.completion_action, 'Do nothing'),
            )
            for column, text in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(text))
            if name == queue:
                selected = row
        self.pages.setCurrentIndex(bool(rows))
        if rows:
            self.table.setCurrentCell(selected, 0)
        self._update_actions()

    def _selected_queue(self):
        item = self.table.item(self.table.currentRow(), 0)
        return item.text() if item else ''

    def _update_actions(self):
        selected = bool(self._selected_queue())
        self.edit_button.setEnabled(selected)
        self.remove_button.setEnabled(selected)

    def _add(self):
        self._open_editor()

    def _edit(self):
        if name := self._selected_queue():
            self._open_editor(name)

    def _open_editor(self, name=''):
        editor = _ScheduleEditor(self, self._queues, set(self.schedules), name, self.schedules.get(name))
        if editor.exec() == QDialog.DialogCode.Accepted:
            self.schedules[editor.name] = editor.rule
            self._queues.add(editor.name)
            self._refresh(editor.name)

    def _remove(self):
        if name := self._selected_queue():
            self.schedules.pop(name, None)
            self._refresh()
