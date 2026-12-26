"""Asynchronous Site Grabber dialog and reusable project presets."""

from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread
import time

from PySide6.QtCore import QDateTime, QTime, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDateTimeEdit, QDialog, QHBoxLayout, QInputDialog, QLineEdit, QListWidget,
    QListWidgetItem, QProgressBar, QPushButton, QSpinBox, QTimeEdit, QVBoxLayout,
)

from dialogs import _buttons, _field, _folder_picker, _folder_value, _form, _heading, _label
from grabber import GrabCancelled, MAX_DEPTH, grab_site, validate_site_url
from grabber_rules import GrabRules, RULE_PRESETS
from grabber_schedule import (
    GrabberProject, MAX_INTERVAL_MINUTES, MIN_INTERVAL_MINUTES, end_capture,
    load_projects as _load_projects, record_manual_copy, save_project as _save_project, try_begin_capture,
)
from manager import format_bytes


def _capture(messages, project, cancel):
    try:
        result = grab_site(project.url, project.folder, cancel_event=cancel, **project.capture_options(),
                           on_progress=lambda progress: messages.put(('progress', progress)))
    except GrabCancelled:
        messages.put(('cancelled', None))
    except ValueError as error:
        messages.put(('error', str(error)))
    except OSError:
        messages.put(('error', 'VeloGet could not write the offline copy. Check the destination folder.'))
    except Exception:
        messages.put(('error', 'VeloGet could not build the offline copy.'))
    else:
        messages.put(('result', result))
    finally:
        end_capture()


class _FilterDialog(QDialog):
    _FILTERS = (('page_include', 'Include &pages'), ('page_exclude', 'E&xclude pages'),
                ('file_include', 'Include &files'), ('file_exclude', 'Excl&ude files'))

    def __init__(self, parent, rules):
        super().__init__(parent)
        self.setWindowTitle('Site Grabber filters')
        self.setMinimumWidth(540)
        self.rules = rules
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 19, 22, 17)
        form = _form()
        self.preset = QComboBox()
        self.preset.addItem('Custom')
        for name, value in RULE_PRESETS.items():
            self.preset.addItem(name, value)
        _field(form, '&Preset', self.preset)
        self.folder_only = QCheckBox('Limit to the starting URL’s folder and subfolders')
        form.addRow(self.folder_only)
        self.fields = {}
        for key, label in self._FILTERS:
            editor = self.fields[key] = QLineEdit()
            editor.setPlaceholderText('*.pdf, /docs/*' if key.startswith('file') else '*.html, /docs/*')
            _field(form, label, editor)
        layout.addLayout(form)
        layout.addWidget(_label('Separate patterns with commas. Match a filename or a URL path using * or ?. '
                                'Exclusions take precedence. The starting URL is always visited. '
                                'End a starting folder URL with /.', 'hint', wrap=True))
        self.message = _label('', 'banner', wrap=True)
        self.message.hide()
        layout.addWidget(self.message)
        _buttons(self, layout, 'Apply filters')
        self._show_rules(rules)
        self.preset.activated.connect(self._choose_preset)
        self.folder_only.clicked.connect(self._mark_custom)
        for editor in self.fields.values():
            editor.textEdited.connect(self._mark_custom)

    def _choose_preset(self):
        if rules := self.preset.currentData():
            self._show_rules(rules)

    def _mark_custom(self):
        self.preset.setCurrentIndex(0)

    def _show_rules(self, rules):
        preset = self.preset.findData(rules)
        self.preset.setCurrentIndex(max(0, preset))
        self.folder_only.setChecked(rules.folder_only)
        for key, editor in self.fields.items():
            editor.setText(', '.join(getattr(rules, key)))

    def accept(self):
        patterns = {key: [pattern.strip() for pattern in editor.text().split(',') if pattern.strip()]
                    for key, editor in self.fields.items()}
        try:
            self.rules = GrabRules(**patterns, folder_only=self.folder_only.isChecked())
        except ValueError as error:
            self.message.setText(str(error))
            self.message.show()
            return
        super().accept()


class _FileReview(QDialog):
    def __init__(self, parent, files, folder, queues, queue_files):
        super().__init__(parent)
        self.setWindowTitle('Review site files')
        self.resize(740, 460)
        self.folder = folder
        self.queue_files = queue_files
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 19, 22, 17)
        layout.addWidget(_label('Select the files to download or add for later.', 'muted', wrap=True))
        self.files = QListWidget()
        self.files.setAccessibleName('Found file URLs')
        self.files.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        for url in files:
            item = QListWidgetItem(url, self.files)
            item.setToolTip(url)
            item.setCheckState(Qt.CheckState.Unchecked)
        layout.addWidget(self.files, 1)
        selection = QHBoxLayout()
        for label, state in (('Select all', Qt.CheckState.Checked), ('Clear selection', Qt.CheckState.Unchecked)):
            button = QPushButton(label)
            button.clicked.connect(lambda checked=False, value=state: self._select_all(value))
            selection.addWidget(button)
        selection.addStretch()
        layout.addLayout(selection)
        form = _form()
        self.queue = QComboBox()
        self.queue.setEditable(True)
        self.queue.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.queue.addItems(['Main', *(queue for queue in queues if queue != 'Main')])
        _field(form, '&Queue', self.queue)
        layout.addLayout(form)
        self.message = _label('', 'banner', wrap=True)
        self.message.hide()
        layout.addWidget(self.message)
        actions = QHBoxLayout()
        actions.addStretch()
        for title, callback in (('Cancel', self.reject), ('Add for later', lambda: self._add(True)),
                                ('Download selected', lambda: self._add(False))):
            button = QPushButton(title)
            button.setAutoDefault(False)
            button.clicked.connect(callback)
            actions.addWidget(button)
        button.setObjectName('primary')
        layout.addLayout(actions)

    def _select_all(self, state):
        for row in range(self.files.count()):
            self.files.item(row).setCheckState(state)

    def _add(self, hold):
        items = (self.files.item(row) for row in range(self.files.count()))
        selected = [item.text() for item in items if item.checkState() == Qt.CheckState.Checked]
        try:
            if not selected:
                raise ValueError('Select at least one file.')
            self.queue_files(selected, self.folder, self.queue.currentText(), hold)
        except (OSError, ValueError) as error:
            self.message.setText(str(error))
            self.message.show()
        else:
            self.accept()


class GrabberDialog(QDialog):
    def __init__(self, parent=None, folder='', project_directory=None, *, queues=(), queue_files=None):
        super().__init__(parent)
        self.setWindowTitle('Site Grabber')
        self.resize(740, 610)
        self._messages = SimpleQueue()
        self._cancel = Event()
        self._close_when_done = False
        self._offline_copy = None
        self._review_files = ()
        self._rules = GrabRules()
        self._queues = queues
        self._queue_files = queue_files
        self._active_project = None
        self._project_path = (Path(project_directory) / 'grabber-projects.json'
                              if project_directory is not None else None)

        body = QVBoxLayout(self)
        body.setContentsMargins(22, 19, 22, 17)
        body.setSpacing(10)
        _heading(body, 'Site Grabber', 'Save pages and static assets from a public website for offline reading.')
        form = _form()

        self.projects = QComboBox()
        self.projects.setPlaceholderText('Choose a saved project')
        self.projects.currentIndexChanged.connect(self._select_project)
        self.save_project = QPushButton('Save &project…')
        self.save_project.setAutoDefault(False)
        self.save_project.clicked.connect(self._save_selected_project)
        if self._project_path is not None:
            project_controls = QHBoxLayout()
            project_controls.addWidget(self.projects, 1)
            project_controls.addWidget(self.save_project)
            _field(form, '&Project', self.projects, project_controls)

        self.url = QLineEdit()
        self.url.setPlaceholderText('https://example.com/docs')
        _field(form, 'Site &URL', self.url)
        self.depth = QSpinBox()
        self.depth.setRange(0, MAX_DEPTH)
        self.depth.setValue(1)
        self.depth.setSpecialValueText('This page only')
        self.depth.setAccessibleDescription('Follow links on the same site up to this depth')
        _field(form, 'Link &depth', self.depth)
        self.filters = QPushButton('Edit crawl &filters…')
        self.filters.setAutoDefault(False)
        self.filters.clicked.connect(self._edit_filters)
        form.addRow(self.filters)
        self.folder, folder_controls = _folder_picker(self, str(folder))
        self.browse = folder_controls.itemAt(1).widget()
        _field(form, 'Save &folder', self.folder, folder_controls)
        self.schedule_mode = QComboBox()
        self.schedule_mode.addItems(['No schedule', 'Run once', 'Repeat'])
        self.schedule_mode.currentIndexChanged.connect(self._schedule_changed)
        self.schedule_time = QDateTimeEdit(QDateTime.currentDateTime().addSecs(3600))
        self.schedule_time.setCalendarPopup(True)
        self.schedule_time.setDisplayFormat('MMM d, yyyy  HH:mm')
        self.interval = QSpinBox()
        self.interval.setRange(MIN_INTERVAL_MINUTES, MAX_INTERVAL_MINUTES)
        self.interval.setValue(60)
        self.interval.setSuffix(' minutes')
        self.synchronize = QCheckBox('Use conditional requests when refreshing a saved project')
        self.window_enabled = QCheckBox('Stop outside these daily hours')
        self.window_enabled.toggled.connect(self._schedule_changed)
        self.window_start, self.window_end = QTimeEdit(QTime(9, 0)), QTimeEdit(QTime(17, 0))
        for editor, name in ((self.window_start, 'Project window start'), (self.window_end, 'Project window end')):
            editor.setDisplayFormat('HH:mm')
            editor.setAccessibleName(name)
        if self._project_path is not None:
            _field(form, 'Saved project &schedule', self.schedule_mode)
            _field(form, '&Next run', self.schedule_time)
            _field(form, 'Repeat &every', self.interval)
            form.addRow(self.synchronize)
            window = QHBoxLayout()
            window.addWidget(self.window_enabled)
            window.addWidget(self.window_start)
            window.addWidget(self.window_end)
            form.addRow(window)
        self._schedule_changed()
        body.addLayout(form)

        self.status = _label('Choose the starting page and how far to follow its links.', 'muted', wrap=True)
        body.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setAccessibleName('Site Grabber progress')
        self.progress.hide()
        body.addWidget(self.progress)
        self.results = QListWidget()
        self.results.setAccessibleName('Offline snapshot results')
        self.results.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        body.addWidget(self.results, 1)

        actions = QHBoxLayout()
        self.open_copy = QPushButton('&Open offline copy')
        self.open_copy.clicked.connect(self._open_copy)
        self.open_copy.setEnabled(False)
        self.open_copy.setAutoDefault(False)
        actions.addWidget(self.open_copy)
        if self._queue_files is not None:
            self.review = QPushButton('&Review found files…')
            self.review.clicked.connect(self._open_review)
            self.review.setAutoDefault(False)
            self.review.setEnabled(False)
            actions.addWidget(self.review)
        actions.addStretch()
        self.close_button = QPushButton('Close')
        self.close_button.clicked.connect(self.reject)
        self.close_button.setAutoDefault(False)
        actions.addWidget(self.close_button)
        self.start = QPushButton('&Save offline copy')
        self.start.setObjectName('primary')
        self.start.setDefault(True)
        self.start.clicked.connect(self._start)
        actions.addWidget(self.start)
        body.addLayout(actions)

        self._timer = QTimer(self)
        self._timer.setInterval(70)
        self._timer.timeout.connect(self._read_messages)
        self._load_saved_projects()
        self.url.setFocus()

    def _populate_projects(self, projects, name=None):
        self.projects.blockSignals(True)
        self.projects.clear()
        for project in sorted(projects, key=lambda item: item.name.casefold()):
            self.projects.addItem(project.name, project)
        self.projects.setCurrentIndex(self.projects.findText(name) if name else -1)
        self.projects.blockSignals(False)

    def _load_saved_projects(self):
        if self._project_path is None:
            return
        try:
            projects = _load_projects(self._project_path)
        except (OSError, ValueError):
            self.status.setText('VeloGet could not read the saved projects. You can still save an offline copy.')
        else:
            self._populate_projects(projects)

    def _select_project(self):
        project = self.projects.currentData()
        if project is not None:
            self.url.setText(project.url)
            self.depth.setValue(project.depth)
            self.folder.setText(project.folder)
            self._rules = project.rules
            self.synchronize.setChecked(project.synchronize)
            self.window_enabled.setChecked(project.window_start is not None)
            if project.window_start is not None:
                self.window_start.setTime(QTime(*divmod(project.window_start, 60)))
                self.window_end.setTime(QTime(*divmod(project.window_end, 60)))
            self.schedule_mode.setCurrentIndex(2 if project.interval_minutes else 1 if project.due else 0)
            if project.due is not None:
                self.schedule_time.setDateTime(QDateTime.fromSecsSinceEpoch(int(project.due)))
            self.interval.setValue(project.interval_minutes or 60)
            self._schedule_changed()
            if project.last_error:
                self.status.setText(f'Last scheduled run: {project.last_error}')
            elif project.last_run:
                when = QDateTime.fromSecsSinceEpoch(int(project.last_run)).toString('MMM d, yyyy HH:mm')
                self.status.setText(f'Last scheduled run: {when}.')

    def _schedule_changed(self):
        mode = self.schedule_mode.currentIndex()
        self.schedule_time.setEnabled(mode != 0)
        self.interval.setEnabled(mode == 2)
        self.window_enabled.setEnabled(mode != 0)
        enabled = mode != 0 and self.window_enabled.isChecked()
        self.window_start.setEnabled(enabled)
        self.window_end.setEnabled(enabled)

    def _edit_filters(self):
        dialog = _FilterDialog(self, self._rules)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._rules = dialog.rules

    def _project(self, name, url, folder, depth, *, due=None, interval=0):
        start = end = None
        if due is not None and self.window_enabled.isChecked():
            start = self.window_start.time().hour() * 60 + self.window_start.time().minute()
            end = self.window_end.time().hour() * 60 + self.window_end.time().minute()
        return GrabberProject(name, url, depth, folder, due, interval, rules=self._rules,
                              synchronize=self.synchronize.isChecked(), window_start=start, window_end=end)

    def _inputs(self):
        return validate_site_url(self.url.text()), _folder_value(self.folder), self.depth.value()

    def _save_selected_project(self):
        try:
            url, folder, depth = self._inputs()
        except ValueError as error:
            self.status.setText(str(error))
            return
        name, accepted = QInputDialog.getText(self, 'Save Site Grabber project', 'Project name',
                                              text=self.projects.currentText())
        if not accepted:
            return
        name = name.strip()
        if not (0 < len(name) <= 64 and len(folder) <= 8_192):
            self.status.setText('Enter a project name of 1 to 64 characters and a valid folder.')
            return
        mode = self.schedule_mode.currentIndex()
        due = self.schedule_time.dateTime().toSecsSinceEpoch() if mode else None
        if due is not None and due <= time.time():
            self.status.setText('Choose a scheduled start time in the future.')
            self.schedule_time.setFocus()
            return
        try:
            project = self._project(name, url, folder, depth, due=due,
                                    interval=self.interval.value() if mode == 2 else 0)
            projects = _save_project(self._project_path, project, preserve_history=True)
        except (OSError, ValueError):
            self.status.setText('VeloGet could not save the project.')
        else:
            self._populate_projects(projects, name)
            self.status.setText(f'Saved project {name}.')

    def _start(self):
        if self._timer.isActive():
            return
        try:
            url, folder, depth = self._inputs()
        except ValueError as error:
            self.status.setText(str(error))
            return
        if not try_begin_capture():
            self.status.setText('Another offline capture is running. Try again after it finishes.')
            return
        self.results.clear()
        self._offline_copy = None
        self._review_files = ()
        project = self._project(self.projects.currentText(), url, folder, depth)
        saved = self.projects.currentData()
        if (saved is not None and project.capture_identity() == saved.capture_identity()
                and self._project_path is not None):
            try:
                stored = next((item for item in _load_projects(self._project_path) if item.name == saved.name), None)
            except (OSError, ValueError):
                stored = None
            if stored is not None and project.capture_identity() == stored.capture_identity():
                project = stored
        self._active_project = project
        self._cancel = Event()
        self._messages = SimpleQueue()
        self._close_when_done = False
        self._set_running(True)
        self.status.setText('Connecting to the website…')
        self._timer.start()
        try:
            Thread(target=_capture, args=(self._messages, project, self._cancel),
                   name='wayline-site-grabber', daemon=True).start()
        except RuntimeError:
            end_capture()
            self._timer.stop()
            self._set_running(False)
            self.status.setText('VeloGet could not start the offline capture.')

    def _set_running(self, running):
        for widget in (self.url, self.depth, self.folder, self.browse, self.projects, self.save_project, self.start,
                       self.schedule_mode, self.schedule_time, self.interval, self.filters, self.synchronize,
                       self.window_enabled, self.window_start, self.window_end):
            widget.setEnabled(not running)
        if not running:
            self._schedule_changed()
        self.open_copy.setEnabled(not running and self._offline_copy is not None)
        if self._queue_files is not None:
            self.review.setEnabled(not running and bool(self._review_files))
        self.close_button.setEnabled(True)
        self.close_button.setText('Cancel grab' if running else 'Close')
        if running:
            self.progress.setRange(0, 0)
        self.progress.setVisible(running)

    def _read_messages(self):
        while True:
            try:
                kind, value = self._messages.get_nowait()
            except Empty:
                break
            if kind == 'progress':
                item = QListWidgetItem(value.url)
                item.setTextAlignment(Qt.AlignmentFlag.AlignLeft)
                self.results.addItem(item)
                self.results.scrollToBottom()
                if not self._cancel.is_set():
                    self.status.setText(f'Collected {value.pages} pages and {value.assets} assets…')
                continue
            self._timer.stop()
            if kind == 'result':
                self._offline_copy = value.index
                self._review_files = value.files
                self.results.addItem(str(value.directory))
                size = format_bytes(value.bytes_written)
                summary = f'Saved {value.pages} pages and {value.assets} assets ({size}).'
                if value.skipped:
                    summary += f' Skipped {value.skipped} unavailable responses.'
                if value.limited:
                    summary += ' The snapshot reached a capture limit.'
                if value.files:
                    summary += f' Found {len(value.files)} downloadable files.'
                if value.files_limited:
                    summary += ' The file list reached its limit.'
                if self._active_project.name and self._project_path is not None:
                    try:
                        projects = record_manual_copy(self._project_path, self._active_project, value.index)
                    except (OSError, ValueError):
                        summary += ' VeloGet could not update the saved project.'
                    else:
                        if projects is not None:
                            self._populate_projects(projects, self._active_project.name)
                self.status.setText(summary)
            elif kind == 'error':
                self.status.setText(value)
            else:
                self.status.setText('Grab cancelled.')
            self._set_running(False)
            if self._close_when_done:
                super().reject()

    def _open_copy(self):
        if self._offline_copy is None:
            return
        if not self._offline_copy.is_file() or not QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(self._offline_copy)),
        ):
            self.status.setText('VeloGet could not open the saved page.')

    def _open_review(self):
        if self._review_files:
            _FileReview(self, self._review_files, self._active_project.folder, self._queues, self._queue_files).exec()

    def _cancel_run(self):
        self._cancel.set()
        self.close_button.setEnabled(False)
        self.status.setText('Cancelling the grab…')

    def reject(self):
        if self._timer.isActive():
            self._cancel_run()
            return
        super().reject()

    def closeEvent(self, event):
        if self._timer.isActive():
            self._close_when_done = True
            self._cancel_run()
            event.ignore()
        else:
            super().closeEvent(event)
